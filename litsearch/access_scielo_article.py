"""Confirm a SciELO Brasil article across Crossref, the public journal page and SciELO XML."""
from __future__ import annotations

import re
from dataclasses import dataclass, replace
from datetime import date
from html.parser import HTMLParser

from . import access_scielo
from .access_checks import AccessIssue, Reading, author_key, inspect_article, parse_xml
from .access_registry import checked_timestamp, registered_version
from .core import norm_doi, registry_label
from .models import Record
from .net import Response, registry_failed

HOST = "www.scielo.br"
PAGE_LIMIT = 1_000_000
LICENSE = "https://creativecommons.org/licenses/by/4.0/"
_ENTRY = re.compile(r"https://www\.scielo\.br/scielo\.php\?script=sci_arttext&pid="
                    r"(S([0-9]{4}-[0-9]{3}[0-9X])((?:19|20)[0-9]{2})[0-9]{9})&(?:lng=en&)?tlng=en")
_PAGE = re.compile(r"(https://www\.scielo\.br/j/([a-z][a-z0-9-]{0,35})/a/([A-Za-z0-9]{23})/)"
                   r"\?(?:format=html&)?lang=en")
_LANG = "{http://www.w3.org/XML/1998/namespace}lang"


def endpoint(url: str) -> bool:
    return bool(_ENTRY.fullmatch(url))


def redirect(source: str, target: str) -> bool:
    return bool(endpoint(source) and _PAGE.fullmatch(target))


@dataclass(frozen=True)
class Registration:
    doi: str
    pid: str
    entry: str
    effective: str
    title: str
    journal: str
    issns: tuple[str, ...]
    authors: tuple[tuple[str, str], ...]
    year: str
    volume: str
    issue: str
    first: str
    last: str
    registered_on: date | None = None


@dataclass(frozen=True)
class Version:
    grant: Registration
    page: str
    journal_id: str
    key: str
    xml: str
    pdf: str
    subscript_title: str = ""

    def receipt(self) -> dict:
        return {"url": self.page, "status": "vor", "registry": access_scielo.registry_url(self.grant.doi),
                "entry": self.grant.entry, "pid": self.grant.pid, "scielo_id": self.key,
                "license": "CC BY 4.0", "effective": self.grant.effective}


def _version(grant: Registration, page: str) -> Version:
    hit = _PAGE.fullmatch(page)
    if not hit:
        raise AccessIssue("invalid_response", "SciELO 文章地址无效")
    return Version(grant, page, hit[2], hit[3], hit[1] + "?format=xml&lang=en", hit[1] + "?lang=en&format=pdf")


def _subscript_title(marked: str, plain: str) -> bool:
    # Some journals include literal, escaped JATS markup in citation_title.
    # Never drop arbitrary HTML, a sign, an exponent or the value itself.
    return (isinstance(marked, str) and marked != plain
            and re.sub(r"(?<=[A-Za-z])<sub>([0-9]{1,4})</sub>(?![0-9])", r"\1", marked) == plain)


def _same_title(meta, version: Version) -> bool:
    titles = meta.findall("title-group/article-title")
    if len(titles) != 1 or _values(meta, "title-group/article-title") != [version.grant.title]:
        return False
    title = titles[0]
    if not version.subscript_title:
        return not any(node.tag in {"sub", "sup"} for node in title.iter())
    if any(child.tag != "sub" or child.attrib or len(child) for child in title):
        return False
    marked = (title.text or "") + "".join(
        f"<sub>{child.text or ''}</sub>{child.tail or ''}" for child in title)
    return " ".join(marked.split()) == version.subscript_title


def valid_file(version: Version, url: str) -> bool:
    """A file address alone is never an endpoint. Both links must belong to this edition."""
    if not isinstance(version, Version) or not isinstance(version.grant, Registration):
        return False
    grant = version.grant
    if not all(isinstance(x, str) and x for x in (grant.entry, grant.doi, version.page, url)):
        return False
    hit = _ENTRY.fullmatch(grant.entry)
    if version.subscript_title != "" and not _subscript_title(version.subscript_title, grant.title):
        return False
    return bool(hit and hit[1] == grant.pid and hit[2] in grant.issns and hit[3] == grant.year
                and access_scielo.registry_url(grant.doi) and _PAGE.fullmatch(version.page)
                and replace(version, subscript_title="") in (
                    _version(grant, version.page), replace(_version(grant, version.page), pdf=""))
                and url in (version.xml, version.pdf))


