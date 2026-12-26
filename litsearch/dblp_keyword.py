"""Optional computer science bibliographies. Search dblp metadata only, never returned links."""
from __future__ import annotations

import re
from urllib.parse import parse_qs, urlencode

from .article_ids import IdentifierIssue, valid_arxiv_id
from .core import doi_url, norm_doi, norm_title, registry_label, title_notice
from .models import Record
from .net import registry_failed
from .topics import validate_aliases

BASE = "https://api.dblp.org/v1/search/publ/api"
APP = "LiteratureSearch_3.0.0"
MAX_PAGES = 3
FIELDS = "dblp publication search (word prefixes); screen titles locally"
CREDIT = "dblp computer science bibliography (CC0) · https://dblp.org/db/about/copyright.html"
_KIND = {"Journal Articles": ("journals/", "journal-article"),
         "Conference and Workshop Papers": ("conf/", "proceedings-article")}
_KEY = re.compile(r"[a-z][a-z0-9]*(?:/[A-Za-z0-9_-][A-Za-z0-9._-]*)+")
_CITATION = ("doi", "title", "authors", "year", "journal", "volume", "issue", "pages")


def supported(term: str) -> bool:
    """Do not pass search operators, field selectors or ambiguous token breaks."""
    return (isinstance(term, str) and 0 < len(term) <= 120
            and bool(re.fullmatch(r"[^\W_]+(?: [^\W_]+)*", term)))


def url(term: str, size: int, page: int = 1) -> str:
    if (not supported(term) or validate_aliases([term]) != [term.casefold()]
            or type(page) is not int or not 1 <= page <= MAX_PAGES
            or type(size) is not int or not 1 <= size <= 100):
        raise ValueError("dblp requires words separated by spaces and a bounded page")
    return BASE + "?" + urlencode({"q": term, "format": "json", "h": size, "f": (page - 1) * size,
                                   "c": 0, "app": APP})


