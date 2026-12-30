"""Identity and usage checks shared by the public reading and PDF paths."""
from __future__ import annotations

import hashlib
import re
import unicodedata
from collections.abc import Iterator
from dataclasses import dataclass
from xml.etree import ElementTree as ET

from .article_ids import valid_pmcid, valid_pmid
from .core import VERSION_TYPES, doi_url, norm_doi, title_key, title_notice
from .models import SOURCE_QUARANTINE, Record
from .net import registry_failed

STORE = "https://pmc-oa-opendata.s3.amazonaws.com/"
MAX_ARTICLE_BYTES = 25 * 1024 * 1024
LICENSES = frozenset({"CC0", "CC BY", "CC BY-SA", "CC BY-NC", "CC BY-NC-SA", "CC BY-ND", "CC BY-NC-ND"})
_ORIGINAL_ONLY = frozenset({"CC BY-ND", "CC BY-NC-ND"})
READING_TYPES = frozenset({"research-article", "review-article", "systematic-review", "brief-report",
                           "case-report", "data-paper"})
_XLINK = "{http://www.w3.org/1999/xlink}href"
_ALI_REF = "{http://www.niso.org/schemas/ali/1.0/}license_ref"


class AccessIssue(ValueError):
    """Report a stable category, never the response body or request parameters."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def author_key(author: str) -> str:
    value = unicodedata.normalize("NFD", author).casefold()
    return " ".join("".join(c for c in value if not unicodedata.combining(c)).split())


def published_primary(locations: list[dict], doi: str) -> bool:
    """Anchor repository cross-links to one published primary identifier."""
    primary = [loc for loc in locations if loc.get("id") == "doi:" + doi]
    if len(primary) != 1:
        return False
    publication = primary[0]
    journal = publication.get("source")
    if (publication.get("doi") != doi_url(doi) or publication.get("landing_page_url") != doi_url(doi)
            or publication.get("version") != "publishedVersion" or publication.get("is_published") is not True
            or publication.get("is_accepted") is not True or not isinstance(journal, dict)
            or journal.get("type") not in ("journal", "conference") or registry_failed(journal)
            or journal.get("is_suspected_hijacked", False) is not False):
        return False
    return True


def safe_for_discovery(record: Record) -> bool:
    """Exclude known publication holds even when a caller supplied a PDF URL."""
    return bool(
        title_key(record.title) and not title_notice(record.title)
        and not record.source_notices and not record.input_conflicts
        and not any(t.strip().casefold() in VERSION_TYPES for t in record.publication_types)
        and record.identity_status in ("unverified", "verified")
        and SOURCE_QUARANTINE not in record.processing_warnings
        and (not record.pmcid or valid_pmcid(record.pmcid))
        and (not record.pmid or valid_pmid(record.pmid))
    )


def eligible(record: Record) -> bool:
    return bool(norm_doi(record.doi) and safe_for_discovery(record))


def _pmid(value: object) -> str:
    if type(value) is int:
        value = str(value)
    if not valid_pmid(value):
        raise AccessIssue("invalid_metadata", "PMID 格式异常")
    return str(value)


def converted_id(data: dict, doi: str) -> str:
    """Require a single consistent NCBI response to the requested DOI."""
    if not isinstance(data, dict) or registry_failed(data) or data.get("status", "ok") != "ok":
        return ""
    items = data.get("records")
    if not isinstance(items, list) or len(items) != 1:
        return ""
    row = items[0]
    key = norm_doi(doi)
    if (not isinstance(row, dict) or registry_failed(row) or row.get("status") or row.get("errmsg")
            or not key or norm_doi(row.get("doi")) != key
            or norm_doi(row.get("requested-id", doi)) != key
            or not valid_pmcid(row.get("pmcid"))):
        return ""
    if "pmid" in row:
        try:
            _pmid(row["pmid"])
        except AccessIssue:
            return ""
    return row["pmcid"].upper()


@dataclass(frozen=True)
class OpenFile:
    url: str
    checksum: str

    def check(self, raw: bytes) -> None:
        # Compare bytes with the platform inventory. This is not proof of identity or a signature.
        if hashlib.md5(raw, usedforsecurity=False).hexdigest() != self.checksum:
            raise AccessIssue("checksum_mismatch", "文件与平台清单的校验值不一致")


@dataclass(frozen=True)
class Publication:
    pmcid: str
    pmid: str
    version: int
    license_code: str
    files: dict[str, OpenFile]

    @property
    def original_only(self) -> bool:
        return self.license_code in _ORIGINAL_ONLY

    @property
    def manifest_url(self) -> str:
        return manifest_url(self.pmcid, self.version)


def manifest_url(pmcid: str, version: int = 1) -> str:
    if not valid_pmcid(pmcid) or type(version) is not int or not 1 <= version < 10000:
        raise AccessIssue("invalid_metadata", "PMC 编号或版本无效")
    key = f"{pmcid.upper()}.{version}"
    return f"{STORE}{key}/{key}.json"


def publication(item: dict, record: Record, pmcid: str, version: int = 1) -> Publication:
    """Accept files belonging to one named publication, never arbitrary storage URLs."""
    if not eligible(record) or not valid_pmcid(pmcid):
        raise AccessIssue("ineligible", "请先核对书目冲突和文献类型")
    pmcid = pmcid.upper()
    origin = manifest_url(pmcid, version)
    if (not isinstance(item, dict) or registry_failed(item) or type(item.get("version")) is not int
            or item["version"] != version or not isinstance(item.get("title"), str)):
        raise AccessIssue("invalid_metadata", "开放库清单或版本格式异常")
    pmid = _pmid(item["pmid"]) if "pmid" in item else ""
    if (item.get("pmcid") != pmcid or (record.pmcid and record.pmcid.upper() != pmcid)
            or norm_doi(item.get("doi")) != norm_doi(record.doi) or (record.pmid and pmid != record.pmid)):
        raise AccessIssue("identifier_conflict", "开放库编号与所选书目不符")
    if item.get("is_retracted") is True:
        raise AccessIssue("retracted", "开放库标记为已撤稿")
    if item.get("is_manuscript") is True:
        raise AccessIssue("manuscript", "此版本是作者稿，尚未确认正式出版版")
    if (item.get("is_retracted") is not False or item.get("is_manuscript") is not False
            or item.get("is_historical_ocr", False) is not False):
        raise AccessIssue("invalid_metadata", "未确认撤稿状态或出版类型")
    if title_notice(item["title"]):
        raise AccessIssue("notice", "题名含有出版通知")
    if title_key(item["title"]) != title_key(record.title):
        raise AccessIssue("title_conflict", "开放库题名与所选书目不符")
    code = item.get("license_code")
    if item.get("is_pmc_openaccess") is not True or not isinstance(code, str) or code not in LICENSES:
        raise AccessIssue("license_unconfirmed", "未确认可用的开放许可")
    files = {}
    for key, suffix in (("pdf", "pdf"), ("xml", "xml"), ("text", "txt")):
        path = origin.removeprefix(STORE).removesuffix("json") + suffix
        expected = re.escape("s3://pmc-oa-opendata/" + path)
        raw = item.get(key + "_url")
        if isinstance(raw, str) and (m := re.fullmatch(expected + r"\?md5=([0-9a-fA-F]{32})", raw)):
            files[key] = OpenFile(STORE + path, m[1].lower())
    if not files:
        raise AccessIssue("missing_file", "开放清单中没有匹配的原文件")
    return Publication(pmcid, pmid, version, code, files)


def original_text(raw: bytes, record: Record, pub: Publication) -> bytes:
    """Only expose the provider's own plain text for licenses with an ND condition."""
    pub.files["text"].check(raw)
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeError as exc:
        raise AccessIssue("invalid_text", "平台原文编码异常") from exc
    header = text[:10000].splitlines()

    def fields(prefix: str) -> list[str]:
        return [s.removeprefix(prefix).strip() for s in header if s.startswith(prefix)]

    if (len(text.strip()) < 300 or "\x00" in text or "ARTICLE INFORMATION" not in header
            or fields("PMCID:") != [pub.pmcid] or fields("Article version:") != [str(pub.version)]
            or [norm_doi(x) for x in fields("DOI:")] != [norm_doi(record.doi)]
            or (pub.pmid and fields("PMID:") != [pub.pmid])):
        raise AccessIssue("invalid_text", "平台文本中的出版信息不匹配")
    if fields("License URL:") and {_cc_code(url) for url in fields("License URL:")} != {pub.license_code}:
        raise AccessIssue("license_conflict", "文本许可与开放清单不符")
    return raw