def _label(value) -> str:
    if not isinstance(value, str) or not value.strip() or re.search(r"[\x00-\x1f<>]", value):
        raise ValueError
    return " ".join(value.split())


def _names(work: dict, record: Record) -> tuple[tuple[str, str], ...]:
    items = work["author"]
    if not isinstance(items, list) or not 1 <= len(items) <= 250:
        raise ValueError
    if any(not isinstance(a, dict) or registry_failed(a) or "name" in a for a in items):
        raise ValueError
    names = tuple((_label(a["family"]), _label(a["given"])) for a in items)
    if record.authors:
        full = [author_key(f"{first} {last}") for last, first in names]
        short = [author_key(last + " " + "".join(p[0] for p in first.split())) for last, first in names]
        if [author_key(_label(x)) for x in record.authors] not in (full, short):
            raise ValueError
    return names


def _dates(work: dict, year: str, effective: str):
    for name in ("issued", "published", "published-online"):
        obj = work[name]
        if not isinstance(obj, dict) or registry_failed(obj) or obj != work["published"]:
            raise ValueError
        if not isinstance(obj.get("date-parts"), list):
            raise ValueError
        row, = obj["date-parts"]
        if not isinstance(row, list) or not 1 <= len(row) <= 3 or not all(type(n) is int for n in row):
            raise ValueError
        if str(row[0]) != year or date(*(row + [1] * (3 - len(row)))).isoformat() != effective[:10]:
            raise ValueError


def registration(data: dict, record: Record) -> Registration:
    doi = norm_doi(record.doi)
    if record.pmcid or not access_scielo.registry_url(doi):
        raise AccessIssue("not_applicable", "仅用于无 PMC 编号的 SciELO 巴西站文章")
    work, active = registered_version(data, record, platform="SciELO", prefix="10.1590", member="530")
    try:
        primary = work["resource"]["primary"]
        entry = re.sub(r"^http://", "https://", primary["URL"])
        match = _ENTRY.fullmatch(entry)
        if (not match or work.get("alternative-id") != [match[1]] or registry_failed(work["resource"])
                or registry_failed(primary) or work.get("publisher") != "FapUNIFESP (SciELO)"
                or work.get("language", "en") != "en"):
            raise ValueError
        # This route uses the formal article page, never a similarity-checking file.
        links = work.get("link", [])
        if not isinstance(links, list) or any(not isinstance(i, dict) or registry_failed(i) for i in links):
            raise ValueError
        if any(i.get("intended-application") == "text-mining" for i in links):
            direct = access_scielo.publication(data, record)
            if direct.pid != match[1] or not direct.file.endswith("&tlng=en"):
                raise ValueError
        issns = work["ISSN"]
        if (not isinstance(issns, list) or not 1 <= len(issns) <= 2 or match[2] not in issns
                or not all(re.fullmatch(r"[0-9]{4}-[0-9]{3}[0-9X]", x) for x in issns)
                or len(set(issns)) != len(issns) or not set(record.standard_numbers or ()).issubset(issns)):
            raise ValueError
        _dates(work, match[3], active)
        volume, issue = work["volume"], work.get("issue", "")
        # Continuous publication with an e-location can omit the issue. The
        # PID's first slot is not evidence of a printed issue number.
        if not re.fullmatch(r"[1-9][0-9]{0,4}", volume):
            raise ValueError
        if "issue" in work:
            if (not re.fullmatch(r"(?:[1-9][0-9]{0,4}|spe[1-9][0-9]?)", issue)
                    or work.get("journal-issue", {}).get("issue", issue) != issue):
                raise ValueError
        elif "journal-issue" in work or "article-number" not in work or match[1][-9:-5] != "0001":
            raise ValueError
        if "page" in work and "article-number" not in work:
            first, last = work["page"].split("-")
            if not all(re.fullmatch(r"[1-9][0-9]{0,6}", s) for s in (first, last)) or int(first) >= int(last):
                raise ValueError
        elif "page" not in work and re.fullmatch(r"e[0-9]{3,18}", work["article-number"]):
            first, last = work["article-number"], ""
        else:
            raise ValueError
        if not isinstance(work["container-title"], list):
            raise ValueError
        journal, = work["container-title"]
        journal = _label(registry_label(_label(journal)))
        title = _label(work["title"][0])
        if (title.removesuffix(".") != _label(record.title).removesuffix(".")
                or (record.journal and author_key(record.journal) != author_key(journal))
                or any(a and a != b for a, b in ((record.year, match[3]), (record.volume, volume),
                    (record.issue, issue), (record.pages, work.get("page", first)),
                    (record.article_number, work.get("article-number", ""))))):
            raise ValueError
        try:
            registered_on = checked_timestamp(work.get("created")).date()
        except (ValueError, OverflowError, OSError):
            registered_on = None
        return Registration(doi, match[1], entry, active, title, journal, tuple(sorted(issns)),
                            _names(work, record), match[3], volume, issue, first, last, registered_on)
    except AccessIssue:
        raise
    except (ValueError, TypeError, KeyError, AttributeError, OverflowError) as exc:
        raise AccessIssue("identifier_conflict", "SciELO 登记的文章、期刊、作者或出版信息不符") from exc


