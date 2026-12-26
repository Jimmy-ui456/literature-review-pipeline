"""Independently check an arXiv version without treating it as the published paper."""
from __future__ import annotations

from dataclasses import dataclass
from html.parser import HTMLParser
import re

from .access_checks import AccessIssue, MAX_ARTICLE_BYTES, author_key, parse_xml, published_primary
from .article_ids import ARXIV_ID as _ID
from .core import norm_doi, title_key, title_notice
from .models import Record
from .net import registry_failed

_VERSION = _ID + r"v[1-9][0-9]{0,2}"
_API = "https://export.arxiv.org/api/query?id_list="
_ABS = "https://arxiv.org/abs/"
_PDF = "https://arxiv.org/pdf/"
_ATOM = "{http://www.w3.org/2005/Atom}"
_AX = "{http://arxiv.org/schemas/atom}"
_SEARCH = "{http://a9.com/-/spec/opensearch/1.1/}"
_HOLD = re.compile(r"\b(?:withdrawn|retracted|retraction|expression of concern)\b", re.I)


@dataclass(frozen=True)
class Reference:
    identifier: str
    cc_by: bool

    @property
    def api(self) -> str:
        return _API + self.identifier + "&max_results=1"


@dataclass(frozen=True)
class Version:
    identifier: str
    doi_matched: bool

    @property
    def page(self) -> str:
        return _ABS + self.identifier

    @property
    def pdf(self) -> str:
        return _PDF + self.identifier


def endpoint(url: str) -> bool:
    return (re.fullmatch(re.escape(_API) + _ID + "&max_results=1", url) is not None
            or re.fullmatch(r"https://arxiv\.org/(?:abs|pdf)/" + _VERSION, url) is not None)


def landing(identifier: str) -> str:
    return _ABS + identifier if isinstance(identifier, str) and re.fullmatch(_ID + r"(?:v[1-9][0-9]{0,2})?", identifier) else ""


def reference(ids: dict, locations: list[dict], doi: str) -> Reference | None:
    """Never follow a URL from the index. Require all forms of the repository ID to agree."""
    value = ids.get("arxiv")
    if not isinstance(value, str) or not re.fullmatch(re.escape(_ABS) + _ID, value):
        return None
    key = value[len(_ABS):]
    if not published_primary(locations, doi):
        return None
    candidates = [loc for loc in locations if any(isinstance(i, str) and "arxiv" in i.lower() for i in (
        loc.get("id"), loc.get("landing_page_url"), loc.get("pdf_url"), loc.get("doi")))]
    if len(candidates) != 1 or doi.startswith("10.48550/"):
        return None
    loc = candidates[0]
    source = loc.get("source")
    if (loc.get("id") != "pmh:oai:arXiv.org:" + key or loc.get("version") != "submittedVersion"
            or loc.get("is_accepted") is not False or loc.get("is_published") is not False
            or loc.get("is_oa") is not True or loc.get("pdf_url") != _PDF + key
            or loc.get("landing_page_url") not in (value, "http://arxiv.org/abs/" + key)
            or loc.get("doi") != "https://doi.org/10.48550/arxiv." + key
            or not isinstance(source, dict) or registry_failed(source) or source.get("type") != "repository"
            or source.get("id") != "https://openalex.org/S4306400194"
            or source.get("is_suspected_hijacked", False) is not False):
        return None
    return Reference(key, loc.get("license") == "cc-by" and loc.get("license_id") == "https://openalex.org/licenses/cc-by")


def _value(node, tag: str) -> str:
    values = node.findall(tag)
    if len(values) != 1 or len(values[0]) or not (values[0].text or "").strip():
        raise AccessIssue("invalid_metadata", "arXiv 返回的书目不完整")
    return " ".join(values[0].text.split())


def check_feed(raw: bytes, ref: Reference, record: Record) -> Version:
    if len(raw) > 512_000 or b"<!DOCTYPE" in raw:
        raise AccessIssue("invalid_metadata", "arXiv 书目响应异常")
    feed = parse_xml(raw)
    entries = feed.findall(_ATOM + "entry")
    if (feed.tag != _ATOM + "feed" or len(entries) != 1 or _value(feed, _SEARCH + "totalResults") != "1"
            or _value(feed, _SEARCH + "startIndex") != "0" or _value(feed, _SEARCH + "itemsPerPage") != "1"):
        raise AccessIssue("invalid_metadata", "arXiv 未返回唯一书目")
    entry = entries[0]
    version = _value(entry, _ATOM + "id").replace("http://arxiv.org/", "https://arxiv.org/", 1)
    if not re.fullmatch(re.escape(_ABS + ref.identifier) + r"v[1-9][0-9]{0,2}", version):
        raise AccessIssue("identifier_conflict", "arXiv 编号或版本不符")
    title = _value(entry, _ATOM + "title")
    comment = _value(entry, _AX + "comment") if entry.findall(_AX + "comment") else ""
    if title_notice(title) or _HOLD.search(title + " " + _value(entry, _ATOM + "summary") + " " + comment):
        raise AccessIssue("notice", "作者稿含撤回或出版通知")
    if not title_key(record.title) or title_key(title) != title_key(record.title):
        raise AccessIssue("title_conflict", "作者稿题名与期刊记录不符")
    authors = [author_key(_value(a, _ATOM + "name")) for a in entry.findall(_ATOM + "author")]
    if record.authors and authors != [author_key(s) for s in record.authors]:
        raise AccessIssue("author_conflict", "作者稿与期刊署名不一致")
    links = entry.findall(_ATOM + "link")
    doi = _value(entry, _AX + "doi") if entry.findall(_AX + "doi") else ""
    if (not authors or not all(authors) or (not doi and not record.authors)
            or (doi and norm_doi(doi) != norm_doi(record.doi))
            or any(not doi or norm_doi(a.get("href", "")) != norm_doi(record.doi)
                   for a in links if a.get("title") == "doi" or "doi.org/" in a.get("href", "").lower())):
        raise AccessIssue("identifier_conflict", "作者稿与出版论文的关联无法确认")
    result = Version(version[len(_ABS):], bool(doi))
    if ([a.get("href") for a in links if a.get("rel") == "alternate"] != [result.page]
            or [a.get("href") for a in links if a.get("type") == "application/pdf"] != [result.pdf]):
        raise AccessIssue("version_conflict", "作者稿的页面和文件版本不符")
    return result


