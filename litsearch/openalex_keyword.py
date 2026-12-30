"""Anonymous OpenAlex title/abstract search for articles indexed as open.

Each observation is a compact projection of a work in the original saved
response. No API links, file paths, approval flags or full text are imported.
"""
from __future__ import annotations

import re
from urllib.parse import urlencode

from .access_index import index_ids
from .article_ids import IdentifierIssue, valid_pmcid, valid_pmid
from .core import doi_url, norm_doi, norm_title
from .models import Record
from .net import registry_failed
from .sources import _openalex_batch, record_from_openalex

BASE = "https://api.openalex.org/works"
FILTER = "open_access.is_oa:true,has_doi:true,is_retracted:false,type:article|review"
FIELDS = ("id,doi,ids,title,type,publication_year,is_retracted,open_access,locations,primary_location,"
          "biblio,authorships,abstract_inverted_index")
MAX_PAGES = 3
_WORK = re.compile(r"https://openalex\.org/W[1-9][0-9]*")
_CITATION = ("doi", "title", "year", "authors", "journal", "volume", "issue", "pages", "abstract",
             "pmid", "pmcid", "standard_numbers")
_EXACT_FIELDS = frozenset((*_CITATION, "openalex_work", "is_retracted", "type", "is_oa"))


def url(term: str, size: int, page: int = 1) -> str:
    if (type(page) is not int or not 1 <= page <= MAX_PAGES or type(size) is not int or not 1 <= size <= 100):
        raise ValueError("OpenAlex keyword query outside page limits")
    return BASE + "?" + urlencode({
        "search.title_and_abstract": f'"{term}"', "filter": FILTER, "select": FIELDS,
        "per_page": size, "page": page,
    })


def _compact(item: dict) -> dict:
    ids, work, oa = item.get("ids"), item.get("id"), item.get("open_access")
    locations = item.get("locations")
    year = item.get("publication_year")
    if (not isinstance(work, str) or not _WORK.fullmatch(work) or not isinstance(ids, dict)
            or ids.get("openalex") != work or not norm_doi(item.get("doi"))
            or norm_doi(ids.get("doi")) != norm_doi(item["doi"])
            or not isinstance(oa, dict) or registry_failed(oa) or oa.get("is_oa") is not True
            or not isinstance(locations, list) or len(locations) > 100
            or type(item.get("is_retracted")) is not bool or item.get("type") not in ("article", "review")
            or not isinstance(item.get("title"), str) or not norm_title(item["title"])
            or ("display_name" in item and item["display_name"] != item["title"])
            or (year is not None and (type(year) is not int or not 1000 <= year <= 9999))):
        raise ValueError("OpenAlex work does not match the keyword query protocol")
    rec = record_from_openalex(item, "OpenAlex")
    # The name as printed on this paper can differ from a person's profile.
    # Keep the original order. Don't mix profile names and incomplete raw lists.
    names = [author.get("raw_author_name") for author in item.get("authorships") or []]
    if names and all(isinstance(name, str) and name.strip() for name in names):
        rec.authors = [name.strip() for name in names]
    rec.pmcid, rec.pmid = index_ids(ids, locations, rec)
    return {**{k: getattr(rec, k) for k in _CITATION}, "openalex_work": work, "is_oa": True,
            "type": item["type"], "is_retracted": item["is_retracted"]}


def parse_page(data: dict, page: int, size: int, total: int | None) -> tuple[list[dict], int]:
    meta = data.get("meta")
    if (not isinstance(meta, dict) or type(meta.get("page")) is not int or meta["page"] != page
            or type(meta.get("per_page")) is not int or meta["per_page"] != size
            or (total is not None and meta.get("count") != total)
            or data.get("group_by") not in (None, [])):
        raise ValueError("OpenAlex page metadata disagrees with the request")
    items, count = _openalex_batch(data, size, offset=(page - 1) * size)
    result = []
    expanded = 0
    for item in items:
        row = _compact(item)
        expanded += len(row["abstract"].encode("utf-8"))
        if expanded > 4 * 1024 * 1024:
            raise ValueError("OpenAlex page exceeds abstract limit")
        result.append(row)
    return result, count


def record(payload: dict) -> tuple[Record, list[str]]:
    """Only restore checked citation fields from a discovery observation."""
    work = payload.get("openalex_work")
    if (set(payload) != _EXACT_FIELDS or not isinstance(work, str) or not _WORK.fullmatch(work)
            or type(payload.get("is_retracted")) is not bool or payload.get("is_oa") is not True
            or payload.get("type") not in ("article", "review")):
        raise IdentifierIssue("Invalid OpenAlex keyword observation")
    try:
        rec = Record.from_dict({k: payload[k] for k in _CITATION})
    except ValueError as exc:
        raise IdentifierIssue("Invalid OpenAlex citation fields") from exc
    if (not rec.doi or norm_doi(rec.doi) != rec.doi
            or (rec.year and not re.fullmatch(r"[1-9][0-9]{3}", rec.year))
            or (rec.pmid and not valid_pmid(rec.pmid)) or (rec.pmcid and not valid_pmcid(rec.pmcid))):
        raise IdentifierIssue("Invalid OpenAlex publication identifiers")
    rec.url = doi_url(rec.doi)
    rec.source_ids = [work]
    rec.publication_types = [payload["type"]]
    if payload["is_retracted"]:
        rec.source_notices.append({"source": "openalex", "type": "retraction flag"})
    return rec, ["doi:" + rec.doi]
