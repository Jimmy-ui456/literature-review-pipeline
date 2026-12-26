from __future__ import annotations

import html
import json
import re
import time
import urllib.parse
import xml.etree.ElementTree as ET
from collections import Counter
from typing import Any, Callable

from .article_ids import IdentifierIssue, openalex_doi, pubmed_ids, valid_pmid
from .core import doi_url, norm_title, standard_numbers
from .models import SOURCE_QUARANTINE, AuditEvent, Record
from .net import HttpClient, registry_failed, registry_page_failed
from .quantities import normalize_scientific_text, superscript_digits
from .source_notices import INCOMPLETE, NON_NOTICE_LINKS, article_link, distinct_links, notice_kind
from .topics import Topic, load_topic
from .verification import EPMC_SEARCH, MetadataStore, epmc_record


# Legacy exports are derived from the default profile; the CLI always passes a
# Topic explicitly, so another study never inherits pantothenate search strings.
_DEFAULT_TOPIC = load_topic()
TITLE_QUERIES = tuple(_DEFAULT_TOPIC.products)
SEARCH_QUERIES = (_DEFAULT_TOPIC.query("openalex"),)
PUBMED_QUERIES = (_DEFAULT_TOPIC.query("pubmed"),)


def inverted_index_to_text(index: dict[str, list[int]] | None) -> str:
    if not index:
        return ""
    pairs: list[tuple[int, str]] = []
    for word, positions in index.items():
        for position in positions:
            if isinstance(position, int):
                pairs.append((position, word))
    return " ".join(word for _, word in sorted(pairs))


def add_pdf_url(record: Record, url: str | None) -> None:
    if url:
        cleaned = html.unescape(str(url)).strip()
        if cleaned and cleaned not in record.pdf_urls:
            record.pdf_urls.append(cleaned)


def record_from_openalex(item: dict[str, Any], source_label: str) -> Record:
    doi = openalex_doi(item)
    primary = item.get("primary_location") or {}
    source = primary.get("source") or {}
    best_oa = item.get("best_oa_location") or {}
    biblio = item.get("biblio") or {}
    authors: list[str] = []
    for authorship in item.get("authorships") or []:
        author = authorship.get("author") or {}
        name = author.get("display_name")
        if name:
            authors.append(str(name))
    rec = Record(
        title=norm_title(item.get("display_name") or item.get("title") or ""),
        doi=doi,
        year=str(item.get("publication_year") or ""),
        journal=str(source.get("display_name") or ""),
        volume=str(biblio.get("volume") or ""),
        issue=str(biblio.get("issue") or ""),
        pages=str(biblio.get("first_page") or ""),
        standard_numbers=standard_numbers(source["issn"] if isinstance(source.get("issn"), list) else []),
        authors=authors,
        abstract=inverted_index_to_text(item.get("abstract_inverted_index")),
        url=doi_url(doi) if doi else str(item.get("id") or ""),
        source_ids=[source_label, str(item.get("id") or "")],
    )
    if item.get("is_retracted") is True:
        rec.source_notices.append({"source": "openalex", "type": "retraction flag"})
    work_access = item.get("open_access")
    if (doi and item.get("is_retracted") is False and isinstance(work_access, dict)
            and not registry_failed(work_access) and work_access.get("is_oa") is True):
        for location in (best_oa, primary, *(item.get("locations") or [])):
            if (isinstance(location, dict) and not registry_failed(location) and location.get("is_oa") is True
                    and location.get("is_published") is True and location.get("version") == "publishedVersion"
                    and isinstance(location.get("pdf_url"), str)):
                add_pdf_url(rec, location["pdf_url"])
    return rec


