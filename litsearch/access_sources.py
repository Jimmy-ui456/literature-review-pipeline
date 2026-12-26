"""Resolve public identifiers and published files through fixed service endpoints."""
from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import replace
from datetime import date
from urllib.parse import urlencode
from xml.etree import ElementTree as ET

from .access_checks import AccessIssue, Publication, converted_id, eligible, manifest_url, parse_xml, publication
from .article_ids import IdentifierIssue, check_epmc_ids, valid_pmcid, valid_pmid
from .core import VERSION_TYPES, doi_url, norm_doi, title_key, title_notice
from .models import Record
from .net import HttpClient, NetworkError, registry_failed, registry_page_failed

CONVERTER = "https://pmc.ncbi.nlm.nih.gov/tools/idconv/api/v1/articles/"
EUROPE = "https://www.ebi.ac.uk/europepmc/webservices/rest/"
OAI = "https://pmc.ncbi.nlm.nih.gov/api/oai/v1/mh/"
_OAI_NS = "{http://www.openarchives.org/OAI/2.0/}"
_JATS_NS = "{https://jats.nlm.nih.gov/ns/archiving/1.4/}"
_PLOS = {
    "pone": "plosone", "pbio": "plosbiology", "pmed": "plosmedicine", "pgen": "plosgenetics",
    "pcbi": "ploscompbiol", "ppat": "plospathogens", "pntd": "plosntds", "pdig": "digitalhealth",
    "pgph": "globalpublichealth", "pclm": "climate", "pwat": "water", "psus": "sustainabilitytransformation",
}


def alex_url(doi: str) -> str:
    resolver = doi_url(doi)
    if not resolver or any(p in (".", "..") for p in resolver.split("/")):
        raise AccessIssue("ineligible", "无法确认 DOI")
    return ("https://api.openalex.org/works/" + resolver
            + "?select=id,doi,title,ids,type,is_retracted,open_access,locations")


def converter_url(doi: str) -> str:
    if "," in doi:
        raise AccessIssue("no_pmcid", "此 DOI 会被编号服务拆成多篇")
    return CONVERTER + "?" + urlencode({"ids": doi, "format": "json"})


def versions_url(pmcid: str) -> str:
    if not valid_pmcid(pmcid):
        raise AccessIssue("invalid_metadata", "PMC 编号无效")
    return CONVERTER + "?" + urlencode({"ids": pmcid.upper(), "versions": "yes", "format": "json"})


def _converter_row(data: dict) -> dict:
    if not isinstance(data, dict) or registry_failed(data) or data.get("status", "ok") != "ok":
        raise AccessIssue("invalid_metadata", "编号服务未返回有效结果")
    rows = data.get("records")
    if not isinstance(rows, list):
        raise AccessIssue("invalid_metadata", "编号服务未返回记录列表")
    if rows == []:
        raise AccessIssue("no_pmcid", "编号服务中未找到 PMC 编号")
    if len(rows) != 1 or not isinstance(rows[0], dict):
        raise AccessIssue("identifier_conflict", "编号转换结果不唯一或格式异常")
    return rows[0]


def resolve_id(data: dict, record: Record) -> str:
    row = _converter_row(data)
    if (row.get("status") == "error" and row.get("errmsg") == "Identifier not found in PMC"
            and not row.get("pmcid") and norm_doi(row.get("requested-id")) == norm_doi(record.doi)
            and norm_doi(row.get("doi", record.doi)) == norm_doi(record.doi)):
        raise AccessIssue("no_pmcid", "此 DOI 未匹配到 PMC 编号")
    pmcid = converted_id(data, record.doi)
    if (not pmcid or (record.pmcid and record.pmcid.upper() != pmcid)
            or (record.pmid and "pmid" in row and str(row["pmid"]) != record.pmid)):
        raise AccessIssue("identifier_conflict", "编号转换结果和原书目不一致")
    return pmcid