class _Rights(HTMLParser):
    def __init__(self):
        super().__init__()
        self.fields: dict[str, list[str]] = {}
        self.licenses: list[str] = []
        self.downloads: set[str] = set()

    def handle_starttag(self, tag, attrs):
        attr = dict(attrs)
        if tag in {"meta", "a"} and len(attr) != len(attrs):
            raise ValueError("duplicate HTML attribute")
        if tag == "meta":
            key = attr.get("property") or attr.get("name")
            if key in {"og:url", "citation_arxiv_id", "citation_title", "citation_doi", "citation_pdf_url",
                       "citation_author", "citation_date", "citation_online_date"}:
                self.fields.setdefault(key, []).append(attr.get("content") or "")
        elif tag == "a":
            url = attr.get("href") or ""
            if "has_license" in (attr.get("class") or "").split():
                self.licenses.append(url)
            if url.startswith("/pdf/"):
                self.downloads.add(url)


def check_license(raw: bytes, version: Version, record: Record) -> str:
    """No PDF download for default repository rights or a different article/version."""
    if len(raw) > 1_000_000 or not version.doi_matched:
        raise AccessIssue("license_unconfirmed", "未能确认作者稿下载条件")
    page = _Rights()
    try:
        page.feed(raw.decode("utf-8-sig"))
        page.close()
    except (ValueError, AssertionError) as exc:
        raise AccessIssue("invalid_metadata", "arXiv 页面异常") from exc
    meta = page.fields
    key = version.identifier.split("v")[0]
    if (meta.get("og:url") != [version.page] or meta.get("citation_arxiv_id") != [key]
            or meta.get("citation_pdf_url") != [_PDF + key] or page.downloads != {"/pdf/" + version.identifier}
            or [norm_doi(t) for t in meta.get("citation_doi", [])] != [norm_doi(record.doi)]
            or [title_key(t) for t in meta.get("citation_title", [])] != [title_key(record.title)]):
        raise AccessIssue("version_conflict", "作者稿页面的版本、文件或 DOI 不符")
    if len(page.licenses) != 1 or not re.fullmatch(r"https?://creativecommons\.org/licenses/by/4\.0/", page.licenses[0]):
        raise AccessIssue("license_unconfirmed", "页面未明示 CC BY 4.0")
    return "CC BY 4.0"


def check_pdf(raw: bytes, version: Version, record: Record) -> int:
    from .pdf_identity import pdf_identity_issue

    def match(first):
        return version.doi_matched and not pdf_identity_issue(record, first, require_unique_doi=True)

    return inspect_version_pdf(raw, version, match)


def inspect_version_pdf(raw: bytes, version: Version, matches_heading) -> int:
    """Common file checks. A signature for a standalone preprint cannot verify a journal DOI."""
    from io import BytesIO
    from pypdf import PdfReader
    from .pdf_identity import checked_first_page
    from .pdf_notation import measurement_text

    if (not 1000 <= len(raw) <= MAX_ARTICLE_BYTES or not raw.startswith(b"%PDF-")
            or not raw.rstrip().endswith(b"%%EOF")):
        raise AccessIssue("invalid_pdf", "未收到完整的作者稿 PDF")
    try:
        reader = PdfReader(BytesIO(raw))
        if reader.is_encrypted or len(reader.pages) < 2:
            raise AccessIssue("body_missing", "无法确认作者稿正文")
        first = checked_first_page(reader, reader.pages[0])
        if ("[[PAGE " in first or not matches_heading(first)
                or re.findall(r"(?i)\barxiv:\s*([^\s]+)", first) != [version.identifier]):
            raise AccessIssue("pdf_identity", "作者稿 PDF 的版本、DOI 或题名不符")
        second = " ".join(measurement_text(reader.pages[1]).split())
        if len(second) < 300 or second == " ".join(first.split()) or len(first) + len(second) < 1000:
            raise AccessIssue("body_missing", "未确认作者稿中存在正文")
        return len(reader.pages)
    except AccessIssue:
        raise
    except Exception as exc:
        raise AccessIssue("pdf_identity", "无法核对作者稿 PDF") from exc