def _openalex_batch(data: Any, per_query: int, *, offset: int = 0) -> tuple[list[dict[str, Any]], int]:
    """Validate one OpenAlex page, including a partial final page."""
    if not isinstance(data, dict):
        raise ValueError("OpenAlex response must be an object")
    if registry_failed(data):
        raise ValueError("OpenAlex response reported an API error")
    results = data.get("results")
    meta = data.get("meta")
    if not isinstance(results, list):
        raise ValueError("OpenAlex response results must be an array")
    if not isinstance(meta, dict) or type(meta.get("count")) is not int or meta["count"] < 0:
        raise ValueError("OpenAlex response meta.count must be a non-negative integer")
    if registry_failed(meta) or "results" in meta:
        raise ValueError("OpenAlex response metadata reports an error or misplaced results")
    count = meta["count"]
    if count < offset + len(results):
        raise ValueError("OpenAlex response count is smaller than the returned results")
    expected = min(count - offset, per_query)
    if len(results) != expected:
        raise ValueError("OpenAlex response is incomplete for the requested page")
    valid: list[dict[str, Any]] = []
    for item in results:
        if not isinstance(item, dict):
            raise ValueError("OpenAlex response contains a non-object result")
        if registry_failed(item):
            raise ValueError("OpenAlex item reported an API error")
        openalex_doi(item)
        title_value = item.get("display_name") or item.get("title")
        if not isinstance(title_value, str):
            raise ValueError("OpenAlex response contains a non-string title")
        for field in ("primary_location", "best_oa_location", "biblio"):
            value = item.get(field)
            if value is not None and (not isinstance(value, dict) or registry_failed(value)):
                raise ValueError("OpenAlex response contains an invalid nested object")
        source = (item.get("primary_location") or {}).get("source")
        if source is not None and (not isinstance(source, dict) or registry_failed(source)):
            raise ValueError("OpenAlex response contains an invalid source")
        locations = item.get("locations")
        if locations is not None:
            if not isinstance(locations, list) or any(not isinstance(location, dict) or registry_failed(location)
                                                      for location in locations):
                raise ValueError("OpenAlex response contains invalid locations")
        authorships = item.get("authorships")
        if authorships is not None:
            if not isinstance(authorships, list) or any(not isinstance(authorship, dict) for authorship in authorships):
                raise ValueError("OpenAlex response contains invalid authorships")
            for entry in authorships:
                author = entry.get("author")
                if registry_failed(entry) or (author is not None and
                        (not isinstance(author, dict) or registry_failed(author))):
                    raise ValueError("OpenAlex response contains an invalid author")
        abstract_index = item.get("abstract_inverted_index")
        if abstract_index is not None and not isinstance(abstract_index, dict):
            raise ValueError("OpenAlex response contains an invalid abstract index")
        seen_positions: set[int] = set()
        size = 0
        for word, positions in (abstract_index or {}).items():
            if not isinstance(word, str) or not isinstance(positions, list):
                raise ValueError("OpenAlex response contains an invalid abstract index")
            size += (len(word) + 1) * len(positions)
            if size > 256 * 1024:
                raise ValueError("OpenAlex abstract expansion is too large")
            for position in positions:
                if type(position) is not int or position < 0 or position in seen_positions:
                    raise ValueError("OpenAlex response contains an invalid abstract index")
                seen_positions.add(position)
        title = norm_title(title_value)
        if not title:
            raise ValueError("OpenAlex response contains a result without a title")
        valid.append(item)
    return valid, count