def _cc_code(url: str) -> str:
    if re.fullmatch(r"https?://creativecommons\.org/publicdomain/zero/1\.0/?", url):
        return "CC0"
    if re.fullmatch(r"https?://creativecommons\.org/licenses/by/2\.0/uk/?", url):
        return "CC BY"
    match = re.fullmatch(
        r"https?://creativecommons\.org/licenses/(by(?:-nc)?(?:-nd|-sa)?)/(?:1\.0|2\.0|2\.5|3\.0|4\.0)/?", url)
    return "CC " + match[1].upper() if match else ""


def _article_license(meta: ET.Element, expected: str) -> tuple[str, str]:
    """Do not infer the article license from a caption, abstract, body link or reference."""
    urls = set()
    for node in meta.findall("./permissions/license"):
        if _XLINK in node.attrib:
            urls.add(node.get(_XLINK, "").strip())
        for ref in node.findall(_ALI_REF):
            urls.add((ref.text or "").strip())
    codes = {_cc_code(u) for u in urls}
    # A shared family name does not make two license versions interchangeable.
    canonical = {"https://" + u.split("://", 1)[-1].rstrip("/") + "/" for u in urls}
    if codes and (len(canonical) != 1 or "" in codes or (expected and codes != {expected})):
        raise AccessIssue("license_conflict", "原文许可与开放清单不一致或无法确认")
    return expected or next(iter(codes), ""), next(iter(canonical), "")