def valid_url(value: str) -> bool:
    if not isinstance(value, str) or not value.startswith(BASE + "?") or len(value) > 1800:
        return False
    try:
        args = parse_qs(value.partition("?")[2], strict_parsing=True, max_num_fields=6, errors="strict")
        size, offset = int(args["h"][0]), int(args["f"][0])
        return size > 0 and value == url(args["q"][0], size, offset // size + 1)
    except (ValueError, KeyError):
        return False


def _number(value: object) -> int:
    if not isinstance(value, str) or not re.fullmatch(r"0|[1-9][0-9]{0,9}", value):
        raise ValueError("invalid dblp count or offset")
    return int(value)


def _text(row: dict, field: str) -> str:
    text = row.get(field, "")
    if not isinstance(text, str):
        raise ValueError("unexpected dblp text field")
    return text.strip()


def _authors(info: dict) -> list[str]:
    group = info.get("authors")
    if not isinstance(group, dict) or registry_failed(group):
        return []
    names = group.get("author")
    if isinstance(names, dict):
        names = [names]
    if not isinstance(names, list) or len(names) > 1000:
        return []
    result = []
    for entry in names:
        if (not isinstance(entry, dict) or registry_failed(entry)
                or not (author := _text(entry, "text")) or not _text(entry, "@pid")):
            return []
        # The trailing four-digit suffix is an identifier for namesakes in dblp.
        name = re.sub(r" [0-9]{4}$", "", registry_label(author))
        if not name.strip():
            return []
        result.append(name)
    return result


def _notice(data: dict) -> bool:
    return (any(data.get(k, False) is not False for k in ("is_retracted", "retracted", "isRetracted"))
            or any(k in data for k in ("retraction", "correction", "update-to", "updated-by")))


def _arxiv_hint(info: dict) -> str:
    value = info.get("volume")
    if not isinstance(value, str) or not value.startswith("abs/"):
        return ""
    key = value[4:]
    if (not valid_arxiv_id(key) or info.get("year") != "20" + key[:2] or info.get("venue") != "CoRR"
            or info.get("type") != "Informal and Other Publications" or info.get("access") != "open"
            or info.get("key") != "journals/corr/abs-" + key.replace(".", "-")
            or not isinstance(info.get("doi"), str) or info["doi"].lower() != "10.48550/arxiv." + key
            or not isinstance(info.get("ee"), str) or info["ee"].lower() != "https://doi.org/10.48550/arxiv." + key):
        return ""
    return key


def _compact(hit: dict) -> dict:
    info = hit.get("info")
    if (registry_failed(hit) or not isinstance(info, dict) or registry_failed(info)
            or not _KEY.fullmatch(key := _text(info, "key")) or ".." in key
            or info.get("url") != "https://dblp.org/rec/" + key
            or not norm_title(title := _text(info, "title"))):
        raise ValueError("invalid dblp publication key or heading")
    base = {"dblp_key": key, "title": title}
    kind = _KIND.get(_text(info, "type"))
    if not kind or not key.startswith(kind[0]) or key.startswith("journals/corr/"):
        if not (title_notice(title) or _notice(hit) or _notice(info)) and (hint := _arxiv_hint(info)):
            base["arxiv_lead"] = hint
        return {**base, "dblp_hold": "other_publication"}
    supplied = _text(info, "doi")
    doi = norm_doi(supplied)
    if not doi or supplied.lower() != doi or not re.fullmatch(r"10\.[0-9]{4,9}/[a-z0-9._/-]{1,180}", doi):
        return {**base, "dblp_hold": "no_doi"}
    base["doi"] = doi
    if title_notice(norm_title(title)) or _notice(hit) or _notice(info):
        return {**base, "dblp_hold": "notice"}
    if doi.startswith("10.48550/arxiv."):
        return {**base, "dblp_hold": "version"}
    if _text(info, "ee").lower() != "https://doi.org/" + doi:
        return {**base, "dblp_hold": "identifier_conflict"}
    venue, year = _text(info, "venue"), _text(info, "year")
    names = _authors(info)
    if not venue or not names or not re.fullmatch(r"[12][0-9]{3}", year):
        return {**base, "dblp_hold": "invalid_metadata"}
    return dict(base, authors=names, journal=registry_label(venue), year=year,
                volume=_text(info, "volume"), issue=_text(info, "number"), pages=_text(info, "pages"),
                dblp_type=info["type"])


def _hits(data: dict) -> dict:
    result = data.get("result") if isinstance(data, dict) else None
    if (not isinstance(result, dict) or registry_failed(data) or "hits" in data
            or result.get("status") != {"@code": "200", "text": "OK"}
            or registry_failed({k: v for k, v in result.items() if k != "status"})
            or not isinstance(result.get("hits"), dict) or registry_failed(result["hits"])):
        raise ValueError("invalid dblp result envelope")
    return result["hits"]


def total_hits(data: dict) -> int:
    return _number(_hits(data).get("@total"))


def parse_page(data: dict, page: int, size: int, total: int | None, *, term: str) -> tuple[list[dict], int]:
    url(term, size, page)
    hits = _hits(data)
    count, computed = _number(hits.get("@total")), _number(hits.get("@computed"))
    first, sent = _number(hits.get("@first")), _number(hits.get("@sent"))
    query = " ".join(word + "*" for word in term.split())
    rows = hits.get("hit", [])
    if (data["result"].get("query") != query or total is not None and total != count
            or first != (page - 1) * size or not first + sent <= computed <= count
            or not isinstance(rows, list) or len(rows) != sent or sent != min(size, count - first)
            or not all(isinstance(r, dict) for r in rows)):
        raise ValueError("dblp response does not match the query, offset or hit count")
    return [_compact(row) for row in rows], count


def record(payload: dict) -> tuple[Record, list[str]]:
    key = payload.get("dblp_key")
    kind = payload.get("dblp_type")
    if (set(payload) != {*_CITATION, "dblp_key", "dblp_type"} or not isinstance(key, str)
            or not _KEY.fullmatch(key) or ".." in key or not isinstance(kind, str) or kind not in _KIND
            or not key.startswith(_KIND[kind][0]) or key.startswith("journals/corr/")):
        raise IdentifierIssue("unconfirmed dblp publication")
    try:
        rec = Record.from_dict({k: payload[k] for k in _CITATION})
    except ValueError as exc:
        raise IdentifierIssue("invalid dblp citation") from exc
    rec.title = norm_title(rec.title)
    if (not rec.doi or norm_doi(rec.doi) != rec.doi or not rec.title.strip() or title_notice(rec.title)
            or not re.fullmatch(r"10\.[0-9]{4,9}/[a-z0-9._/-]{1,180}", rec.doi)
            or rec.doi.startswith("10.48550/arxiv.")
            or not rec.authors or not all(a.strip() for a in rec.authors)
            or not rec.journal.strip() or not re.fullmatch(r"[12][0-9]{3}", rec.year)):
        raise IdentifierIssue("incomplete dblp identity")
    rec.url = doi_url(rec.doi)
    rec.source_ids = ["dblp:" + key]
    rec.publication_types = [_KIND[kind][1]]
    return rec, ["doi:" + rec.doi]