class _Page(HTMLParser):
    def __init__(self):
        super().__init__()
        self.phase = "start"
        self.fields: dict[str, list[str]] = {}
        self.licenses: list[str] = []
        self.skip = 0

    def handle_starttag(self, tag, attrs):
        if tag in {"script", "style", "template", "noscript"}:
            self.skip += 1
        if self.skip:
            return
        if tag == "head":
            if self.phase != "start":
                raise ValueError
            self.phase = "head"
        if tag == "body":
            if self.phase != "after":
                raise ValueError
            self.phase = "body"
        if tag not in {"a", "meta", "link"}:
            return
        fields = dict(attrs)
        if len(fields) != len(attrs):
            raise ValueError
        if tag == "meta":
            for key in ("name", "property"):
                name = (fields.get(key) or "").strip().casefold()
                if name.startswith("citation_") or name == "og:url":
                    if self.phase != "head" or {"name", "property"}.issubset(fields):
                        raise ValueError
                    self.fields.setdefault(name, []).append(fields.get("content") or "")
        elif (fields.get("aria-label") or "").startswith("Access license information"):
            if self.phase != "body" or tag != "a":
                raise ValueError
            self.licenses.append(fields.get("href"))
        elif "license" in (fields.get("rel") or "").lower().split() and fields.get("href") != LICENSE:
            raise AccessIssue("license_conflict", "期刊页的许可声明不一致")

    def handle_endtag(self, tag):
        if tag in {"script", "style", "template", "noscript"}:
            self.skip -= 1
            if self.skip < 0:
                raise ValueError
        elif not self.skip and tag in {"head", "body"}:
            if self.phase != tag:
                raise ValueError
            self.phase = "after" if tag == "head" else "done"


def _same_doi(values: list[str], doi: str) -> bool:
    # This endpoint only takes ASCII suffixes. Do not strip prefixes or punctuation.
    return len(values) == 1 and values[0].isascii() and values[0].lower() == doi


def published(response: Response, grant: Registration) -> Version:
    url = response.final_url
    if (response.status != 200 or not isinstance(response.body, bytes) or len(response.body) > PAGE_LIMIT
            or not isinstance(response.content_type, str)
            or response.content_type.split(";")[0].strip().lower() != "text/html"
            or not isinstance(url, str) or not redirect(grant.entry, url)):
        raise AccessIssue("invalid_response", "SciELO 文章页地址或响应无效")
    version = _version(grant, url)
    parser = _Page()
    try:
        parser.feed(response.body.decode("utf-8-sig"))
        parser.close()
    except AccessIssue:
        raise
    except (ValueError, AssertionError) as exc:
        raise AccessIssue("invalid_metadata", "SciELO 文章页格式异常") from exc
    if parser.phase != "done" or parser.skip:
        raise AccessIssue("invalid_response", "未收到完整的 SciELO 文章页")
    if not parser.licenses or any(x != LICENSE for x in parser.licenses):
        raise AccessIssue("license_conflict", "文章页未确认相同的 CC BY 4.0 许可")
    f = parser.fields
    titles = f.get("citation_title", [])
    if len(titles) == 1 and _subscript_title(titles[0], grant.title):
        version = replace(version, subscript_title=titles[0])
    expected = {"title": version.subscript_title or grant.title, "journal_title": grant.journal, "language": "en",
                "publication_date": grant.year, "volume": grant.volume,
                "article_type": "research-article", "firstpage": grant.first, "xml_url": version.xml}
    if (f.get("og:url") != [url] or any(f.get("citation_" + k) != [v] for k, v in expected.items())
            or not _same_doi(f.get("citation_doi", []), grant.doi)
            or f.get("citation_number", []) != ([grant.issue] if grant.issue else [])
            or f.get("citation_lastpage", []) != ([grant.last] if grant.last else [])
            or f.get("citation_author") != [f"{last}, {first}" for last, first in grant.authors]
            or sorted(f.get("citation_issn", ())) != list(grant.issns)
            or any(x in f for x in ("citation_pmid", "citation_pmcid", "citation_retraction_date"))):
        raise AccessIssue("identifier_conflict", "SciELO 文章页的书目信息或正文地址与登记不符")
    if "citation_pdf_url" not in f:
        return replace(version, pdf="")
    if f.get("citation_pdf_url") != [version.pdf]:
        raise AccessIssue("identifier_conflict", "SciELO 文章页未提供同一版本的 PDF 地址")
    return version