_BAD_BODY_TAGS = frozenset({
    "abstract", "trans-abstract", "table-wrap", "table-wrap-group", "table", "caption", "supplementary-material",
    "inline-supplementary-material", "fig", "fig-group", "ref-list", "back", "front", "fn", "fn-group",
    "sub-article", "response", "bio", "app", "app-group", "ack", "author-notes", "notes", "permissions",
})
_NOTICE_RELATIONS = re.compile(r"retract|errat|correct|concern|withdraw|corrigend|replac|republ", re.I)


def _excluded(node: ET.Element) -> bool:
    return (node.tag in _BAD_BODY_TAGS or (node.tag == "sec" and
            re.search("supplem|abstract|appendix|reference|acknowledg", node.get("sec-type", ""), re.I) is not None))


def _text(node: ET.Element) -> str:
    return " ".join("".join(node.itertext()).split())


def iter_reading_paragraphs(body: ET.Element) -> Iterator[tuple[ET.Element, str]]:
    """Keep the source node with each paragraph used to generate reading.txt."""
    # Only paragraphs reached through article sections count. Treat a paragraph with
    # nested block elements as one unit, excluding the content of tables and figures.
    def content(node):
        if node.text:
            yield node.text
        for element in node:
            if not _excluded(element):
                yield from content(element)
            if element.tail:
                yield element.tail

    todo = [body]
    while todo:
        node = todo.pop()
        if _excluded(node):
            continue
        if node.tag == "p":
            text = " ".join("".join(content(node)).split())
            if text:
                yield node, text
        elif node.tag in {"body", "sec", "list", "list-item", "disp-quote", "boxed-text"}:
            todo.extend(reversed(node))


def _paragraphs(body: ET.Element) -> list[str]:
    return [text for _, text in iter_reading_paragraphs(body)]


def parse_xml(raw: bytes) -> ET.Element:
    if (len(raw) > MAX_ARTICLE_BYTES or b"\0" in raw or b"<!ENTITY" in raw or b"<?xml-stylesheet" in raw
            or re.search(rb"<!DOCTYPE[^>]*\[", raw)):
        raise AccessIssue("invalid_xml", "不支持该 XML 格式")
    try:
        root = ET.fromstring(raw.decode("utf-8-sig"))
    except (UnicodeError, ET.ParseError, ValueError) as exc:
        raise AccessIssue("invalid_xml", "响应不是完整 XML") from exc
    stack = [(root, 1)]
    while stack:
        node, depth = stack.pop()
        if depth > 128:
            raise AccessIssue("invalid_xml", "原文嵌套层数超出限制")
        stack.extend((child, depth + 1) for child in node)
    return root