def current_version(data: dict, record: Record, pmcid: str) -> int:
    """Select only NCBI's explicitly current publication. Do not guess a suffix."""
    row = _converter_row(data)
    versions = row.get("versions")
    if (not valid_pmcid(pmcid) or not eligible(record) or registry_failed(row)
            or row.get("status") or row.get("errmsg") or row.get("pmcid") != pmcid
            or (record.pmcid and record.pmcid.upper() != pmcid) or row.get("requested-id", pmcid) != pmcid
            or norm_doi(row.get("doi")) != norm_doi(record.doi)
            or (record.pmid and str(row.get("pmid")) != record.pmid)
            or not isinstance(versions, list) or not versions):
        raise AccessIssue("version_conflict", "版本清单缺失或书目不符")
    found = set()
    active = []
    for v in versions:
        if (not isinstance(v, dict) or registry_failed(v) or type(v.get("current")) is not bool
                or not isinstance(v.get("pmcid"), str)
                or not (match := re.fullmatch(re.escape(pmcid) + r"\.([1-9][0-9]{0,3})", v["pmcid"]))
                or match[1] in found):
            raise AccessIssue("version_conflict", "版本编号重复或格式异常")
        found.add(match[1])
        if v["current"]:
            if v.get("mid") or norm_doi(v.get("doi")) != norm_doi(record.doi):
                raise AccessIssue("version_conflict", "当前版本是作者稿或 DOI 不符")
            active.append(int(match[1]))
    if len(active) != 1:
        raise AccessIssue("version_conflict", "未找到唯一的当前版本")
    return active[0]


def europe_query(doi: str) -> str:
    if not re.fullmatch(r"10\.[0-9]+/[-._A-Za-z0-9()/]+", doi):
        raise AccessIssue("no_pmcid", "此 DOI 不适合直接查询 PMC 编号")
    return EUROPE + "search?" + urlencode(
        {"query": f'DOI:"{doi}"', "format": "json", "resultType": "core", "pageSize": 2})


def _europe_row(row: dict, record: Record) -> None:
    # Inspect publication relations before considering a different provider.
    from .verification import _publication_signals

    try:
        check_epmc_ids(row)
    except IdentifierIssue as exc:
        raise AccessIssue("identifier_conflict", "Europe PMC 编号无法核对") from exc
    retracted, warning, complete = _publication_signals(row, "europepmc")
    if retracted:
        raise AccessIssue("retracted", "Europe PMC 标有撤稿信息")
    if warning or not complete:
        raise AccessIssue("notice", "Europe PMC 出版通知需要核对")
    types = row.get("pubTypeList", {}).get("pubType", [])
    if any(t.strip().casefold() in VERSION_TYPES for t in types):
        raise AccessIssue("not_article", "尚未确认出版版本")
    if (("doi" in row and norm_doi(row["doi"]) != norm_doi(record.doi))
            or ("pmid" in row and (not valid_pmid(row["pmid"]) or (record.pmid and row["pmid"] != record.pmid)))
            or (record.pmid and row.get("source") == "MED" and row.get("id") != record.pmid)
            or (record.pmcid and row.get("pmcid") and record.pmcid.upper() != row["pmcid"].upper())):
        raise AccessIssue("identifier_conflict", "Europe PMC 返回的书目编号不符")
    if (not isinstance(row.get("title"), str) or title_notice(row["title"])
            or title_key(row["title"]) != title_key(record.title)):
        raise AccessIssue("title_conflict", "Europe PMC 题名不符")


def europe_id(data: dict, record: Record) -> str:
    if (not isinstance(data, dict) or registry_page_failed(data, "resultList", "result")
            or type(data.get("hitCount")) is not int):
        raise AccessIssue("invalid_metadata", "Europe PMC 未返回有效记录数")
    container = data.get("resultList")
    rows = container.get("result") if isinstance(container, dict) else None
    if data["hitCount"] == 0 and rows == []:
        raise AccessIssue("no_pmcid", "Europe PMC 未找到此 DOI")
    if (not isinstance(rows, list) or len(rows) != data["hitCount"] or not 1 <= len(rows) <= 2
            or any(not isinstance(row, dict) for row in rows)):
        raise AccessIssue("identifier_conflict", "Europe PMC 结果不唯一或格式异常")
    for row in rows:
        _europe_row(row, record)
    if len(rows) == 2:
        # A newly indexed article can have two complementary views. Never merge two
        # works on title alone. The file inventory must bind the DOI, PMID and PMCID.
        med, row = rows if rows[0].get("source") == "MED" else rows[::-1]
        if (not record.pmid or med.get("source") != "MED" or row.get("source") != "PMC"
                or med.get("pmid") != record.pmid or med.get("pmcid") or med.get("fullTextIdList")
                or norm_doi(med.get("doi")) != norm_doi(record.doi)
                or row.get("pmcid") != row.get("id")
                or row.get("fullTextIdList", {}).get("fullTextId") != [row.get("pmcid")]):
            raise AccessIssue("identifier_conflict", "Europe PMC 的两条记录无法一一对应")
    else:
        row = rows[0]
        if norm_doi(row.get("doi")) != norm_doi(record.doi):
            raise AccessIssue("identifier_conflict", "Europe PMC 未返回所查询的 DOI")
    if not row.get("pmcid"):
        raise AccessIssue("no_pmcid", "书目未给出 PMC 编号")
    if row.get("isOpenAccess") != "Y":
        raise AccessIssue("license_unconfirmed", "Europe PMC 未标为开放获取")
    return row["pmcid"].upper()


