"""Resolve a single public DOI via the OpenAIRE Graph. Never follow URLs in graph metadata."""
from __future__ import annotations

from dataclasses import dataclass, replace
import re
from urllib.parse import parse_qs, urlencode, urlsplit

from . import access_byline, access_registry, openaire_keyword as graph
from .access_checks import AccessIssue, author_key, eligible
from .article_ids import valid_pmcid
from .core import norm_doi, title_key, title_notice
from .models import Record
from .net import registry_failed

_MED = {"key": "opendoar____::8b6dd7db9af49e67306feb59a8bdc52c", "value": "Europe PubMed Central"}
_REGISTRY = {"key": "openaire____::081b82f96300b6a6e3d282bad31cb6e2", "value": "Crossref"}
_PMC = {"key": "opendoar____::eda80a3d5b344bc40f3bc04f65b7a357", "value": "PubMed Central"}
_SELECT = graph.FIELDS.replace(",descriptions", "")


@dataclass(frozen=True)
class Link:
    product: str
    pmid: str
    pmcid: str
    license_code: str
    registry: str = ""
    registered_at: str = ""
    byline: access_byline.Evidence | None = None
    from_deposit: bool = False


@dataclass(frozen=True)
class Proposal:
    link: Link
    indexed: Record
    byline: access_byline.Evidence | None = None
    deposit_day: str = ""


def url(doi: str) -> str:
    """The filter accepts operators. Exclude delimiters even when percent-encoded."""
    if (not isinstance(doi, str) or not re.fullmatch(r"10\.[0-9]{4,6}/[a-z0-9][a-z0-9./-]{1,132}[a-z0-9]", doi)
            or ".." in doi or "//" in doi or "/." in doi or norm_doi(doi) != doi):
        return ""
    return graph.BASE + "?" + urlencode({"filter": "pid:" + doi, "select": _SELECT, "page": 1, "page_size": 2})


def endpoint(target: str) -> bool:
    if target.startswith(access_registry.WORKS):
        return target == registry_url(target[len(access_registry.WORKS):])
    if not target.startswith(graph.BASE + "?"):
        return False
    try:
        args = parse_qs(urlsplit(target).query, strict_parsing=True, max_num_fields=4, errors="strict")
        return target == url(args.get("filter", [""])[0].removeprefix("pid:"))
    except ValueError:
        return False


def registry_url(doi: str) -> str:
    if not url(doi) or not re.fullmatch(r"10\.[0-9]{4,6}/[a-z0-9][a-z0-9._-]{1,132}[a-z0-9]", doi):
        return ""
    return access_registry.WORKS + doi


def supplementary_registry(record: Record) -> str:
    """Only a fully localized journal citation from dblp can lack its serial number."""
    if (record.standard_numbers or record.publication_types != ["journal-article"]
            or not any(re.fullmatch(r"dblp:journals/[\w.-]+/[\w.-]+", name)
                       and not name.startswith("dblp:journals/corr/") for name in record.source_ids)
            or not re.fullmatch(r"[0-9]+", record.volume) or not re.fullmatch(r"[0-9]+", record.issue)
            or not re.fullmatch(r"[0-9]+(?:-[0-9]+)?", record.pages)):
        return ""
    return registry_url(norm_doi(record.doi))


def byline_registry(record: Record) -> str:
    """Only send a public DOI if a complete journal citation can be checked independently."""
    if (not record.standard_numbers or not all(re.fullmatch(r"[1-9][0-9]{0,10}", x)
            for x in (record.volume, record.issue))
            or (record.pages and not re.fullmatch(r"[1-9][0-9]{0,10}", record.pages))
            or not any(re.fullmatch(r"DOAJ:[0-9a-f]{32}", key) for key in record.source_ids)):
        return ""
    return registry_url(norm_doi(record.doi))


def supported(record: Record) -> bool:
    return bool(eligible(record) and url(norm_doi(record.doi)) and record.authors and all(
        author_key(name) for name in record.authors) and record.year and title_key(record.journal)
        and (record.standard_numbers or supplementary_registry(record)))


