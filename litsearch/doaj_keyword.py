"""DOAJ article metadata. Never follow returned links or infer permission to fetch a file."""
from __future__ import annotations

import re
from urllib.parse import quote, unquote, urlencode

from .article_ids import IdentifierIssue
from .core import doi_url, norm_doi, norm_title, registry_label, standard_numbers, title_notice
from .models import Record
from .net import registry_failed
from .topics import validate_aliases

BASE = "https://doaj.org/api/search/articles/"
MAX_PAGES = 3
FIELDS = "bibjson.title OR bibjson.abstract"
CREDIT = "DOAJ article metadata (CC0) · https://doaj.org/terms/"
_ARTICLE = re.compile(r"[0-9a-f]{32}")
_CITATION = ("doi", "title", "authors", "journal", "year", "volume", "issue", "pages", "abstract",
             "standard_numbers")


def expression(term: str) -> str:
    if (validate_aliases([term]) != [term] or ".." in term.split("/") or "." in term.split("/")):
        raise ValueError("DOAJ requires a normalized literal query")
    return f'bibjson.title:"{term}" OR bibjson.abstract:"{term}"'


def url(term: str, size: int, page: int = 1) -> str:
    if type(page) is not int or not 1 <= page <= MAX_PAGES or type(size) is not int or not 1 <= size <= 50:
        raise ValueError("DOAJ keyword query outside page limits")
    return BASE + quote(expression(term), safe="") + "?" + urlencode({"page": page, "pageSize": size})


def valid_url(value: str) -> bool:
    """The literal term lives in a path segment, so require canonical escaping."""
    if not value.startswith(BASE) or len(value) > 3200:
        return False
    try:
        path, params = value[len(BASE):].split("?")
        m = re.fullmatch(r"page=([1-3])&pageSize=(\d{1,2})", params)
        term = unquote(path, errors="strict").partition('"')[2].partition('"')[0]
        return bool(m and value == url(term, int(m[2]), int(m[1])))
    except ValueError:
        return False


def _text(data: dict, key: str) -> str:
    value = data.get(key, "")
    if not isinstance(value, str):
        raise ValueError("unexpected DOAJ field")
    return value.strip()


def _alert(row: dict) -> bool:
    return any(row.get(k, False) is not False for k in ("is_retracted", "retracted", "isRetracted")) or any(
        key in row for key in ("retraction", "correction", "update-to", "updated-by"))


def _compact(item: dict) -> dict:
    article = item.get("id")
    b = item.get("bibjson")
    if (not isinstance(article, str) or not _ARTICLE.fullmatch(article) or registry_failed(item)
            or not isinstance(b, dict) or registry_failed(b) or not (title := norm_title(_text(b, "title")))):
        raise ValueError("invalid DOAJ article")
    row = {"doaj_article": article, "title": title}
    ids = b.get("identifier")
    if not isinstance(ids, list):
        raise ValueError("invalid DOAJ identifiers")
    dois, serials = set(), []
    for ident in ids:
        if not isinstance(ident, dict) or registry_failed(ident) or not (name := _text(ident, "type")):
            raise ValueError("invalid DOAJ identifier")
        value = _text(ident, "id")
        if name.casefold() == "doi":
            doi = norm_doi(value)
            if not doi or '"' in doi or "\\" in doi or len(doi.partition("/")[2]) > 180:
                raise ValueError("invalid DOAJ DOI")
            dois.add(doi)
        elif name.casefold() in ("pissn", "eissn"):
            serials.append(value)
    if len(dois) == 1:
        row["doi"] = next(iter(dois))
    if title_notice(title) or _alert(item) or _alert(b):
        return {**row, "doaj_hold": "notice"}
    if len(dois) != 1:
        return {**row, "doaj_hold": "multiple_doi" if dois else "no_doi", "doaj_doi_hints": sorted(dois)}
    journal = b.get("journal")
    if not isinstance(journal, dict) or registry_failed(journal) or not (name := _text(journal, "title")):
        return {**row, "doaj_hold": "missing_container"}
    numbers = journal.get("issns")
    if (not isinstance(numbers, list) or not all(isinstance(t, str) for t in numbers)
            or not (issns := standard_numbers(serials)) or not set(issns) <= set(standard_numbers(numbers))):
        return {**row, "doaj_hold": "journal_conflict"}
    authors = b.get("author")
    if (not isinstance(authors, list) or not authors
            or not all(isinstance(a, dict) and _text(a, "name") and not registry_failed(a) for a in authors)):
        return {**row, "doaj_hold": "missing_authors"}
    year = _text(b, "year")
    if year and not re.fullmatch(r"[12][0-9]{3}", year):
        return {**row, "doaj_hold": "invalid_metadata"}
    first, last = _text(b, "start_page"), _text(b, "end_page")
    return dict(row, year=year, journal=registry_label(name), authors=[_text(a, "name") for a in authors],
                volume=_text(journal, "volume"), issue=_text(journal, "number"), standard_numbers=issns,
                pages=first + "-" + last if first and last and first != last else first,
                abstract=norm_title(_text(b, "abstract")))


def parse_page(data: dict, page: int, size: int, total: int | None, *, term: str) -> tuple[list[dict], int]:
    count, items = data.get("total"), data.get("results")
    if (registry_failed(data) or data.get("query") != expression(term) or type(count) is not int
            or count < 0 or (total is not None and total != count) or not isinstance(items, list)
            or type(data.get("page")) is not int or data["page"] != page
            or type(data.get("pageSize")) is not int or data["pageSize"] != size
            or len(items) != min(size, count - (page - 1) * size) or not all(isinstance(r, dict) for r in items)):
        raise ValueError("DOAJ page does not match request or reported count")
    return [_compact(r) for r in items], count


def record(payload: dict) -> tuple[Record, list[str]]:
    code = payload.get("doaj_article")
    if (set(payload) != {*_CITATION, "doaj_article"} or not isinstance(code, str) or not _ARTICLE.fullmatch(code)):
        raise IdentifierIssue("invalid DOAJ observation")
    try:
        rec = Record.from_dict({k: payload[k] for k in _CITATION})
    except ValueError as exc:
        raise IdentifierIssue("invalid DOAJ citation") from exc
    if (not rec.doi or norm_doi(rec.doi) != rec.doi or not rec.authors or not rec.title.strip()
            or title_notice(rec.title) or not rec.journal.strip() or not rec.standard_numbers
            or (rec.year and not re.fullmatch(r"[12][0-9]{3}", rec.year))):
        raise IdentifierIssue("incomplete DOAJ identity")
    rec.url = doi_url(rec.doi)
    rec.source_ids = ["DOAJ:" + code]
    rec.publication_types = ["Article"]
    return rec, ["doi:" + rec.doi]