def _check_europe_query(data: dict, record: Record) -> None:
    request = data.get("request")
    if (not isinstance(request, dict) or registry_failed(request)
            or request.get("queryString") != f'DOI:"{norm_doi(record.doi)}"'
            or request.get("resultType") != "core" or type(request.get("pageSize")) is not int
            or request["pageSize"] != 2 or request.get("cursorMark") != "*" or request.get("synonym") is not False):
        raise AccessIssue("invalid_metadata", "备用书目响应与请求不符")


def _journal_record(row: dict) -> bool:
    kinds = {s.strip().lower() for s in row.get("pubTypeList", {}).get("pubType", [])}
    return ("journal article" in kinds and not kinds & {"editorial", "letter", "comment", "commentary", "news"}
            and all(row.get(k) == "N" for k in ("authMan", "epmcAuthMan", "nihAuthMan")))


def europe_candidate(data: dict, record: Record) -> tuple[str, str]:
    """Return a PMCID and, only for split records, a PMID still requiring inventory and XML proof."""
    container = data.get("resultList") if isinstance(data, dict) else None
    rows = container.get("result") if isinstance(container, dict) else None
    if (record.pmid or not isinstance(rows, list) or len(rows) != 2
            or not all(isinstance(row, dict) for row in rows)):
        return europe_id(data, record), ""
    med, pmc = rows if rows[0].get("source") == "MED" else rows[::-1]
    pmid = med.get("pmid")
    if not valid_pmid(pmid):
        raise AccessIssue("identifier_conflict", "未能从两条记录中核实 PMID")
    pmcid = europe_id(data, replace(record, pmid=pmid))
    _check_europe_query(data, record)
    # Neither title equality nor a DOI query binds the two views by itself.
    # Limit the hint to two views of the same published journal article.
    authors = med.get("authorString")
    year = med.get("pubYear")
    try:
        published = date.fromisoformat(med.get("firstPublicationDate"))
    except (TypeError, ValueError) as exc:
        raise AccessIssue("invalid_metadata", "两条记录缺少可核对的首发日期") from exc
    if (not isinstance(authors, str) or not authors.strip() or authors != pmc.get("authorString")
            or year != str(published.year) or year != pmc.get("pubYear")
            or (record.year and str(record.year) != year)
            or published.isoformat() != med["firstPublicationDate"]
            or published.isoformat() != pmc.get("firstPublicationDate")):
        raise AccessIssue("identifier_conflict", "无法将两条记录的作者或出版时间对应")
    if (not _journal_record(med) or not _journal_record(pmc)
            or med.get("publicationStatus") not in ("epublish", "ppublish")
            or med.get("inPMC") != "N" or med.get("inEPMC") != "N"
            or pmc.get("inPMC") != "Y" or pmc.get("inEPMC") != "Y"):
        raise AccessIssue("version_conflict", "两条记录未能确认同一正式期刊文章")
    if pmc.get("license") != "cc by" or med.get("license", "cc by") != "cc by":
        raise AccessIssue("license_unconfirmed", "无法确认两条记录的许可")
    return pmcid, pmid


def independent_pmid(data: dict, record: Record, pmcid: str) -> str:
    """Require one complete MED record before reading XML without an inventory."""
    if europe_id(data, record) != pmcid or data["hitCount"] != 1:
        raise AccessIssue("identifier_conflict", "备用书目不能唯一确定 PMC 原文")
    _check_europe_query(data, record)
    row = data["resultList"]["result"][0]
    pmid = row.get("pmid")
    if (row.get("source") != "MED" or not valid_pmid(pmid) or row.get("id") != pmid
            or row.get("fullTextIdList") != {"fullTextId": [pmcid]}):
        raise AccessIssue("identifier_conflict", "备用书目缺少对应的 PMID 或全文编号")
    if not _journal_record(row) or row.get("publicationStatus") not in ("epublish", "ppublish"):
        raise AccessIssue("version_conflict", "备用书目未确认期刊出版版")
    if row.get("inPMC") != "Y" or row.get("inEPMC") != "Y" or row.get("license") != "cc by":
        raise AccessIssue("license_unconfirmed", "备用书目未明确开放全文和许可")
    return pmid