def _ids(values) -> dict[str, set[str]]:
    # Do not ignore a populated PMCID spelled differently from the graph's normal "pmc" key.
    if isinstance(values, list):
        values = [dict(value, scheme="pmc") if isinstance(value, dict)
                  and str(value.get("scheme")).strip().casefold() == "pmcid" else value for value in values]
    return graph._ids({"pids": values})


def _deposit(product: dict, linked: Record) -> str:
    """A canonical PMC triplet can suggest a number, never a URL to fetch."""
    instances = product["instances"]
    if len(instances) != 3 or "alternateIdentifiers" in product or "urls" in product:
        return ""
    journal, med, pmc = ([r for r in instances if r.get("collectedFrom") == origin]
                         for origin in (_REGISTRY, _MED, _PMC))
    if not len(journal) == len(med) == len(pmc) == 1 or any(r.get("type") != "Article" for r in instances):
        return ""
    journal, med, pmc = journal[0], med[0], pmc[0]
    doi = [{"scheme": "doi", "value": linked.doi}]
    pmid = [{"scheme": "pmid", "value": linked.pmid}]
    pubmed = "https://pubmed.ncbi.nlm.nih.gov/" + linked.pmid
    resolver = "https://doi.org/" + linked.doi
    day = product.get("publicationDate")
    if (not day or journal.get("publicationDate") != day or pmc.get("publicationDate") != day
            or med.get("publicationDate", day) != day or product.get("pids") not in (doi + pmid, pmid + doi)
            or journal.get("pids") != doi or "alternateIdentifiers" in journal
            or journal.get("urls") != [resolver] or journal.get("refereed") != "peerReviewed"
            or med.get("pids") != pmid or med.get("alternateIdentifiers") != doi or med.get("urls") != [pubmed]
            or ("accessRight" in med and not graph._open(med["accessRight"]))
            or med.get("license", "CC BY") != "CC BY"
            or pmc.get("hostedBy") != _PMC or pmc.get("alternateIdentifiers") != doi or "pids" in pmc
            or any(r.get("license") != "CC BY" or not graph._open(r.get("accessRight")) for r in (journal, pmc))):
        return ""
    urls = pmc.get("urls")
    if (not isinstance(urls, list) or len(urls) != 3 or not all(isinstance(u, str) for u in urls)
            or pubmed + "/" not in urls or resolver not in urls):
        return ""
    for url in urls:
        match = re.fullmatch(r"https://pmc\.ncbi\.nlm\.nih\.gov/articles/(PMC[1-9][0-9]*)/", url)
        if match and valid_pmcid(match[1]):
            return match[1]
    return ""


def _instances(product: dict, linked: Record) -> str:
    """The DOI-linked journal and the indexed PubMed entry must point to the same work."""
    expected = {"doi": {linked.doi}, "pmc": {linked.pmcid}, "pmid": {linked.pmid}}
    med = 0
    licenses = set()
    for row in [product, *product["instances"]]:
        try:
            ids = _ids(row.get("pids"))
            alternate = _ids(row.get("alternateIdentifiers"))
        except ValueError as exc:
            raise AccessIssue("identifier_conflict", "OpenAIRE 版本编号格式异常") from exc
        if any((ids[k] | alternate[k]) - values for k, values in expected.items()):
            raise AccessIssue("identifier_conflict", "OpenAIRE 各版本编号相互矛盾")
        if row.get("type") != "Article" or not graph._open(row.get("accessRight")):
            continue
        if row.get("collectedFrom") == _MED:
            if (ids["pmid"] != expected["pmid"] or ids["pmc"] != expected["pmc"]
                    or alternate["doi"] != expected["doi"]
                    or row.get("urls") != ["https://pubmed.ncbi.nlm.nih.gov/" + linked.pmid]):
                raise AccessIssue("identifier_conflict", "书目编号未能对应同一条医学索引记录")
            med += 1
        if row.get("refereed") == "peerReviewed" and ids["doi"] == expected["doi"]:
            grant = row.get("license")
            if not isinstance(grant, str):
                raise AccessIssue("license_unconfirmed", "OpenAIRE 期刊记录未标明许可")
            licenses.add(grant)
    if med != 1:
        raise AccessIssue("identifier_conflict", "未找到唯一的关联 PMID 和 PMC 编号")
    if licenses != {"CC BY"}:
        raise AccessIssue("license_unconfirmed", "未从期刊记录确认一致的 CC BY 许可")
    return "CC BY"