def fetch_openalex(
    per_query: int,
    *,
    client: HttpClient,
    api_key: str,
    email: str,
    sleeper: Callable[[float], None] = time.sleep,
    topic: Topic | None = None,
    events: list[AuditEvent] | None = None,
    on_batch: Callable[[list[Record]], None] | None = None,
) -> list[Record]:
    if not api_key:
        raise ValueError("OpenAlex API key is required (set OPENALEX_API_KEY or --openalex-api-key)")
    if not 1 <= per_query <= 200:
        raise ValueError("per_query must be between 1 and 200")
    records: list[Record] = []
    common = {"per-page": str(per_query), "api_key": api_key}
    if email:
        common["mailto"] = email
    for query in (() if topic else TITLE_QUERIES):
        params = {**common, "filter": f"title.search:{query}"}
        url = "https://api.openalex.org/works?" + urllib.parse.urlencode(params)
        data = client.get_json(url)
        try:
            items, total = _openalex_batch(data, per_query)
        except ValueError as exc:
            if events is not None:
                events.append(AuditEvent("search_coverage", "failed", f"query={query}; {exc}", source="openalex"))
            raise
        try:
            for item in items:
                records.append(record_from_openalex(item, f"OpenAlex title:{query}"))
        except (TypeError, AttributeError, ValueError):
            if events is not None:
                events.append(AuditEvent("search_coverage", "failed", f"query={query}; invalid result structure", source="openalex"))
            raise ValueError("OpenAlex response contains an invalid result structure") from None
        if on_batch:
            on_batch(records[-len(items):] if items else [])
        if events is not None:
            events.append(AuditEvent("search_coverage", "truncated" if total > per_query else "success",
                                     f"query={query}; available={total}; retrieved={len(items)}; 单页上限明确记录",
                                     source="openalex"))
        sleeper(0.11)
    for query in ((topic.query("openalex"),) if topic else SEARCH_QUERIES):
        params = {**common, "search": query}
        url = "https://api.openalex.org/works?" + urllib.parse.urlencode(params)
        data = client.get_json(url)
        try:
            items, total = _openalex_batch(data, per_query)
        except ValueError as exc:
            if events is not None:
                events.append(AuditEvent("search_coverage", "failed", f"query={query}; {exc}", source="openalex"))
            raise
        before = len(records)
        try:
            for item in items:
                records.append(record_from_openalex(item, f"OpenAlex search:{query}"))
        except (TypeError, AttributeError, ValueError):
            if events is not None:
                events.append(AuditEvent("search_coverage", "failed", f"query={query}; invalid result structure", source="openalex"))
            raise ValueError("OpenAlex response contains an invalid result structure") from None
        if on_batch:
            on_batch(records[before:])
        if events is not None:
            events.append(AuditEvent("search_coverage", "truncated" if total > per_query else "success",
                                     f"query={query}; available={total}; retrieved={len(records) - before}; 单页上限明确记录",
                                     source="openalex"))
        sleeper(0.11)
    return records


def _pubmed_year(journal: ET.Element | None) -> str:
    if journal is None:
        return ""
    year = journal.findtext("./JournalIssue/PubDate/Year", default="")
    if year:
        return year
    medline_date = journal.findtext("./JournalIssue/PubDate/MedlineDate", default="")
    match = re.search(r"\b(?:18|19|20)\d{2}\b", medline_date)
    return match.group(0) if match else ""


def _pubmed_common_params(email: str, api_key: str) -> dict[str, str]:
    params = {"tool": "d_pan_literature_pipeline", "email": email}
    if api_key:
        params["api_key"] = api_key
    return params


def _pubmed_xml_text(node: ET.Element) -> str:
    # ElementTree has already decoded entities. Preserve ordering and tails
    # without reinterpreting literal markup or joining exponents to the base.
    parts: list[str] = []
    stack: list[ET.Element | str] = [node]
    while stack:
        current = stack.pop()
        if isinstance(current, str):
            parts.append(current)
            continue
        if current.tag.rsplit("}", 1)[-1].lower() == "sup":
            parts.append(superscript_digits("".join(current.itertext())))
            continue
        if current.text:
            parts.append(current.text)
        for child in reversed(current):
            if child.tail:
                stack.append(child.tail)
            stack.append(child)
    text = normalize_scientific_text("".join(parts))
    return " ".join(text.split())


def _pubmed_search_page(data: Any, limit: int, start: int) -> tuple[list[str], int | None]:
    search = data.get("esearchresult") if isinstance(data, dict) else None
    if (not isinstance(search, dict) or registry_page_failed(data, "esearchresult", "idlist")
            or data.get("errorlist") or search.get("errorlist")):
        raise ValueError("PubMed search returned an invalid/error response")
    ids = search.get("idlist")
    if (not isinstance(ids, list) or len(ids) > limit
            or any(not valid_pmid(pmid) for pmid in ids)
            or len(set(ids)) != len(ids)):
        raise ValueError("PubMed search returned invalid or duplicate identifiers")
    if "retstart" in search and str(search["retstart"]) != str(start):
        raise ValueError("PubMed search returned the wrong starting offset")
    if "count" not in search and ids:
        # Older responses can still supply usable IDs, but never prove completeness.
        return ids, None
    total = search.get("count")
    if isinstance(total, str) and re.fullmatch(r"[0-9]{1,16}", total):
        total = int(total)
    if type(total) is not int or total < 0 or len(ids) != min(max(0, total - start), limit):
        raise ValueError("PubMed search returned an invalid or inconsistent count")
    return ids, total