def _article_ids(meta: ET.Element, record: Record, pmcid: str, pmid: str, version: int) -> None:
    values: dict[str, list[str]] = {}
    for element in meta.findall("article-id"):
        kind = element.get("pub-id-type", "").strip().casefold()
        if kind not in {"doi", "pmcid", "pmcid-ver", "pmc", "pmcaid", "pmid", "manuscript"}:
            continue
        if len(element) or not (value := (element.text or "").strip()):
            raise AccessIssue("identifier_conflict", "原文编号格式异常")
        values.setdefault(kind, []).append(value)
    if values.get("manuscript"):
        raise AccessIssue("manuscript", "原文标记为作者稿")
    if not norm_doi(record.doi) or [norm_doi(s) for s in values.get("doi", [])] != [norm_doi(record.doi)]:
        raise AccessIssue("identifier_conflict", "原文 DOI 缺失、重复或不符")
    if (record.pmcid and record.pmcid.upper() != pmcid) or (record.pmid and record.pmid != pmid):
        raise AccessIssue("identifier_conflict", "原文编号和书目编号不一致")
    ids = set(values.get("pmcid", []))
    for key in ("pmc", "pmcaid"):
        ids.update("PMC" + s for s in values.get(key, []))
    for raw in values.get("pmcid-ver", []):
        code, _, number = raw.partition(".")
        if number != str(version):
            raise AccessIssue("version_conflict", "原文版本与所选出版版本不符")
        ids.add(code)
    if len(ids) > 1 or any(not valid_pmcid(s) or (pmcid and s != pmcid) for s in ids):
        raise AccessIssue("identifier_conflict", "原文 PMC 编号不一致")
    pmids = set(values.get("pmid", []))
    if len(pmids) > 1 or any(not valid_pmid(s) or (pmid and s != pmid) for s in pmids):
        raise AccessIssue("identifier_conflict", "原文 PMID 不一致")


@dataclass(frozen=True)
class Reading:
    text: str
    license_code: str
    article_type: str
    license_url: str = ""
    epub_date: str = ""

    @property
    def original_only(self) -> bool:
        return self.license_code in _ORIGINAL_ONLY


def inspect_article(root: ET.Element, record: Record, pmcid: str, *, pub: Publication | None = None,
                    require_pmc: bool = False, methods_page: bool = False) -> Reading:
    """Check the article front; unrelated identifiers in other sections carry no weight."""
    if root.tag != "article":
        raise AccessIssue("invalid_xml", "响应缺少文章根元素")
    kind = root.get("article-type")
    if kind not in READING_TYPES and not (methods_page and kind == "methods-article"):
        raise AccessIssue("not_article", "未确认是支持的出版文章类型")
    metas = root.findall("./front/article-meta")
    if len(metas) != 1 or len(root.findall("front")) != 1 or root.find(".//article") is not None:
        raise AccessIssue("invalid_xml", "文章信息缺失或不唯一")
    meta = metas[0]
    if any(_NOTICE_RELATIONS.search(node.get("related-article-type", ""))
           for node in meta.iter("related-article")):
        raise AccessIssue("notice", "原文标有更正、撤稿或其他出版变动")
    pmcid = pmcid.upper()
    _article_ids(meta, record, pmcid, pub.pmid if pub else record.pmid, pub.version if pub else 1)
    if require_pmc and (not pmcid or not any(e.get("pub-id-type") in {"pmcid", "pmc", "pmcaid"}
                                               for e in meta.findall("article-id"))):
        raise AccessIssue("identifier_conflict", "该途径未返回文章的 PMC 编号")
    titles = meta.findall("./title-group/article-title")
    translated = meta.findall("./title-group/trans-title-group/trans-title")
    if (len(titles) != 1 or not title_key(_text(titles[0])) or not title_key(record.title)
            or any(title_notice(_text(t)) for t in titles + translated)):
        raise AccessIssue("notice", "原文题名缺失、不唯一或标有出版通知")
    if not any(title_key(_text(t)) == title_key(record.title) for t in titles + translated):
        raise AccessIssue("title_conflict", "正文题名未确认")
    code, license_url = _article_license(meta, pub.license_code if pub else "")
    bodies = root.findall("body")
    if len(bodies) != 1:
        raise AccessIssue("body_missing", "原文缺少唯一正文")
    paragraphs = _paragraphs(bodies[0])
    text = "\n\n".join(paragraphs)
    if len(paragraphs) < 2 or len(text) < 300:
        raise AccessIssue("body_missing", "正文字数或段落不足")
    return Reading(text, code, root.attrib["article-type"], license_url)


def article_body(raw: bytes, record: Record, pmcid: str) -> str:
    return inspect_article(parse_xml(raw), record, pmcid).text