def _non_open(product: dict, record: Record) -> AccessIssue:
    """Diagnose a PID lookup without treating a closed record as an open search hit."""
    key, title, instances = graph._publication(product)
    if title_notice(title) or any(graph._alert(item) for item in [product, *instances]):
        return AccessIssue("notice", "OpenAIRE 标有出版变动")
    if title_key(title) != title_key(record.title):
        return AccessIssue("title_conflict", "OpenAIRE 题名与所选书目不符")
    ids = _ids(product.get("pids"))
    products = {s for s in record.source_ids if s.startswith("OpenAIRE:")}
    expected = {"doi": norm_doi(record.doi), "pmid": record.pmid, "pmc": record.pmcid.upper()}
    if (any(len(v) > 1 for v in ids.values())
            or any(value and ids[k] - {value} for k, value in expected.items())
            or (products and products != {"OpenAIRE:" + key})):
        return AccessIssue("identifier_conflict", "OpenAIRE 编号与所选书目不符")

    def closed(value) -> bool:
        return (isinstance(value, dict) and value.get("label") == "CLOSED"
                and value.get("code") == "c_14cb" and not registry_failed(value))

    right = product.get("bestAccessRight")
    if "bestAccessRight" not in product or (right is not None and not closed(right)):
        raise ValueError("unknown access label")
    has_article = False
    for item in [product, *instances]:
        primary, alternate = _ids(item.get("pids")), _ids(item.get("alternateIdentifiers"))
        if any((primary[k] | alternate[k]) - ids[k] for k in ids):
            return AccessIssue("identifier_conflict", "OpenAIRE 各版本编号相互矛盾")
        access = item.get("accessRight")
        if registry_failed(item) or (access is not None and (right is None or not closed(access))):
            raise ValueError("inconsistent instance access")
        if item.get("type") == "Article" and primary["doi"] == ids["doi"] and (right is None or closed(access)):
            has_article = True
    if any(value and not ids[k] for k, value in expected.items()):
        return AccessIssue("identifier_incomplete", "OpenAIRE 缺少核对所需的编号")
    if not has_article:
        raise ValueError("no matching article access information")
    if right is None:
        return AccessIssue("access_unknown", "OpenAIRE 未提供开放状态")
    return AccessIssue("not_open", "OpenAIRE 未标为开放获取")