def fetch_pubmed(
    max_results: int,
    *,
    client: HttpClient,
    email: str,
    api_key: str = "",
    start: int = 0,
    sleeper: Callable[[float], None] = time.sleep,
    topic: Topic | None = None,
    events: list[AuditEvent] | None = None,
    on_batch: Callable[[list[Record]], None] | None = None,
) -> list[Record]:
    if not email:
        raise ValueError("PubMed requests require a contact email")
    if (type(max_results) is not int or type(start) is not int or start < 0
            or max_results < 1 or start + max_results > 10_000):
        raise ValueError("PubMed requested page must fit within the first 10000 results")
    records: list[Record] = []
    seen_pmids: dict[str, Record] = {}
    common = _pubmed_common_params(email, api_key)
    delay = 0.11 if api_key else 0.34
    for query in ((topic.query("pubmed"),) if topic else PUBMED_QUERIES):
        params = {
            **common,
            "db": "pubmed",
            "term": query,
            "retmax": str(max_results),
            "retmode": "json",
            "sort": "relevance",
        }
        if start:
            params["retstart"] = str(start)
        esearch_url = (
            "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/esearch.fcgi?"
            + urllib.parse.urlencode(params)
        )
        ids, total = _pubmed_search_page(client.get_json(esearch_url), max_results, start)
        if events is not None:
            status = "truncated" if total is None or start or total > len(ids) else "success"
            available = total if total is not None else "unknown"
            events.append(AuditEvent("search_coverage", status,
                                     f"query={query}; available={available}; retrieved_ids={len(ids)}", source="pubmed"))
        sleeper(delay)
        for offset in range(0, len(ids), 100):
            chunk = ids[offset : offset + 100]
            body = urllib.parse.urlencode(
                {**common, "db": "pubmed", "id": ",".join(chunk), "retmode": "xml"}
            ).encode("utf-8")
            response = client.post_bytes(
                "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/efetch.fcgi",
                body,
            )
            root = ET.fromstring(response.body)
            if root.tag != "PubmedArticleSet" or root.find(".//ERROR") is not None:
                raise ValueError("PubMed efetch returned an invalid/error response")
            batch: list[Record] = []
            received_ids: list[str] = []
            id_issues: dict[str, str] = {}
            for article in root.findall("./PubmedArticle"):
                medline = article.find("./MedlineCitation")
                art = medline.find("./Article") if medline is not None else None
                if art is None:
                    continue
                title_node = art.find("./ArticleTitle")
                title = _pubmed_xml_text(title_node) if title_node is not None else ""
                journal = art.find("./Journal")
                authors: list[str] = []
                for author in art.findall("./AuthorList/Author"):
                    last = author.findtext("LastName", default="")
                    fore = author.findtext("ForeName", default="")
                    collective = author.findtext("CollectiveName", default="")
                    name = " ".join(part for part in (fore, last) if part) or collective
                    if name:
                        authors.append(name)
                abstract = " ".join(
                    _pubmed_xml_text(node)
                    for node in art.findall("./Abstract/AbstractText")
                )
                pmid = medline.findtext("./PMID", default="") if medline is not None else ""
                if not valid_pmid(pmid) or not title:
                    continue
                try:
                    doi, pmcid = pubmed_ids(article, pmid)
                except IdentifierIssue as exc:
                    # Keep this row for diagnosis without choosing a conflicting
                    # DOI, constructing unsafe PDF links or losing its neighbours.
                    doi = pmcid = ""
                    id_issues[pmid] = str(exc)
                rec = Record(
                    title=title,
                    doi=doi,
                    year=_pubmed_year(journal),
                    journal=journal.findtext("./Title", default="") if journal is not None else "",
                    volume=journal.findtext("./JournalIssue/Volume", default="") if journal is not None else "",
                    issue=journal.findtext("./JournalIssue/Issue", default="") if journal is not None else "",
                    pages=art.findtext("./Pagination/MedlinePgn", default=""),
                    standard_numbers=standard_numbers(el.text or "" for el in art.findall("./Journal/ISSN")),
                    authors=authors,
                    abstract=abstract,
                    pmid=pmid,
                    pmcid=pmcid,
                    source_ids=["PubMed", pmid],
                    url=doi_url(doi) if doi else f"https://pubmed.ncbi.nlm.nih.gov/{pmid}/",
                    publication_types=[node.text or "" for node in art.findall("./PublicationTypeList/PublicationType")],
                )
                if pmid in id_issues:
                    rec.processing_warnings.append(SOURCE_QUARANTINE)
                rec.source_notices = _pubmed_notices(medline, pmid)
                batch.append(rec)
                received_ids.append(str(pmid))
            requested_ids = set(chunk)
            received_set = set(received_ids)
            missing = sorted(requested_ids - received_set)
            unexpected = sorted(received_set - requested_ids)
            duplicates = sorted(pmid for pmid, n in Counter(received_ids).items() if n > 1)
            diagnostics = {"requested": chunk, "received": received_ids, "missing": missing,
                           "unexpected": unexpected, "duplicate": duplicates}
            unique_batch: list[Record] = []
            conflicts: set[str] = set()
            for record in batch:
                previous = seen_pmids.get(record.pmid)
                if previous is not None:
                    if previous == record:
                        continue
                    conflicts.add(record.pmid)
                    if SOURCE_QUARANTINE not in previous.processing_warnings:
                        previous.processing_warnings.append(SOURCE_QUARANTINE)
                if (record.pmid not in requested_ids or previous is not None) and SOURCE_QUARANTINE not in record.processing_warnings:
                    record.processing_warnings.append(SOURCE_QUARANTINE)
                seen_pmids[record.pmid] = record
                unique_batch.append(record)
            if conflicts:
                diagnostics["conflicting"] = sorted(conflicts)
            if id_issues:
                diagnostics["identifier_issues"] = id_issues
            records.extend(unique_batch)
            if on_batch and unique_batch:
                on_batch(unique_batch)
            if missing or unexpected or duplicates or conflicts or id_issues or len(received_ids) != len(chunk):
                if events is not None:
                    events.append(AuditEvent("efetch_coverage", "failed", json.dumps(diagnostics, ensure_ascii=False, sort_keys=True), source="pubmed"))
                raise ValueError("PubMed efetch batch is incomplete: " + json.dumps(diagnostics, ensure_ascii=False, sort_keys=True))
            if events is not None:
                events.append(AuditEvent("efetch_coverage", "success", json.dumps(diagnostics, ensure_ascii=False, sort_keys=True), source="pubmed"))
            sleeper(delay)
    return records


