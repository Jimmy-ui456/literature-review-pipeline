"""Literal public queries against OpenAIRE Graph v4 (metadata, CC BY).

A graph product can aggregate a journal article, a different work and multiple
preprints. Never select one DOI out of a set, follow instance URLs, or infer
permission to download from the aggregate's open-access label.
"""
from __future__ import annotations

from datetime import date
import re
from urllib.parse import urlencode

from .article_ids import IdentifierIssue, valid_arxiv_id, valid_pmcid, valid_pmid
from .core import doi_url, norm_doi, norm_title, registry_label, standard_numbers, title_notice
from .models import Record
from .net import registry_failed

BASE = "https://api.openaire.eu/graph/v4/research-products"
FILTER = "type:publication,accessRight:Open Access,isPeerReviewed:true"
FIELDS = "id,mainTitle,type,pids,publicationDate,authors,descriptions,container,bestAccessRight,instances"
MAX_PAGES = 3
CREDIT = "OpenAIRE Graph (CC BY) · https://graph.openaire.eu/docs/license"
_PRODUCT = re.compile(r"[a-z0-9_]{12}::[a-f0-9]{32}")
_CITATION = ("doi", "title", "year", "authors", "journal", "volume", "issue", "pages", "abstract",
             "pmid", "pmcid", "standard_numbers")
_VERSION = ("10.48550/arxiv.", "10.2139/ssrn.", "10.1101/", "10.21203/", "10.20944/preprints.")


def url(term: str, size: int, page: int = 1) -> str:
    if type(page) is not int or not 1 <= page <= MAX_PAGES or type(size) is not int or not 1 <= size <= 100:
        raise ValueError("OpenAIRE keyword query outside page limits")
    return BASE + "?" + urlencode({"search": f'"{term}"', "filter": FILTER, "select": FIELDS,
                                   "page": page, "page_size": size})


def _open(right) -> bool:
    return (isinstance(right, dict) and right.get("label") == "OPEN" and right.get("code") == "c_abf2"
            and not registry_failed(right))


def _optional(item: dict, key: str) -> str:
    value = item.get(key)
    if value is not None and not isinstance(value, str):
        raise ValueError("invalid OpenAIRE text field")
    return (value or "").strip()


def _ids(item: dict) -> dict[str, set[str]]:
    values = item.get("pids")
    found = {"doi": set(), "pmid": set(), "pmc": set()}
    if values is None:
        return found
    if not isinstance(values, list):
        raise ValueError("invalid PID array")
    for pid in values:
        if (not isinstance(pid, dict) or registry_failed(pid)
                or not (scheme := _optional(pid, "scheme").casefold()) or not (value := _optional(pid, "value"))):
            raise ValueError("invalid OpenAIRE PID")
        if scheme == "doi":
            if not norm_doi(value) or norm_doi(value) != value.casefold():
                raise ValueError("invalid OpenAIRE DOI")
            value = norm_doi(value)
        elif (scheme == "pmid" and not valid_pmid(value)) or (scheme == "pmc" and not valid_pmcid(value)):
            raise ValueError("invalid OpenAIRE medical identifier")
        if scheme in found:
            found[scheme].add(value)
    return found


def _year(value: str) -> str:
    if not value:
        return ""
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
        raise ValueError("invalid OpenAIRE date")
    parsed = date.fromisoformat(value)
    return value[:4] if 1000 <= parsed.year < 9999 else ""


def _alert(item: dict) -> bool:
    kind = item.get("type")
    if isinstance(kind, str) and kind.strip().casefold() in {
            "retracted article", "retraction", "correction", "erratum", "corrigendum"}:
        return True
    return (any(item.get(k, False) is not False for k in ("isRetracted", "is_retracted", "retracted"))
            or any(key in item for key in ("update-to", "updated-by", "retraction", "correction")))


_ZENODO = {"key": "opendoar____::358aee4cc897452c00244351e4d91f69", "value": "ZENODO"}
_ZENODO_ID = re.compile(r"[1-9][0-9]{0,11}")