def _marked_title(indexed: str, original: str) -> str:
    """Predict only extra breaks inside lower-case words. Never remove a character from the selection."""
    if not original or "\u00ad" in indexed + original or len(indexed) > 4096:
        return ""
    shown = indexed.removesuffix(".") if not original.endswith(".") else indexed
    # MED can render a numeric locant's prime as ASCII. Match only this
    # direction. Both original files must still contain the literal U+2032.
    if "′" in original and "'" not in original:
        shown = re.sub(r"(?<=[0-9])'(?=-)", "′", shown)
    marked = []
    pos = 0
    for ch in shown:
        if pos < len(original) and original[pos] == ch:
            marked.append(ch)
            pos += 1
        elif (ch == "-" and 0 < pos < len(original) and marked[-1] != "\u00ad"
              and re.fullmatch("[a-z]{2}", original[pos - 1:pos + 1])):
            marked.append("\u00ad")
        else:
            return ""
    return "".join(marked) if pos == len(original) and "\u00ad" in marked else ""


def _matching_citation(row: dict, record: Record) -> bool:
    info, people = row.get("journalInfo"), row.get("authorList")
    if not isinstance(info, dict) or not isinstance(people, dict):
        return False
    journal, authors = info.get("journal"), people.get("author")
    if (not isinstance(journal, dict) or not isinstance(authors, list)
            or not record.authors or len(authors) != len(record.authors)
            or not record.year or record.year != row.get("pubYear")
            or not record.volume or record.volume != info.get("volume")
            or not record.issue or info.get("issue") not in (record.issue, "Pt " + record.issue)
            or not record.pages or not isinstance(row.get("pageInfo"), str)
            or not record.standard_numbers or journal.get("issn") not in record.standard_numbers
            or journal.get("essn", journal.get("issn")) not in record.standard_numbers):
        return False
    pages = record.pages
    if row["pageInfo"] != pages:
        # A repeated prefix and leading digits may be elided, e.g. o1254-o1255 → o1254-5.
        pair = re.fullmatch(r"([a-z]*)([0-9]+)-\1([0-9]+)", pages)
        if (not pair or pair[2][:-1] != pair[3][:-1] or pair[3][-1] <= pair[2][-1]
                or row["pageInfo"] != pair[1] + pair[2] + "-" + pair[3][-1]):
            return False
    for entry, name in zip(authors, record.authors, strict=True):
        if not isinstance(entry, dict) or entry.get("suffix") or entry.get("collectiveName"):
            return False
        first, last = entry.get("firstName"), entry.get("lastName")
        if (not isinstance(first, str) or not isinstance(last, str) or not last
                or not re.search(r"[^\W\d_]{2}", first)
                or re.sub(r"\b([^\W\d_])\.(?= )", r"\1", name) != first + " " + last):
            return False
        initials = "".join(s[0] for s in re.split(r"[- ]+", first) if s)
        if entry.get("initials") != initials or entry.get("fullName") != last + " " + initials:
            return False
    return True


def europe_selection(data: dict, record: Record) -> tuple[str, str, str]:
    """Return provisional IDs and an optional exact title required in both original files."""
    try:
        pmcid, pmid = europe_candidate(data, record)
        return pmcid, pmid, ""
    except AccessIssue as issue:
        if issue.code != "title_conflict" or data["hitCount"] != 1:
            raise
        row = data["resultList"]["result"][0]
        title, pmcid = row.get("title"), row.get("pmcid")
        if not isinstance(title, str) or not valid_pmcid(pmcid) or not _matching_citation(row, record):
            raise
        marked = _marked_title(title, record.title)
        if not marked:
            raise
        # Check the indexed citation on its own terms. It cannot authorize a
        # file; the inventory and its hashed XML must prove every U+00AD.
        try:
            pmid = independent_pmid(data, replace(record, title=title), pmcid)
        except AccessIssue as exc:
            raise issue from exc
        return pmcid, pmid, marked


def check_independent_ids(tree: ET.Element, pmcid: str, pmid: str, version: int = 1) -> None:
    """Require the XML itself to name each of the expected identifiers and the version."""
    ids = tree.findall("./front/article-meta/article-id")
    for kind, expected in (("pmcid", pmcid), ("pmid", pmid), ("pmcid-ver", f"{pmcid}.{version}")):
        found = [(node.text or "").strip() for node in ids if node.get("pub-id-type", "").strip().lower() == kind]
        if found != [expected]:
            raise AccessIssue("identifier_conflict" if kind != "pmcid-ver" else "version_conflict",
                              "备用正文缺少唯一、匹配的书目和版本编号")