def _pubmed_notices(medline: ET.Element, pmid: str) -> list[dict]:
    links = []
    incomplete = medline.find("./CommentsCorrections") is not None
    for group in medline.findall("./CommentsCorrectionsList"):
        for node in group:
            kind = node.get("RefType", "")
            if node.tag != "CommentsCorrections":
                incomplete = True
            elif link := article_link("pubmed", kind, node.findtext("./PMID"), pmid):
                links.append(link)
            elif notice_kind(kind) not in NON_NOTICE_LINKS:
                incomplete = True
    if incomplete:
        links.append({"source": "pubmed", "type": INCOMPLETE})
    return distinct_links(links)


def _epmc_overlap(previous: Record, item: dict) -> bool:
    """Never silently discard conflicting metadata or later notices at a page boundary."""
    try:
        other = epmc_record(item)
        if (previous.title == other.title
                and not any(a and b and a != b for a, b in (
                    (previous.doi, other.doi), (previous.pmcid, other.pmcid),
                    (previous.year, other.year), (previous.abstract, other.abstract)))
                and sorted(previous.publication_types) == sorted(other.publication_types)):
            previous.source_notices = distinct_links(previous.source_notices + other.source_notices)
            return True
    except (ValueError, TypeError, AttributeError, KeyError):
        pass
    if SOURCE_QUARANTINE not in previous.processing_warnings:
        previous.processing_warnings.append(SOURCE_QUARANTINE)
    return False