def propose(data: dict, record: Record, *, check_byline: bool = False) -> Proposal:
    """Do not turn a bibliographic match into a publication without a verified inventory and XML."""
    if not supported(record):
        raise AccessIssue("not_applicable", "OpenAIRE 需要可核对的 DOI、署名、年份和期刊资料")
    try:
        if not isinstance(data, dict):
            raise ValueError
        items, count = graph._page_items(data, 1, 2, None)
        if count == 0:
            raise AccessIssue("not_found", "OpenAIRE 没有该 DOI 的记录")
        if count != 1:
            raise AccessIssue("identifier_conflict", "OpenAIRE 返回了多个版本")
        product, = items
        if not graph._open(product.get("bestAccessRight")):
            raise _non_open(product, record)
        row = graph._compact(product)
    except AccessIssue:
        raise
    except ValueError as exc:
        raise AccessIssue("invalid_metadata", "OpenAIRE 未返回完整、可核对的文章记录") from exc
    if row.get("openaire_hold") == "notice":
        raise AccessIssue("notice", "OpenAIRE 标有出版变动")
    if "openaire_hold" in row:
        raise AccessIssue("version_conflict", "OpenAIRE 无法唯一确认开放期刊版本")
    try:
        linked, _ = graph.record(row)
    except ValueError as exc:
        raise AccessIssue("invalid_metadata", "OpenAIRE 书目格式异常") from exc
    products = {s for s in record.source_ids if s.startswith("OpenAIRE:")}
    if (linked.doi != norm_doi(record.doi) or (record.pmid and linked.pmid != record.pmid)
            or (record.pmcid and linked.pmcid != record.pmcid.upper())
            or (products and products != {"OpenAIRE:" + row["openaire_product"]})):
        raise AccessIssue("identifier_conflict", "OpenAIRE 编号与所选书目不符")
    hint = ""
    if not linked.pmcid and linked.pmid and check_byline and byline_registry(record):
        hint = _deposit(product, linked)
    if not linked.pmid or not (linked.pmcid or hint):
        raise AccessIssue("no_pmcid", "OpenAIRE 缺少可一并核对的 PMID 和 PMC 编号")
    if title_key(record.title) != title_key(linked.title):
        raise AccessIssue("title_conflict", "OpenAIRE 题名与所选书目不符")
    byline = None
    if [author_key(a) for a in linked.authors] != [author_key(a) for a in record.authors]:
        if check_byline and byline_registry(record):
            byline = access_byline.proposal(data["results"][0]["authors"], record, linked)
        if not byline:
            raise AccessIssue("author_conflict", "OpenAIRE 作者或顺序不符")
    if (record.year != linked.year or title_key(record.journal) != title_key(linked.journal)
            or not linked.standard_numbers
            or (record.standard_numbers and not set(record.standard_numbers).intersection(linked.standard_numbers))
            or any(a and b and a != b for a, b in ((record.volume, linked.volume), (record.issue, linked.issue),
                                                   (record.pages, linked.pages)))):
        raise AccessIssue("version_conflict", "OpenAIRE 出版信息与所选期刊、年份或页码不符")
    if hint:
        # This path needs a complete, separately registered byline, article number and publication date.
        if not byline or not byline.names:
            raise AccessIssue("no_pmcid", "PMC 链接缺少可由独立登记确认的完整署名")
        return Proposal(Link(row["openaire_product"], linked.pmid, hint, "CC BY"), linked, byline,
                        product["publicationDate"])
    license_code = _instances(product, linked)
    return Proposal(Link(row["openaire_product"], linked.pmid, linked.pmcid, license_code), linked, byline)


def match(data: dict, record: Record) -> Link:
    if not record.standard_numbers:
        raise AccessIssue("not_applicable", "缺少刊号时须另核对出版登记")
    return propose(data, record).link


def corroborate(proposal: Proposal, record: Record, registration: dict) -> Link:
    """Never copy an ISSN out of the graph and then use it to confirm the same graph."""
    from .discovery_bridge import _record

    registry = byline_registry(record) if proposal.byline else supplementary_registry(record)
    if not registry or not supported(record):
        raise AccessIssue("not_applicable", "无法用此题录补核期刊号")
    doi = norm_doi(record.doi)
    work, start = access_registry.registered_version(registration, record, platform="Crossref",
                                                     prefix=doi.split("/")[0], member=None,
                                                     publication_day=proposal.deposit_day)
    try:
        deposited, _ = _record(work)
    except ValueError as exc:
        raise AccessIssue("invalid_metadata", "出版登记书目不完整") from exc
    indexed = proposal.indexed
    if (not eligible(deposited) or not deposited.standard_numbers
            or set(deposited.standard_numbers) != set(indexed.standard_numbers)
            or not isinstance(work.get("publisher"), str) or not work["publisher"].strip()
            or deposited.issue != record.issue or (record.pages and deposited.article_number not in ("", record.pages))):
        raise AccessIssue("version_conflict", "出版登记与开放版本的刊号或期次不符")
    if proposal.byline:
        confirmed = access_byline.confirm_registration(proposal.byline, work, deposited, record, indexed)
        return replace(proposal.link, registry=registry, registered_at=start, byline=confirmed,
                       from_deposit=bool(proposal.deposit_day))
    # Do not expand abbreviations, join names or change symbols in scientific titles.
    heading = record.title.removesuffix(".")
    for peer in (indexed, deposited):
        if (peer.title.removesuffix(".") != heading or heading.endswith(".")
                or peer.authors != record.authors or peer.journal != record.journal
                or (peer.doi, peer.year, peer.volume, peer.pages) != (doi, record.year, record.volume, record.pages)):
            raise AccessIssue("version_conflict", "题名、署名或出版信息未获三个来源一致确认")
    return replace(proposal.link, registry=registry, registered_at=start)