def _zenodo_hint(instances: list[dict], doi: str, year: str) -> str:
    """Keep only an OAI record number, never a supplied link or a publication decision."""
    if (not year or doi.startswith("10.5281/zenodo.")
            or any(i.get("license") not in (None, "CC BY") for i in instances)):
        return ""
    candidates = [i for i in instances if _ZENODO in (i.get("hostedBy"), i.get("collectedFrom"))]
    if len(candidates) != 1:
        return ""
    item, = candidates
    ids, urls = item.get("alternateIdentifiers"), item.get("urls")
    if (item.get("hostedBy") != _ZENODO or item.get("collectedFrom") != _ZENODO
            or item.get("type") != "Article" or item.get("refereed") != "nonPeerReviewed"
            or item.get("license") != "CC BY" or not _open(item.get("accessRight"))
            or not isinstance(ids, list) or len(ids) != 2 or not all(isinstance(a, dict) for a in ids)
            or {"scheme": "doi", "value": doi} not in ids or not isinstance(urls, list)):
        return ""
    try:
        if _year(_optional(item, "publicationDate")) != year:
            return ""
    except ValueError:
        return ""
    oai = next((a.get("value") for a in ids if a.get("scheme") == "oai" and len(a) == 2), None)
    if not isinstance(oai, str) or not oai.startswith("oai:zenodo.org:"):
        return ""
    key = oai.removeprefix("oai:zenodo.org:")
    landing = "https://zenodo.org/records/" + key
    if (not _ZENODO_ID.fullmatch(key) or urls.count(landing) != 1
            or any(u not in (landing, doi_url(doi), "http://dx.doi.org/" + doi) for u in urls)):
        return ""
    return key


_ARXIV = {"key": "opendoar____::6f4922f45568161a8cdf4ad2299f6d23", "value": "arXiv.org e-Print Archive"}
_DBLP = {"key": "openaire____::d8b68cc0a53121f6f896883a7d60c1db", "value": "DBLP"}


def _same_preprint(entry: dict, key: str) -> bool:
    """A DBLP mirror counts as corroboration only, never as the open copy."""
    urls = entry.get("urls")
    return (entry.get("type") == "Preprint" and entry.get("refereed") == "nonPeerReviewed"
            and entry.get("hostedBy") == _DBLP and entry.get("collectedFrom") == _DBLP
            and entry.get("pids") is None and entry.get("alternateIdentifiers") == [
                {"scheme": "doi", "value": "10.48550/arxiv." + key}]
            and isinstance(urls, list) and len(urls) == 2 and all(isinstance(u, str) for u in urls)
            and set(urls) == {"https://dblp.org/rec/journals/corr/abs-" + key.replace(".", "-") + ".html",
                              "https://doi.org/10.48550/arXiv." + key})


def _conflicting_version(entry: dict, key: str) -> bool:
    for field in ("pids", "alternateIdentifiers"):
        values = entry.get(field)
        if values is None:
            continue
        if not isinstance(values, list):
            return True
        for value in values:
            if not isinstance(value, dict) or registry_failed(value):
                return True
            kind, number = value.get("scheme"), value.get("value")
            if not isinstance(kind, str) or not isinstance(number, str):
                return True
            if kind.strip().casefold() == "arxiv" and number != key:
                return True
            if (kind.strip().casefold() == "doi" and number.strip().casefold().startswith(_VERSION)
                    and number.casefold() != "10.48550/arxiv." + key):
                return True
    return False