def _values(node, path: str) -> list[str]:
    return [" ".join("".join(n.itertext()).split()) for n in node.findall(path)]


def _publication_dates(meta, grant: Registration) -> str:
    dates = meta.findall("pub-date")
    if dates and all(_values(d, "year") == [grant.year] for d in dates):
        return ""
    # A registration timestamp alone is not a publication date. Only the
    # explicit XML e-publication day can establish an earlier online year.
    epub = meta.findall("pub-date[@pub-type='epub']")
    collection = meta.findall("pub-date[@pub-type='collection']")
    stamp = grant.registered_on
    if (len(dates) == 2 and len(epub) == len(collection) == 1
            and stamp and stamp.year + 1 == int(grant.year)
            and epub[0].attrib == {"pub-type": "epub"} and len(epub[0]) == 3
            and collection[0].attrib == {"pub-type": "collection"} and len(collection[0]) == 1
            and not any(field.attrib or len(field) for d in dates for field in d)
            and _values(collection[0], "year") == [grant.year]
            and _values(epub[0], "year") == [str(stamp.year)]
            and _values(epub[0], "month") == [f"{stamp.month:02d}"]
            and _values(epub[0], "day") == [f"{stamp.day:02d}"]):
        return stamp.isoformat()
    raise AccessIssue("identifier_conflict", "SciELO 正文的在线日期或卷期年份不符")


def article(raw: bytes, version: Version, record: Record) -> Reading:
    grant = version.grant
    root = parse_xml(raw)
    reading = inspect_article(root, record, "")
    if (not valid_file(version, version.xml) or grant.doi != norm_doi(record.doi)
            or root.get(_LANG) != "en" or root.get("specific-use") not in {"sps-1.8", "sps-1.9"}
            or reading.article_type != "research-article" or len(root.findall("front/journal-meta")) != 1):
        raise AccessIssue("version_conflict", "未确认 SciELO 正式版正文")
    journal = root.find("front/journal-meta")
    meta = root.find("front/article-meta")
    licenses = meta.findall("permissions/license")
    if (reading.license_code != "CC BY" or reading.license_url != LICENSE or len(licenses) != 1
            or licenses[0].get("license-type") != "open-access" or licenses[0].get(_LANG) != "en"):
        raise AccessIssue("license_conflict", "SciELO 正文与登记的许可不同")
    ids = "article-id[@pub-id-type='publisher-id']"
    if (_values(journal, "journal-id[@journal-id-type='publisher-id']") != [version.journal_id]
            or sorted(_values(journal, "issn")) != list(grant.issns)
            or _values(journal, "journal-title-group/journal-title") != [grant.journal]
            or _values(meta, ids + "[@specific-use='scielo-v3']") != [version.key]
            or _values(meta, ids + "[@specific-use='scielo-v2']") != [grant.pid]
            or not _same_doi(_values(meta, "article-id[@pub-id-type='doi']"), grant.doi)
            or not _same_title(meta, version)
            or _values(meta, "volume") != [grant.volume]
            or _values(meta, "issue") != ([grant.issue] if grant.issue else [])
            or _values(meta, "fpage") != ([grant.first] if grant.last else [])
            or _values(meta, "lpage") != ([grant.last] if grant.last else [])
            or _values(meta, "elocation-id") != ([] if grant.last else [grant.first])):
        raise AccessIssue("identifier_conflict", "SciELO 正文的版本编号或出版信息不符")
    epub_date = _publication_dates(meta, grant)
    authors = meta.findall("contrib-group/contrib[@contrib-type='author']")
    if len(authors) != len(grant.authors) or any(
            len(a.findall("name")) != 1 or _values(a, "name/surname") != [last]
            or _values(a, "name/given-names") != [first]
            for a, (last, first) in zip(authors, grant.authors)):
        raise AccessIssue("identifier_conflict", "SciELO 正文的作者不符")
    return replace(reading, epub_date=epub_date)