def fetch_europepmc(max_results: int, *, client: HttpClient, topic: Topic,
                    events: list[AuditEvent], store: MetadataStore | None = None,
                    on_batch: Callable[[list[Record]], None] | None = None,
                    sleeper: Callable[[float], None] = time.sleep) -> list[Record]:
    """Cursor pagination with a declared budget; missing pages are never 'zero hits'."""
    if not 1 <= max_results <= 100_000:
        raise ValueError("Europe PMC max_results must be 1..100000")
    query, cursor = topic.query("europepmc"), "*"
    # Keep room for new records when a cursor page repeats the previous tail.
    page_size = min(100, max_results)
    seen_cursors: set[str] = set()
    seen_ids: dict[tuple[str, str], Record | None] = {}
    records: list[Record] = []
    total = None
    while len(records) < max_results:
        if cursor in seen_cursors:
            raise ValueError("Europe PMC cursor repeated before all requested results were read")
        seen_cursors.add(cursor)
        url = EPMC_SEARCH + urllib.parse.urlencode({"query": query, "format": "json", "resultType": "core",
                                                   "pageSize": page_size, "cursorMark": cursor})
        data = store.get(url)[0] if store else client.get_json(url)
        container = data.get("resultList") if isinstance(data, dict) else None
        items = container.get("result") if isinstance(container, dict) else None
        if (not isinstance(items, list) or registry_page_failed(data, "resultList", "result")
                or type(data.get("hitCount")) is not int or data["hitCount"] < 0):
            raise ValueError("Europe PMC search response is invalid")
        page_total = data["hitCount"]
        if total is None:
            total = page_total
        elif page_total != total:
            message = (f"Europe PMC hitCount changed during pagination: "
                       f"initial={total}; current={page_total}; retrieved={len(records)}")
            events.append(AuditEvent("search_coverage", "failed", f"query={query}; {message}",
                                     source="europepmc"))
            raise ValueError(message)
        batch = []
        remaining = max_results - len(records)
        inconsistent = 0
        for item in items:
            if not isinstance(item, dict):
                if len(batch) < remaining:
                    raise ValueError("Europe PMC returned a non-object item")
                continue
            identity = (item.get("source"), item.get("id"))
            has_identity = all(isinstance(part, str) and part.strip() for part in identity)
            if has_identity and identity in seen_ids:
                previous = seen_ids[identity]
                if previous is not None and not _epmc_overlap(previous, item):
                    inconsistent += 1
                continue
            if len(batch) < remaining and (not has_identity or not isinstance(item.get("title"), str)
                                           or not norm_title(item["title"])):
                raise ValueError("Europe PMC returned an item without identity/title")
            if has_identity:
                seen_ids[identity] = None
                if len(batch) < remaining:
                    row = epmc_record(item)
                    seen_ids[identity] = row
                    batch.append(row)
        if len(seen_ids) > total:
            message = (f"Europe PMC returned more unique IDs than hitCount: "
                       f"hitCount={total}; unique_ids={len(seen_ids)}; retrieved={len(records)}")
            events.append(AuditEvent("search_coverage", "failed", f"query={query}; {message}",
                                     source="europepmc"))
            raise ValueError(message)
        records.extend(batch)
        if on_batch:
            on_batch(batch)
        if inconsistent:
            message = f"Europe PMC returned inconsistent repeated records: {inconsistent}"
            events.append(AuditEvent("search_coverage", "failed", f"query={query}; {message}", source="europepmc"))
            raise ValueError(message)
        if len(records) >= min(total, max_results):
            break
        next_cursor = data.get("nextCursorMark")
        if not batch or not isinstance(next_cursor, str) or not next_cursor.strip() or next_cursor == cursor:
            raise ValueError("Europe PMC pagination ended before hitCount was reached")
        cursor = next_cursor
        sleeper(0.15)
    events.append(AuditEvent("search_coverage", "truncated" if len(records) < total else "success",
                             f"query={query}; available={total}; retrieved={len(records)}; limit={max_results}",
                             source="europepmc"))
    return records