def resolve_publication(pmcid: str, lookup: Callable[[str, int], Publication],
                        current: Callable[[str], int]) -> Publication:
    """Consult the version service for a missing or manuscript first version only."""
    try:
        return lookup(pmcid, 1)
    except AccessIssue as first:
        if first.code not in {"not_found", "manuscript"}:
            raise
        try:
            version = current(pmcid)
        except AccessIssue as exc:
            if exc.code in {"outside_selection", "cancelled", "request_limit", "identifier_conflict",
                             "notice", "retracted"}:
                raise
            raise first from exc
        if version == 1:
            raise
    return lookup(pmcid, version)


def inventory(record: Record, pmcid: str, client: HttpClient, timeout: int) -> Publication:
    if not eligible(record) or not valid_pmcid(pmcid) or (record.pmcid and record.pmcid.upper() != pmcid.upper()):
        raise AccessIssue("ineligible", "书目与开放文章编号不一致")

    def lookup(key: str, version: int) -> Publication:
        try:
            data = client.get_json(manifest_url(key, version), timeout=timeout)
        except NetworkError as exc:
            if exc.status == 404:
                raise AccessIssue("not_found", "开放清单中未找到这个版本") from exc
            raise
        return publication(data, record, key, version)

    def current(key: str) -> int:
        return current_version(client.get_json(versions_url(key), timeout=timeout), record, key)

    return resolve_publication(pmcid.upper(), lookup, current)


def pmc_files(record: Record, pmcid: str, client: HttpClient, timeout: int) -> dict[str, str]:
    """Compatibility view for PDF discovery. Never take a server-supplied URL verbatim."""
    try:
        pub = inventory(record, pmcid, client, timeout)
    except AccessIssue:
        return {}
    return {kind: entry.url for kind, entry in pub.files.items() if kind in {"xml", "pdf"}}


def plos_file(doi: str, kind: str) -> str:
    name = norm_doi(doi)
    match = re.fullmatch(r"10\.1371/journal\.([a-z]+)\.[0-9]+", name)
    if not match or match[1] not in _PLOS or kind not in {"printable", "manuscript"}:
        return ""
    return f"https://journals.plos.org/{_PLOS[match[1]]}/article/file?id={name}&type={kind}"


def publisher_name(doi: str) -> str:
    return "PLOS ONE" if norm_doi(doi).startswith("10.1371/journal.pone.") else "PLOS"


def oai_url(pmcid: str) -> str:
    if not valid_pmcid(pmcid):
        raise AccessIssue("invalid_metadata", "PMC 编号无效")
    return OAI + f"?verb=GetRecord&identifier=oai:pubmedcentral.nih.gov:{pmcid[3:]}&metadataPrefix=pmc"


def oai_article(raw: bytes, pub: Publication | str) -> ET.Element:
    """A response for an adjacent OAI record or a deleted item is not the requested article."""
    pmcid = pub.pmcid if isinstance(pub, Publication) else pub
    if not valid_pmcid(pmcid):
        raise AccessIssue("identifier_conflict", "缺少有效的 PMC 编号")
    expected = "oai:pubmedcentral.nih.gov:" + pmcid[3:]
    doc = parse_xml(raw)
    ns = _OAI_NS

    def single(node: ET.Element, tag: str) -> ET.Element:
        matches = node.findall(ns + tag)
        if len(matches) != 1:
            raise AccessIssue("invalid_xml", "OAI 记录缺失或不唯一")
        return matches[0]

    if doc.tag != ns + "OAI-PMH" or doc.find(ns + "error") is not None:
        raise AccessIssue("invalid_xml", "OAI 服务没有返回全文记录")
    request = single(doc, "request")
    if (request.text != OAI or request.get("verb") != "GetRecord" or request.get("identifier") != expected
            or request.get("metadataPrefix") != "pmc"):
        raise AccessIssue("identifier_conflict", "OAI 返回内容与请求不符")
    obj = single(single(doc, "GetRecord"), "record")
    header = single(obj, "header")
    if ("status" in header.attrib or single(header, "identifier").text != expected
            or "pmc-open" not in {e.text for e in header.findall(ns + "setSpec")}):
        raise AccessIssue("invalid_metadata", "OAI 记录已删除或未确认开放版本")
    meta = single(obj, "metadata")
    if len(meta) != 1 or meta[0].tag != _JATS_NS + "article":
        raise AccessIssue("invalid_xml", "OAI 未提供唯一的 JATS 文章")
    article = meta[0]
    for e in article.iter():
        if e.tag.startswith(_JATS_NS):
            e.tag = e.tag.removeprefix(_JATS_NS)
        elif not e.tag.startswith("{"):
            raise AccessIssue("invalid_xml", "OAI 的文章结构不一致")
    article.tail = None
    return article