def _arxiv_hint(item: dict, dois: set[str]) -> str:
    """Only a separately identified preprint can appear on the offline reading list."""
    keys = [p["value"] for p in item["pids"] if p.get("scheme") == "arXiv"]
    if len(keys) != 1 or not valid_arxiv_id(keys[0]) or len(dois) < 2:
        return ""
    key, = keys
    if {d for d in dois if d.startswith(_VERSION)} != {"10.48550/arxiv." + key}:
        return ""
    if _conflicting_version(item, key):
        return ""
    candidates = []
    mirror = False
    for entry in item["instances"]:
        if registry_failed(entry) or _conflicting_version(entry, key):
            return ""
        if _same_preprint(entry, key):
            if mirror:
                return ""
            mirror = True
        elif (entry.get("type") == "Preprint" or _ARXIV in (entry.get("hostedBy"), entry.get("collectedFrom"))):
            candidates.append(entry)
    if len(candidates) != 1 or len(dois) > 2 and not mirror:
        return ""
    entry, = candidates
    urls = entry.get("urls")
    url = "https://arxiv.org/abs/" + key
    if (entry.get("type") != "Preprint" or entry.get("refereed") != "nonPeerReviewed"
            or entry.get("hostedBy") != _ARXIV or entry.get("collectedFrom") != _ARXIV
            or not _open(entry.get("accessRight")) or entry.get("pids") != [{"scheme": "arXiv", "value": key}]
            or not isinstance(urls, list) or url not in urls
            or any(u not in (url, "http://arxiv.org/abs/" + key) for u in urls)):
        return ""
    return key


def _publication(item: dict) -> tuple[str, str, list[dict]]:
    product = item.get("id")
    title = norm_title(_optional(item, "mainTitle"))
    instances = item.get("instances")
    if (not isinstance(product, str) or not _PRODUCT.fullmatch(product) or item.get("type") != "publication"
            or registry_failed(item) or not title
            or not isinstance(instances, list) or not instances or not all(isinstance(t, dict) for t in instances)):
        raise ValueError("invalid OpenAIRE publication")

    return product, title, instances


def _compact(item: dict) -> dict:
    product, title, instances = _publication(item)
    if not _open(item.get("bestAccessRight")):
        raise ValueError("invalid OpenAIRE publication")
    pids = {}

    def hold(reason, doi=""):
        row = {"openaire_product": product, "title": title, "openaire_hold": reason}
        if doi:
            # A known publication alert must also hold a matching DOI from another provider.
            row["doi"] = doi
        elif pids.get("doi"):
            # Reading hints only. They must never become candidate identifiers or outgoing queries.
            row["openaire_doi_hints"] = sorted(pids["doi"])
        return row

    try:
        pids = _ids(item)
        if _alert(item) or title_notice(title) or any(_alert(t) for t in instances):
            return hold("notice", next(iter(pids["doi"])) if len(pids["doi"]) == 1 else "")
        if len(pids["doi"]) != 1:
            row = hold("multiple_doi" if pids["doi"] else "no_doi")
            if pids["doi"] and (hint := _arxiv_hint(item, pids["doi"])):
                row["arxiv_lead"] = hint
            return row
        if any(len(ids) > 1 for ids in pids.values()):
            return hold("multiple_ids")
        doi, = pids["doi"]
        if doi.startswith(_VERSION):
            return hold("version")
        year = _year(_optional(item, "publicationDate"))
        supported = False
        for instance in instances:
            ids = _ids(instance)
            if any(vals - pids[key] for key, vals in ids.items()):
                return hold("conflicting_instance")
            if registry_failed(instance):
                return hold("invalid_metadata")
            kind = _optional(instance, "type")
            if kind.casefold() == "preprint":
                return hold("version")
            if (kind == "Article" and instance.get("refereed") == "peerReviewed"
                    and _open(instance.get("accessRight")) and ids["doi"] == {doi}):
                version_year = _year(_optional(instance, "publicationDate"))
                if year and version_year and year != version_year:
                    return hold("year_conflict")
                supported = True
        if not supported:
            return hold("no_matching_open_article")
        authors = item.get("authors")
        if not isinstance(authors, list) or not authors:
            return hold("missing_authors")
        names = []
        for rank, a in enumerate(authors, 1):
            if (not isinstance(a, dict) or type(a.get("rank")) is not int or a["rank"] != rank
                    or not (name := _optional(a, "fullName"))):
                return hold("missing_authors")
            names.append(name)
        journal = item.get("container")
        if not isinstance(journal, dict) or not _optional(journal, "name"):
            return hold("missing_container")
        texts = item.get("descriptions")
        if texts is not None and (not isinstance(texts, list) or not all(isinstance(v, str) for v in texts)):
            return hold("invalid_description")
        # A single product can carry competing descriptions. Do not concatenate versions.
        abstract = norm_title(texts[0]) if texts and len(texts) == 1 else ""
        first, last = _optional(journal, "sp"), _optional(journal, "ep")
        pages = first + "-" + last if first and last and first != last else first
        numbers = standard_numbers([_optional(journal, k) for k in ("issnPrinted", "issnOnline", "issnLinking")])
        hint = _zenodo_hint(instances, doi, year)
        return dict(openaire_product=product, title=title, doi=doi, year=year, authors=names,
                    pmid=next(iter(pids["pmid"]), ""), pmcid=next(iter(pids["pmc"]), ""),
                    journal=registry_label(journal["name"]), volume=_optional(journal, "vol"),
                    issue=_optional(journal, "iss"), pages=pages, standard_numbers=numbers, abstract=abstract,
                    **({"openaire_zenodo": hint} if hint else {}))
    except ValueError:
        return hold("invalid_metadata")


