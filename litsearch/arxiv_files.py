"""Verify a standalone arXiv e-print against the version page and the printed first page."""
from __future__ import annotations

import re
from collections.abc import Callable

from .access_arxiv import _HOLD, _Rights, inspect_version_pdf
from .access_checks import AccessIssue, author_key
from .arxiv_feed import Paper
from .core import norm_doi
from .pdf_identity import _front_matter_issue

MAX_PAGE = 1_000_000
ARTICLE_LICENSES = {
    "CC BY 4.0": "https://creativecommons.org/licenses/by/4.0/",
    "CC0 1.0": "https://creativecommons.org/publicdomain/zero/1.0/",
}


def _display(name: str) -> str:
    parts = name.split(", ")
    if len(parts) == 2 and all(parts):
        return parts[1] + " " + parts[0]
    return name


def check_page(raw: bytes, paper: Paper) -> bool:
    """True only for a matching version with an allowed article license."""
    return bool(page_license(raw, paper))


def page_license(raw: bytes, paper: Paper) -> str:
    """Use the article's own license link, never a metadata license or repository default."""
    if len(raw) > MAX_PAGE or paper.notice:
        raise AccessIssue("invalid_metadata", "版本页异常或条目待核对")
    data = _Rights()
    try:
        text = raw.decode("utf-8-sig")
        data.feed(text)
        data.close()
    except (ValueError, AssertionError) as exc:
        raise AccessIssue("invalid_metadata", "无法核对版本页") from exc
    if _HOLD.search(text):
        raise AccessIssue("notice", "可能有撤回或出版通知")
    fields, key = data.fields, paper.identifier.split("v")[0]
    if (fields.get("og:url") != [paper.version.page] or fields.get("citation_arxiv_id") != [key]
            or fields.get("citation_pdf_url") != ["https://arxiv.org/pdf/" + key]
            or data.downloads != {"/pdf/" + paper.identifier}
            or fields.get("citation_date") != [paper.submitted[:10].replace("-", "/")]
            or fields.get("citation_online_date") != [paper.updated[:10].replace("-", "/")]
            or [norm_doi(t) for t in fields.get("citation_doi", [])] != ([paper.doi] if paper.doi else [])):
        raise AccessIssue("version_conflict", "版本、日期或 DOI 不一致")
    if [" ".join(s.split()) for s in fields.get("citation_title", [])] != [paper.title]:
        raise AccessIssue("title_conflict", "版本页题名不一致")
    if tuple(_display(s) for s in fields.get("citation_author", [])) != paper.authors:
        raise AccessIssue("author_conflict", "版本页署名或次序不一致")
    if len(data.licenses) == 1:
        for name, link in ARTICLE_LICENSES.items():
            if data.licenses[0] in (link, link.replace("https:", "http:", 1)):
                return name
    return ""


def _affiliation_line(line: str, author: tuple[str, str]) -> bool:
    """Fail closed on extra people or a line with an unrelated email address."""
    initial, family = author
    if "@" in line:
        local = re.escape(f"{initial}.{family}")
        return bool(re.fullmatch(local + r"@[a-z0-9-]+(?:\.[a-z0-9-]+)+", line, re.I))
    if re.search(r"\b(?:Boulevard|Street|Avenue|Road)\b", line):
        return bool(re.search(r"\b[0-9]+\b", line) and re.search(r", [0-9]{4,6}$", line)
                    and not re.search(r"\b[A-Z]\.", line))
    return bool(re.fullmatch(r"[^\W\d_]+(?: [^\W\d_]+)+(?: \([A-Z]{2,12}\))?", line)
                and re.search(r"\b(?:University|School|College|Center|Centre|Department|Laboratory|Institute)\b",
                              line))


def _initials_in_byline(front: str, paper: Paper) -> bool:
    """One full name per line. A single initial alone cannot identify an author copy."""
    if len(paper.authors) < 2:
        return False
    expected = []
    for name in paper.authors:
        pair = name.split()
        if (len(pair) != 2 or not re.fullmatch(r"[A-Z]\.", pair[0]) or len(pair[1]) < 3
                or not pair[1].isalpha()):
            return False
        expected.append((pair[0][0], pair[1]))
    if len({family.lower() for _, family in expected}) != len(expected):
        return False
    # Do not search captions, addresses, body text or references for partial matches.
    lines = [s.strip() for s in front[:len(paper.title) + 2400].splitlines() if s.strip()]
    if not lines or lines[0].lower() != paper.title.lower():
        return False
    found = []
    for line in lines[1:]:
        if line.lower() == "abstract":
            return found == expected
        words = line.split()
        if len(words) == 2 and all(w.isalpha() for w in words):
            given, family = words
            if len(given) < 2 or not given[0].isupper():
                return False
            found.append((given[0], family))
        elif (not found or any(family in words for _, family in expected)
              or not _affiliation_line(line, found[-1])):
            return False
    return False