def _page_items(data: dict, page: int, size: int, total: int | None) -> tuple[list[dict], int]:
    header, items = data.get("header"), data.get("results")
    if (registry_failed(data) or any(k in data for k in ("message", "code", "help", "errors"))
            or not isinstance(header, dict) or registry_failed(header) or header.get("nextCursor")
            or type(header.get("page")) is not int or header["page"] != page
            or type(header.get("pageSize")) is not int or header["pageSize"] != size
            or type(header.get("numFound")) is not int or header["numFound"] < 0):
        raise ValueError("invalid OpenAIRE page header")
    count = header["numFound"]
    offset = (page - 1) * size
    if ((total is not None and total != count) or not isinstance(items, list)
            or (page > 1 and count <= offset) or len(items) != min(size, count - offset)
            or not all(isinstance(t, dict) for t in items)):
        raise ValueError("OpenAIRE page length or total failed validation")
    return items, count


def parse_page(data: dict, page: int, size: int, total: int | None) -> tuple[list[dict], int]:
    items, count = _page_items(data, page, size, total)
    return [_compact(item) for item in items], count


def record(payload: dict) -> tuple[Record, list[str]]:
    product = payload.get("openaire_product")
    hint = payload.get("openaire_zenodo")
    if (set(payload) - {"openaire_zenodo"} != {*_CITATION, "openaire_product"}
            or not isinstance(product, str) or not _PRODUCT.fullmatch(product)
            or ("openaire_zenodo" in payload and (not isinstance(hint, str) or not _ZENODO_ID.fullmatch(hint)))):
        raise IdentifierIssue("invalid OpenAIRE observation")
    try:
        rec = Record.from_dict({k: payload[k] for k in _CITATION})
    except ValueError as exc:
        raise IdentifierIssue("invalid OpenAIRE record") from exc
    if (not rec.doi or norm_doi(rec.doi) != rec.doi or rec.doi.startswith(_VERSION)
            or not rec.title.strip() or title_notice(rec.title) or not rec.authors or not rec.journal.strip()
            or (rec.year and (not re.fullmatch(r"[1-9]\d{3}", rec.year) or rec.year == "9999"))
            or (rec.pmid and not valid_pmid(rec.pmid)) or (rec.pmcid and not valid_pmcid(rec.pmcid))):
        raise IdentifierIssue("invalid OpenAIRE publication identifiers")
    rec.url = doi_url(rec.doi)
    rec.source_ids = ["OpenAIRE:" + product]
    if hint:
        rec.source_ids.append("OpenAIRE-Zenodo:" + hint)
    rec.publication_types = ["Article"]
    return rec, ["doi:" + rec.doi]