def _heading(text: str, paper: Paper, notes: list[str] | None = None) -> bool:
    # An author version need not have a publisher DOI. A printed contradiction
    # still blocks the file, and the version stamp must be present exactly once.
    if (_front_matter_issue(text, paper.title) or _HOLD.search(text)
            or re.search(r"(?i)\bPM(?:ID|CID)\b", text)):
        return False
    front = re.sub(r"\A\s*arXiv:" + re.escape(paper.identifier)
                   + r"\s+\[[^\[\]\n]{1,40}\]\s+\d{1,2} [A-Za-z]{3} \d{4}\s+", "", text)
    raw_front = front
    front = " ".join(front.split()).casefold()
    title = paper.title.casefold()
    if not front.startswith(title + " "):
        return False
    byline = re.split(r"\b(?:abstract|introduction)\b", front[len(title):len(title) + 2400], maxsplit=1)[0]
    # Require every author in sequence before the abstract. PDF text can split
    # one word at a glyph gap. Keep the boundaries between first and last name.
    byline = author_key(byline)
    for name in paper.authors:
        words = [r" *".join(map(re.escape, w)) for w in author_key(name).split()]
        hit = re.search(r"(?<!\w)" + " ".join(words) + r"(?![^\W\d_])", byline)
        if not hit:
            if not _initials_in_byline(raw_front, paper):
                return False
            if notes is not None:
                notes.append("版本页只列名字首字母。已核对 PDF 署名顺序、姓氏和首字母，完整姓名请人工复核。")
            return True
        byline = byline[hit.end():]
    return True


def _corroborate(body: bytes, paper: Paper, doi: str) -> None:
    from .access_registry import registered_work
    from .jsonio import loads
    from .models import Record

    data = loads(body)
    item = data.get("message") if isinstance(data, dict) else None
    if not isinstance(item, dict) or item.get("type") not in ("proceedings-article", "journal-article"):
        raise AccessIssue("invalid_metadata", "出版登记类型不符")
    work = registered_work(data, Record(paper.title, doi=doi), platform="Crossref",
                           prefix=doi.split("/")[0], member=None, kind=item["type"])
    if work["title"] != [paper.title]:
        raise AccessIssue("title_conflict", "出版题名与作者稿不一致")
    authors = work.get("author")
    if not isinstance(authors, list) or len(authors) != len(paper.authors):
        raise AccessIssue("author_conflict", "出版署名数量不符")
    for item, name in zip(authors, paper.authors, strict=True):
        if (not isinstance(item, dict) or "name" in item or "suffix" in item
                or not all(isinstance(item.get(k), str) and item[k].strip() for k in ("given", "family"))
                or author_key(item["given"] + " " + item["family"]) != author_key(name)):
            raise AccessIssue("author_conflict", "出版署名与作者稿不一致")


def check_pdf(raw: bytes, paper: Paper, *, lookup: Callable[[str], bytes] | None = None,
              notes: list[str] | None = None) -> int:
    """Do not disclose a DOI until the author copy itself passes every local check."""
    if paper.notice or not paper.authors:
        raise AccessIssue("invalid_metadata", "作者稿待核对")
    printed = ""
    byline_notes: list[str] = []

    def matches(first: str) -> bool:
        nonlocal printed
        if not _heading(first, paper, byline_notes):
            return False
        identifiers = re.findall(r"(?i)(?<!\w)(10\.\d{4,9}(?:/|%2f)\S+)", first)
        if any(norm_doi(d) == "10.1145/nnnnnnn.nnnnnnn" for d in identifiers):
            raise AccessIssue("placeholder_doi", "首页含模板占位 DOI，未查询该编号或保存 PDF")
        if paper.doi:
            return all(norm_doi(d) == paper.doi for d in identifiers)
        if not identifiers:
            return True
        # Only a single DOI printed as a standalone resolver link in two places.
        # Never follow links, guess a truncated identifier or choose among DOIs.
        links = re.findall(r"(?m)^[ \t]*https://doi\.org/(10\.[0-9]{4,6}/[a-zA-Z0-9._-]{3,134})[ \t]*\r?$",
                           first)
        if (len(links) < 2 or links != identifiers or len(set(links)) != 1
                or norm_doi(links[0]) != links[0].casefold()):
            return False
        printed = norm_doi(links[0])
        return True

    pages = inspect_version_pdf(raw, paper.version, matches)
    if printed:
        if lookup is None:
            raise AccessIssue("registry_required", "首页另有出版 DOI，可选择核对 Crossref")
        _corroborate(lookup(printed), paper, printed)
    if notes is not None:
        notes.extend(dict.fromkeys(byline_notes))
    return pages
