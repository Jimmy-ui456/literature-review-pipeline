"""Bounded candidate recovery, with an offline plan and auditable citation routes.

No result is approved evidence. Europe PMC covers indexed life science literature,
not all disciplines. API-reported exhaustion never proves exhaustive recall.
"""
from __future__ import annotations

import argparse
from collections import Counter, deque
from dataclasses import asdict, dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import sys
from typing import Any
from urllib.parse import quote, urlencode, urlsplit

from . import dblp_keyword, doaj_keyword, openalex_keyword, openaire_keyword
from .core import DOI_CONTRIBUTION, keyword_hits, norm_doi, norm_title
from .article_ids import check_epmc_ids, valid_pmcid, valid_pmid
from .jsonio import loads as _decode_json
from .net import HttpClient, NetworkError, ServiceHealth, registry_failed, registry_page_failed, reject_access_check
from .topics import KeywordTopic, Topic, _parse_topic, _topic_path, europepmc_query, keyword_topic, validate_aliases

EPMC = "https://www.ebi.ac.uk/europepmc/webservices/rest"
CROSSREF = "https://api.crossref.org/works/"
# Static /prefixes/{prefix} membership checks are for discovery only.
_PUBLISHER_MEMBERS = {"10.1371": "340", "10.3389": "1965", "10.7554": "4374",
                      "10.1590": "530", "10.21105": "8722", "10.18653": "1643"}
PUBLISHER_PREFIXES = tuple(_PUBLISHER_MEMBERS)
MAX_JSON = 4 * 1024 * 1024
_INDEXES = {"openalex": openalex_keyword, "openaire": openaire_keyword, "doaj": doaj_keyword,
            "dblp": dblp_keyword}
_INDEX_ID = {"openalex": "openalex_work", "openaire": "openaire_product", "doaj": "doaj_article",
             "dblp": "dblp_key"}
_KEYWORD_SOURCES = ("europepmc", "crossref", *_INDEXES)
SOURCES = {"MED", "PMC", "AGR", "CBA", "CTX", "ETH", "HIR", "NBK", "PAT", "PPR"}


def publisher_prefixes(journal_only: bool) -> tuple[str, ...]:
    return tuple(p for p in PUBLISHER_PREFIXES if not journal_only or p != "10.18653")


def _publisher_result(row: dict, doi: str, selected: list[str]) -> bool:
    """A transferred title retains its DOI even under a different responsible prefix."""
    owner = row.get("prefix")
    if not doi or not isinstance(owner, str) or owner not in selected:
        return False
    original = doi.partition("/")[0]
    if original == owner:
        return True
    # Do not infer a transfer across known access routes, rewrite the DOI or
    # derive a publisher file URL from registration metadata.
    return (original not in PUBLISHER_PREFIXES and row.get("source") == "Crossref"
            and row.get("member") == _PUBLISHER_MEMBERS[owner]
            and isinstance(row.get("publisher"), str) and bool(row["publisher"].strip())
            and isinstance(row.get("URL"), str) and row["URL"].lower() == "https://doi.org/" + doi)


def _read_bytes(path: Path, limit: int, *, too_large: str = "JSON input exceeds 4 MiB") -> bytes:
    with path.open("rb") as stream:
        size = os.fstat(stream.fileno()).st_size
        if size > limit:
            raise ValueError(too_large)
        body = stream.read(size + 1)
        if len(body) != size:
            raise ValueError("JSON file size changed during read")
        return body


def _read_json(path: Path, *, expected_hash: str | None = None) -> Any:
    raw = _read_bytes(path, MAX_JSON)
    if expected_hash is not None and hashlib.sha256(raw).hexdigest() != expected_hash:
        raise ValueError("saved JSON input changed after review")
    return _decode_json(raw)


def _doi(value: Any) -> str:
    if not isinstance(value, str):
        return ""
    if re.search(r"[\x00-\x1f\x7f]", value):
        return ""
    # Only explicit DOI fields, never titles/unstructured reference strings.
    # Apply the query restrictions *after* decoding an explicit resolver URL.
    name = norm_doi(value)
    if not name or len(name.partition("/")[2]) > 180 or '"' in name or "\\" in name:
        return ""
    if ("<" in name or ">" in name) and not re.fullmatch(rf"[^<>]+{DOI_CONTRIBUTION}[^<>]*", name):
        return ""
    return name


def _is_doi_seed_observation(observation: dict) -> bool:
    payload = observation["payload"]
    return (
        observation["route"] == {"kind": "seed"}
        and "request_id" in observation
        and observation["request_id"] is None
        and payload.keys() == {"doi"}
        and bool(_doi(payload["doi"]))
    )


def _title_representation_variants(observations: list[dict]) -> tuple[str, list[str]] | None:
    payloads = [observation["payload"] for observation in observations]
    titles = [observation["payload"].get("title") for observation in observations
              if not _is_doi_seed_observation(observation)]
    title = next((value for value in titles if isinstance(value, str)), "")
    if not title.strip() or [title] not in titles or any(value not in (title, [title]) for value in titles):
        return None
    primary_dois = {_doi(payload.get("doi") or payload.get("DOI")) for payload in payloads}
    explicit_dois = {_doi(payload[field]) for payload in payloads for field in ("doi", "DOI")
                     if payload.get(field)}
    if len(primary_dois) != 1 or "" in primary_dois or explicit_dois != primary_dois:
        return None
    return title, [title]


def _epmc_id(source: Any, identifier: Any) -> tuple[str, str] | None:
    if not isinstance(source, str) or not isinstance(identifier, str):
        return None
    source = source.upper()
    if source not in SOURCES or not re.fullmatch(r"[A-Za-z0-9_-]{1,80}", identifier):
        return None
    if source == "MED" and not valid_pmid(identifier):
        return None
    if source == "PMC" and not valid_pmcid(identifier):
        return None
    return source, identifier.upper() if source == "PMC" else identifier


def _untitled_patent(item: dict) -> bool:
    """A blank title can occur on a Europe PMC patent. Never infer an article from it."""
    title = item.get("title")
    return (item.get("source") == "PAT" and isinstance(title, str) and not title.strip()
            and item.get("pubTypeList") == {"pubType": ["Patent"]}
            and not {"doi", "DOI", "pmid", "pmcid", "fullTextIdList", "pubType",
                     "commentCorrectionList", "commentCorrection"}.intersection(item))


def _original_title_only(item: dict) -> bool:
    """A journal may supply only original-title. Keep its DOI under review, never infer a title."""
    if (item.get("type") != "journal-article" or item.get("source") != "Crossref"
            or item.get("title") != [""] or not _doi(item.get("DOI"))
            or {"doi", "pmid", "pmcid", "update-to", "updated-by", "relation", "update-policy",
                "commentCorrection", "commentCorrectionList"}.intersection(item)):
        return False
    for key in ("original-title", "container-title"):
        values = item.get(key)
        if not isinstance(values, list) or not values or not all(isinstance(t, str) and t.strip() for t in values):
            return False
    issued = item.get("issued")
    parts = issued.get("date-parts") if isinstance(issued, dict) else None
    return bool(isinstance(parts, list) and len(parts) == 1 and isinstance(parts[0], list) and parts[0]
                and type(parts[0][0]) is int and 1 <= parts[0][0] <= 9999)


def _project_grant(item: dict) -> bool:
    """Crossref grants can have a project title and no article title."""
    if (item.get("type") != "grant" or item.get("source") != "Crossref"
            or not isinstance(item.get("award"), str) or not item["award"].strip()
            or {"doi", "title", "pmid", "pmcid", "update-to", "updated-by", "relation",
                "update-policy", "commentCorrection", "commentCorrectionList"}.intersection(item)):
        return False
    projects = item.get("project")
    if not isinstance(projects, list) or len(projects) != 1 or not isinstance(projects[0], dict):
        return False
    titles = projects[0].get("project-title")
    return bool(isinstance(titles, list) and titles and all(
        isinstance(t, dict) and isinstance(t.get("title"), str) and t["title"].strip() for t in titles))


def _ranked_item_signature(item: dict) -> str:
    # Relevance scores are query-dependent. Every other field, including
    # notices and changes in the author list, remains part of the comparison.
    if type(item.get("score")) in (int, float):
        item = {k: v for k, v in item.items() if k != "score"}
    raw = json.dumps(item, ensure_ascii=False, sort_keys=True, allow_nan=False, separators=(",", ":"))
    return hashlib.sha256(raw.encode()).hexdigest()


def validate_seeds(values: Any) -> list[dict]:
    if not isinstance(values, list) or len(values) > 100:
        raise ValueError("seeds must be an array of at most 100 identifiers")
    result = []
    for value in values:
        if not isinstance(value, dict):
            raise ValueError("each seed must be an object")
        if set(value) == {"doi"} and (doi := _doi(value["doi"])):
            clean = {"doi": doi}
        elif set(value) == {"source", "id"} and (pair := _epmc_id(value["source"], value["id"])):
            source, identifier = pair
            clean = {"source": source, "id": identifier}
        else:
            raise ValueError("seed needs a valid DOI or Europe PMC source/id")
        if clean not in result:
            result.append(clean)
    return result


@dataclass(frozen=True)
class Budgets:
    requests: int = 50
    pages: int = 30
    records: int = 1000  # all observations, including duplicates and unresolved references
    depth: int = 1
    page_size: int = 100

    def validate(self) -> None:
        for name, high in (("requests", 500), ("pages", 500), ("records", 5000), ("page_size", 1000)):
            value = getattr(self, name)
            if type(value) is not int or not 1 <= value <= high:
                raise ValueError(f"{name} budget must be 1..{high}")
        if type(self.depth) is not int or not 0 <= self.depth <= 5:
            raise ValueError("depth budget must be 0..5")


def _engineering_terms(protocol: dict) -> list[str]:
    expected = {"schema_version", "domain", "id", "name", "facets", "official_queries", "boundaries"}
    if (set(protocol) != expected or type(protocol.get("schema_version")) is not int
            or protocol["schema_version"] != 1 or protocol.get("domain") != "engineering"):
        raise ValueError("invalid engineering protocol schema")
    if not isinstance(protocol.get("id"), str) or not re.fullmatch(r"[a-z][a-z0-9_-]{0,63}", protocol["id"]):
        raise ValueError("invalid engineering protocol id")
    for field in ("name", "boundaries"):
        if not isinstance(protocol[field], str) or not protocol[field].strip() or len(protocol[field]) > 10000:
            raise ValueError("invalid engineering text")
    facets = protocol["facets"]
    if not isinstance(facets, list) or not 1 <= len(facets) <= 50:
        raise ValueError("engineering facets must be a bounded nonempty array")
    terms, ids = [], []
    for facet in facets:
        if not isinstance(facet, dict) or set(facet) != {"id", "label", "terms", "query", "source_kinds"}:
            raise ValueError("invalid engineering facet")
        if (not isinstance(facet["id"], str) or not re.fullmatch(r"[a-z][a-z0-9_-]{0,63}", facet["id"])
                or facet["id"] in ids):
            raise ValueError("invalid or duplicate facet id")
        ids.append(facet["id"])
        validate_aliases([facet["label"], facet["query"]])
        terms.extend(validate_aliases(facet["terms"]))
        if not isinstance(facet["source_kinds"], list) or not facet["source_kinds"] or any(
                kind not in {"research", "review", "facility", "vendor", "institution", "hazard", "bibliography"}
                for kind in facet["source_kinds"]):
            raise ValueError("invalid facet source kinds")
    official = protocol["official_queries"]
    if not isinstance(official, list) or len(official) > 100:
        raise ValueError("invalid official query array")
    for item in official:
        if not isinstance(item, dict) or set(item) != {"kind", "domain", "query"} or any(
                not isinstance(value, str) or not value.strip() or len(value) > 1000 for value in item.values()):
            raise ValueError("invalid official query metadata")
    return list(dict.fromkeys(terms))


def load_discovery_topic(name: str) -> Topic | dict:
    data = _read_json(_topic_path(name, "invalid topic name"))
    if isinstance(data, dict) and data.get("domain") == "engineering":
        _engineering_terms(data)
        return data
    return _parse_topic(data)


EPMC_OPEN_FILTER = "OPEN_ACCESS:y AND IN_EPMC:y"
_OPEN_SUFFIX = " AND " + EPMC_OPEN_FILTER


def epmc_keyword(term: str, *, open_only: bool = False) -> str:
    return f'TITLE_ABS:"{term}"' + (_OPEN_SUFFIX if open_only else "")


def epmc_term(query: str) -> str:
    """Recover the literal phrase for local match counts and continuation previews."""
    return query.removesuffix(_OPEN_SUFFIX).removeprefix('TITLE_ABS:"').removesuffix('"')


def epmc_open_query(query: str) -> bool:
    return query.endswith(_OPEN_SUFFIX)


def build_plan(topic: Topic | dict, aliases: list[str], seeds: list[dict], budgets: Budgets,
               *, sources: list[str] | None = None, crossref_journal_only: bool = False,
               crossref_window_from: int | None = None, europepmc_open_extra: bool = False,
               paused_sources: dict[str, int] | None = None, crossref_publisher_extra: bool = False) -> dict:
    if isinstance(topic, dict):
        base = _engineering_terms(topic)
        data = topic
    else:
        base = [*topic.products, *topic.pathway_terms]
        data = {k: list(v) if isinstance(v, tuple) else v for k, v in topic.to_dict().items()}
    budgets.validate()
    aliases = validate_aliases(aliases)
    seeds = validate_seeds(seeds)
    sources = ["europepmc"] if sources is None else sources
    if (not isinstance(sources, list) or not sources
            or any(source not in _KEYWORD_SOURCES for source in sources)):
        raise ValueError("choose one or more of " + ", ".join(_KEYWORD_SOURCES))
    sources = list(dict.fromkeys(sources))
    if _INDEXES.keys() & set(sources) and (not isinstance(topic, KeywordTopic) or len(base) > 6
                                                  or budgets.page_size > 100):
        raise ValueError("Keyword indexes require up to six --keyword phrases and a page size up to 100")
    if type(crossref_journal_only) is not bool or (crossref_journal_only and "crossref" not in sources):
        raise ValueError("--crossref-journal-only requires --source crossref")
    if (type(europepmc_open_extra) is not bool or
            (europepmc_open_extra and ("europepmc" not in sources or not isinstance(topic, KeywordTopic)))):
        raise ValueError("--europepmc-open-extra requires a keyword search with Europe PMC")
    if (type(crossref_publisher_extra) is not bool or
            (crossref_publisher_extra and ("crossref" not in sources or not isinstance(topic, KeywordTopic)))):
        raise ValueError("--crossref-publisher-extra requires a keyword search with Crossref")
    terms = validate_aliases(base + aliases)
    if isinstance(topic, KeywordTopic):
        if aliases:
            raise ValueError("Repeat --keyword for alternative terms instead of combining it with --alias")
        queries = [epmc_keyword(term) for term in terms] if "europepmc" in sources else []
        if europepmc_open_extra:
            queries.extend(epmc_keyword(term, open_only=True) for term in terms)
    else:
        queries = list(dict.fromkeys(map(europepmc_query, (base, terms)))) if "europepmc" in sources else []
    fingerprint = hashlib.sha256(json.dumps(data, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
    plan = {"schema_version": 1, "topic": data, "topic_fingerprint": fingerprint,
            "aliases": aliases, "queries": queries, "sources": sources,
            "crossref_queries": terms if "crossref" in sources else [],
            "seeds": seeds, "budgets": asdict(budgets),
            "candidate_status": "unreviewed", "approval": None,
            "limits": ["Europe PMC indexed life science coverage only; select Crossref for broader disciplines",
                       "Crossref query terms are individual relevance-ranked text searches, not Boolean OR",
                       "Citation expansion uses Europe PMC identifiers independently of selected keyword providers",
                       "No exhaustive recall claim",
                       "Crossref supplies deposited backward references; no forward citation endpoint",
                       "Citation-only metadata without a stable identifier remains unresolved"]}
    if crossref_journal_only:
        plan["crossref_filter"] = "type:journal-article"
        plan["limits"].append("Journal-only filter applies to Crossref text searches, not citations or Europe PMC")
    if europepmc_open_extra:
        plan["europepmc_open_extra"] = EPMC_OPEN_FILTER
        plan["limits"].append("Extra Europe PMC open full-text searches use the same budget. File access is unverified.")
    if crossref_publisher_extra:
        plan["crossref_publisher_extra"] = list(publisher_prefixes(crossref_journal_only))
        plan["limits"].append("Additional Crossref prefix searches share the same budget. Prefixes are not licences.")
    if "openalex" in sources:
        plan["openalex_queries"] = terms
        plan["openalex_filter"] = openalex_keyword.FILTER
        plan["openalex_fields"] = openalex_keyword.FIELDS
        plan["limits"].append("OpenAlex open articles and reviews with DOI, up to three pages per term. "
                              "The open label may refer to a different version. File access is unverified.")
    if "openaire" in sources:
        plan["openaire_queries"] = terms
        plan["openaire_filter"] = openaire_keyword.FILTER
        plan["openaire_fields"] = openaire_keyword.FIELDS
        plan["limits"].append(openaire_keyword.CREDIT + ". Up to three pages per public term. "
                              "Only records with one DOI and a matching open journal article enter screening.")
    if "doaj" in sources:
        for term in terms:
            doaj_keyword.url(term, budgets.page_size)
        plan["doaj_queries"] = terms
        plan["doaj_fields"] = doaj_keyword.FIELDS
        plan["limits"].append(doaj_keyword.CREDIT + ". Up to three pages per phrase. No article links are followed.")
    if "dblp" in sources:
        for term in terms:
            dblp_keyword.url(term, budgets.page_size)
        plan["dblp_queries"] = terms
        plan["dblp_fields"] = dblp_keyword.FIELDS
        plan["limits"].append(dblp_keyword.CREDIT + ". Word prefix search, up to three pages. "
                              "Journal articles and conference papers only. No article links are followed.")
    if paused_sources is not None:
        if (not isinstance(paused_sources, dict) or not paused_sources or not set(paused_sources) < set(sources)
                or any(type(n) is not int or n not in (1, 2) for n in paused_sources.values())
                or not isinstance(topic, KeywordTopic) or seeds or budgets.depth or budgets.page_size not in (20, 50)
                or budgets.requests != budgets.pages or budgets.records != budgets.pages * budgets.page_size):
            raise ValueError("invalid paused keyword sources")
        plan["paused_sources"] = dict(paused_sources)
    if crossref_window_from is not None:
        if (type(crossref_window_from) is not int or crossref_window_from not in (2, 3)
                or "crossref" not in sources or not isinstance(topic, KeywordTopic) or seeds
                or budgets.depth or budgets.page_size not in (20, 50)):
            raise ValueError("Crossref window checks require a bounded public keyword search")
        plan["crossref_window_from"] = crossref_window_from
    if isinstance(topic, dict):
        if "crossref" in sources:
            plan["crossref_queries"] = list(dict.fromkeys(terms + [facet["query"] for facet in topic["facets"]]))
        plan["limits"].append("Official engineering document queries remain a separate workflow; not executed by this tool")
    return plan


class RequestNotSent(Exception):
    """The user stopped the queue or the service asked us to pause before dispatch."""


class BudgetStop(Exception):
    pass


def _empty_term_matches(term: str) -> dict:
    return {"term": term, "checked": 0, "title": 0, "abstract": 0, "either": 0, "missing_abstract": 0}


def _count_term_match(stats: dict, item: dict) -> None:
    """Count observations with visible text matches, not papers or relevance."""
    titles = item.get("title")
    titles = titles if isinstance(titles, list) else [titles]
    abstract = item.get("abstractText", item.get("abstract"))
    abstract = norm_title(abstract) if isinstance(abstract, str) else ""
    terms = (stats["term"],)
    in_title = bool(keyword_hits(terms, *(norm_title(t) for t in titles if isinstance(t, str))))
    in_abstract = bool(keyword_hits(terms, abstract))
    stats["checked"] += 1
    stats["title"] += in_title
    stats["abstract"] += in_abstract
    stats["either"] += in_title or in_abstract
    stats["missing_abstract"] += not abstract


def _plan_topic(data: dict) -> Topic | dict:
    if data.get("domain") == "engineering":
        return data  # build_plan validates the engineering protocol
    if data.get("domain") == "keywords":
        return _parse_topic(data)
    if set(data) != set(Topic.__dataclass_fields__) or data.get("schema_version") != 1:
        raise ValueError("invalid topic schema")
    for field in ("id", "name", "question"):
        if not isinstance(data[field], str) or not data[field].strip() or len(data[field]) > 10000:
            raise ValueError("invalid topic text")
    if not re.fullmatch(r"[a-z][a-z0-9_-]{0,63}", data["id"]):
        raise ValueError("invalid topic id")
    clean = dict(data)
    for field in ("products", "pathway_terms", "hosts", "interventions", "exclusions"):
        clean[field] = tuple(validate_aliases(data[field]))
        if field in {"products", "hosts", "interventions"} and not clean[field]:
            raise ValueError("missing topic terms")
    return Topic(**clean)


def _check_plan_shape(plan: Any) -> None:
    if not isinstance(plan, dict) or not isinstance(plan.get("topic"), dict):
        raise ValueError("invalid plan")
    if not isinstance(plan.get("budgets"), dict) or set(plan["budgets"]) != set(Budgets.__dataclass_fields__):
        raise ValueError("invalid plan budgets")
    # Dict equality alone treats True, 1 and 1.0 as interchangeable.
    numbers = (plan.get("schema_version"), plan["topic"].get("schema_version"), *plan["budgets"].values())
    if any(type(value) is not int for value in numbers):
        raise ValueError("plan versions and budgets must be integers")


def validate_plan(plan: Any) -> dict:
    _check_plan_shape(plan)
    rebuilt = build_plan(_plan_topic(plan["topic"]), plan.get("aliases"), plan.get("seeds"), Budgets(**plan["budgets"]),
                         sources=plan.get("sources"), crossref_journal_only="crossref_filter" in plan,
                         crossref_window_from=plan.get("crossref_window_from"),
                         crossref_publisher_extra="crossref_publisher_extra" in plan,
                         europepmc_open_extra="europepmc_open_extra" in plan, paused_sources=plan.get("paused_sources"))
    if plan != rebuilt:
        raise ValueError("plan fingerprint, queries, or protocol fields were modified")
    return plan


def keyword_routes(terms: tuple[str, ...], sources: tuple[str, ...], size: int, *,
                   journal_only: bool, open_extra: bool, publisher_extra: bool = False) -> dict[str, tuple[str, str]]:
    """The literal first-page requests in consent order, independent of a stored URL list."""
    routes = {}
    for term in terms:
        for source in sources:
            if source == "europepmc":
                url = epmc_search_url(epmc_keyword(term), size)
            elif source in _INDEXES:
                url = _INDEXES[source].url(term, size)
            else:
                url = ranked_crossref_url(term, size, journal_only=journal_only)
            routes[url] = (source, term)
    if open_extra:
        for term in terms:
            url = epmc_search_url(epmc_keyword(term, open_only=True), size)
            routes[url] = ("europepmc", term)
    if publisher_extra:
        for term in terms:
            url = ranked_crossref_url(term, size, journal_only=journal_only, publishers=True)
            routes[url] = ("crossref", term)
    return routes


def plan_digest(plan: dict) -> str:
    """Bind the complete search scope, including seeds, aliases, sources and limits."""
    canonical = json.dumps(plan, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(canonical.encode()).hexdigest()


def epmc_search_url(query: str, page_size: int, cursor: str = "*") -> str:
    return EPMC + "/search?" + urlencode({"query": query, "format": "json", "resultType": "core",
                                        "pageSize": page_size, "cursorMark": cursor, "synonym": "true"})


def valid_public_cursor(cursor: str) -> bool:
    return bool(re.fullmatch(r"[A-Za-z0-9+/_=-]{1,512}", cursor))


def ranked_crossref_url(query: str, page_size: int, offset: int = 0, *, journal_only: bool = False,
                        publishers: bool = False) -> str:
    params = {"query": query, "rows": page_size, "offset": offset, "sort": "score", "order": "desc"}
    filters = ["prefix:" + p for p in publisher_prefixes(journal_only)] if publishers else []
    if journal_only:
        filters.append("type:journal-article")
    if filters:
        params["filter"] = ",".join(filters)
    return CROSSREF.rstrip("/") + "?" + urlencode(params)


def _first_routes(plan: dict) -> dict[str, tuple[str, str]]:
    """Only exact, keyword-only first pages can participate in an incremental search."""
    if plan["topic"].get("domain") != "keywords":
        raise ValueError("public keywords required")
    terms = plan["topic"]["terms"]
    size, sources = plan["budgets"]["page_size"], plan["sources"]
    journal_only = "crossref_filter" in plan
    open_extra = "europepmc_open_extra" in plan
    publisher_extra = "crossref_publisher_extra" in plan
    routes = keyword_routes(tuple(terms), tuple(sources), size, journal_only=journal_only,
                            open_extra=open_extra, publisher_extra=publisher_extra)
    n = len(routes)
    expected = build_plan(keyword_topic(list(terms)), [], [], Budgets(n, n, n * size, 0, size),
                          sources=sources, crossref_journal_only=journal_only, europepmc_open_extra=open_extra,
                          crossref_publisher_extra=publisher_extra)
    if plan != expected:
        raise ValueError("expected first-page budgets, sources and filters")
    return routes


def _supplement_routes(prior: dict, current: dict) -> tuple[dict, dict]:
    initial, combined = _first_routes(prior), _first_routes(current)
    old, new = prior["topic"]["terms"], current["topic"]["terms"]
    if old != new:
        if not len(old) < len(new) <= 6 or new[:len(old)] != old:
            raise ValueError("the previous terms must be preserved")
        if (prior["sources"] != current["sources"]
                or prior.get("crossref_publisher_extra") != current.get("crossref_publisher_extra")
                or prior.get("europepmc_open_extra") != current.get("europepmc_open_extra")):
            raise ValueError("add terms or sources separately")
    # A change of page size or of an existing filter also changes its URL.
    if not initial.keys() < combined.keys() or any(combined[k] != v for k, v in initial.items()):
        raise ValueError("the previous endpoints and filters must be preserved")
    return initial, combined


def _safe_endpoint(url: str) -> bool:
    if not isinstance(url, str):
        return False
    parts = urlsplit(url)
    return (parts.scheme == "https" and not parts.username and not parts.password
            and parts.port is None and
            ((parts.netloc == "api.openalex.org" and parts.path == "/works" and not parts.fragment)
             or (parts.netloc == "api.dblp.org" and dblp_keyword.valid_url(url))
             or (parts.netloc == "doaj.org" and doaj_keyword.valid_url(url))
             or (parts.netloc == "api.openaire.eu" and parts.path == "/graph/v4/research-products"
                 and not parts.fragment)
             or (parts.netloc == "www.ebi.ac.uk" and parts.path.startswith("/europepmc/webservices/rest/"))
             or (parts.netloc == "api.crossref.org" and
                 (parts.path == "/works" or parts.path.startswith("/works/")))))


@dataclass(frozen=True)
class _Snapshot:
    path: Path
    size: int
    sha256: str

    def read(self) -> bytes:
        if self.path.is_symlink():
            raise ValueError("replay snapshot cannot be a symlink")
        body = _read_bytes(self.path, MAX_JSON)
        if self.size != len(body) or hashlib.sha256(body).hexdigest() != self.sha256:
            raise ValueError("replay snapshot digest/size mismatch")
        return body


def failure_hint(row: dict) -> str:
    """Carry only bounded diagnostic codes across offline replay and partial retries."""
    status = row.get("http_status")
    if type(status) is int:
        if status == 429:
            return "limited"
        if status in (401, 403):
            return "refused"
        if 500 <= status < 600:
            return "service"
    code = row.get("failure_category", row.get("previous_failure"))
    if code in ("timeout", "dns", "connection", "tls", "incomplete_response", "service",
                "limited", "refused", "provider_paused", "not_sent", "other"):
        return code
    return "not_sent" if row.get("status") == "interrupted" else "other"


def _response_index(directory: Path, plan: dict, *,
                    expected_index_hash: str | None = None,
                    hints: dict[str, str] | None = None) -> tuple[dict[str, _Snapshot], set[str]]:
    """Check all files before doing any work, retaining just their metadata."""
    if directory.is_symlink():
        raise ValueError("replay directory cannot be a symlink")
    old_plan = _read_json(directory / "plan.json")
    _check_plan_shape(old_plan)
    if old_plan != plan:
        raise ValueError("replay requires exactly the original plan and budgets")
    index = _read_json(directory / "responses.json", expected_hash=expected_index_hash)
    if not isinstance(index, list) or len(index) > 500:
        raise ValueError("invalid replay index")
    snapshots, failures, seen = {}, set(), set()
    for row in index:
        if not isinstance(row, dict) or not _safe_endpoint(row.get("url", "")):
            raise ValueError("invalid replay endpoint")
        url = row["url"]
        if url in seen:
            raise ValueError("duplicate replay URL")
        seen.add(url)
        if row.get("status") in ("failed", "interrupted"):
            failures.add(url)
            if hints is not None:
                hints[url] = failure_hint(row)
            continue
        if row.get("status") == "unavailable":
            continue
        if row.get("status") != "received":
            raise ValueError("invalid replay status")
        filename = row.get("file", "")
        match = re.fullmatch(r"response_(\d{4})\.json", filename) if isinstance(filename, str) else None
        if not match:
            raise ValueError("invalid replay snapshot path")
        if "request_id" in row and (type(row["request_id"]) is not int or row["request_id"] != int(match[1])):
            raise ValueError("replay request and snapshot numbers differ")
        path = directory / filename
        size = row["bytes"] if "bytes" in row else path.stat().st_size
        if type(size) is not int:
            raise ValueError("replay snapshot digest/size mismatch")
        snapshot = _Snapshot(path, size, row.get("sha256", ""))
        snapshot.read()
        snapshots[url] = snapshot
    return snapshots, failures


class CandidateGroups:
    """Unify overlapping stable identifiers before deciding which records must be held."""

    def __init__(self):
        self.candidates: list[dict] = []
        self._by_identifier: dict[str, dict] = {}
        self.identity_redirects: dict[str, str] = {}

    def register(self, ids: list[str], observation: dict) -> tuple[str, bool]:
        owners = {self._by_identifier[key]["candidate_id"] for key in ids if key in self._by_identifier}
        if not owners:
            candidate = {"candidate_id": ids[0], "identifiers": ids.copy(), "observations": [observation],
                         "status": "unreviewed", "approval": None, "conflicts": {}}
            self.candidates.append(candidate)
            for key in ids:
                self._by_identifier[key] = candidate
            return candidate["candidate_id"], True
        if len(owners) == 1:
            candidate = self._by_identifier[next(iter(owners))]
        else:
            # Only a bridge between existing identities needs the original encounter order.
            candidate, *duplicates = (c for c in self.candidates if c["candidate_id"] in owners)
            for duplicate in duplicates:
                self.identity_redirects[duplicate["candidate_id"]] = candidate["candidate_id"]
                for key in duplicate["identifiers"]:
                    self._by_identifier[key] = candidate
                # Indexed candidates cannot share an identifier before this merge.
                candidate["identifiers"] = candidate["identifiers"] + duplicate["identifiers"]
                candidate["observations"].extend(duplicate["observations"])
                self.candidates.remove(duplicate)
        for key in ids:
            if key not in self._by_identifier:
                candidate["identifiers"].append(key)
                self._by_identifier[key] = candidate
        candidate["observations"].append(observation)
        return candidate["candidate_id"], False

    def finalize(self) -> None:
        # Conflicts describe the final groups, not intermediate identities.
        self._by_identifier.clear()
        for candidate in self.candidates:
            observations = candidate["observations"]
            if len(observations) == 1:
                continue
            for field in ("title", "pubYear", "year", "doi", "DOI", "source", "id"):
                vals = []
                for obs in observations:
                    value = obs["payload"].get(field)
                    if value is not None and value not in vals:
                        vals.append(value)
                if len(vals) > 1 and not (field == "title" and _title_representation_variants(observations)):
                    candidate["conflicts"][field] = vals


class Discovery:
    def __init__(self, plan: dict, out_dir: Path | None, *, client: Any | None = None,
                 replay_dir: Path | None = None, retry_failed_dir: Path | None = None,
                 preserve_failures: bool = False, expected_index_hash: str | None = None) -> None:
        if out_dir is None and (client is not None or replay_dir is None):
            raise ValueError("in-memory inspection requires an offline replay")
        self.replay_dir = replay_dir
        self.plan, self.out_dir, self.client = validate_plan(plan), out_dir, client
        self._health = ServiceHealth()
        self.budgets = Budgets(**plan["budgets"])
        self.requests: list[dict] = []
        self.coverage: list[dict] = []
        self.errors: list[dict] = []
        self.truncations: list[dict] = []
        self.groups = CandidateGroups()
        self.candidates = self.groups.candidates
        self.unresolved: list[dict] = []
        self.edges: list[dict] = []
        self.identity_redirects = self.groups.identity_redirects
        self.observations = self.pages = 0
        self.page_attempts = 0
        self._coverage_index: dict[str, dict] = {}
        self._page_states: dict[str, dict] = {}
        self._task_results: dict[str, list] = {}
        self.seed_routes: list[dict] = []
        self.replay: dict[str, _Snapshot] | None = None
        self.retry_urls: set[str] = set()
        self.replay_failures: set[str] = set()
        self.failure_hints: dict[str, str] = {}
        if replay_dir is not None and retry_failed_dir is not None:
            raise ValueError("replay and retry are mutually exclusive")
        if preserve_failures and (replay_dir is None or client is not None):
            raise ValueError("only offline replays can preserve prior transfer failures")
        saved = replay_dir or retry_failed_dir
        if saved is None and expected_index_hash is not None:
            raise ValueError("a reviewed index requires a replay or retry directory")
        if saved is not None:
            self.replay, failures = _response_index(saved, plan, hints=self.failure_hints,
                                                   expected_index_hash=expected_index_hash)
            if retry_failed_dir is not None:
                self.retry_urls = failures
            elif preserve_failures:
                self.replay_failures = failures

    def continuation_pauses(self) -> dict[str, int]:
        """Only replayed transfer gaps or a discarded, unstable later page can be isolated."""
        pauses = self.plan.get("paused_sources", {}).copy()
        for error in self.errors:
            rid = error.get("request_id")
            if type(rid) is not int or not 1 <= rid <= len(self.requests):
                raise ValueError("unrecognized keyword replay failure")
            request = self.requests[rid - 1]
            route = request["route"]
            provider, page = route["provider"], route["page"]
            if error["error_type"] == "RequestNotSent" and request["url"] in self.replay_failures:
                pass
            elif error.get("reason") == "malformed_or_repeated_page" and request["status"] == "received":
                audit = self._coverage_index.get(self._route_key(error["route"]), {})
                if (page <= 1 or audit.get("pages_validated") != page - 1 or audit.get("page_issue")
                        not in {"total_changed", "prior_missing", "prior_changed", "repeated_id"}):
                    raise ValueError("cannot isolate a malformed keyword response")
            else:
                raise ValueError("unexpected keyword replay failure")
            if pauses.setdefault(provider, page) != page:
                raise ValueError("inconsistent provider pause")
        return pauses

    def next_keyword_urls(self, *, keep_failures: bool = False) -> dict[str, dict]:
        """Derive one round of endpoints from validated pages, never saved report text."""
        gaps = self.replay_failures if keep_failures else set()
        pauses = self.continuation_pauses()
        if (self.out_dir is not None or self.replay is None or not self.requests
                or self.plan["topic"].get("domain") != "keywords"
                or (self.errors and not keep_failures)
                or any(r["status"] != ("interrupted" if r["url"] in gaps else "received") for r in self.requests)
                or set(self.replay) | gaps != {r["url"] for r in self.requests}):
            raise ValueError("a complete offline keyword replay is required")
        next_urls = {}
        for row in self.coverage:
            route = row["route"]
            if route.get("route_class") != "user_keyword":
                raise ValueError("only literal keyword queries can be extended")
            if route["provider"] in pauses or row["status"] in ("zero_hit", "api_reported_end"):
                continue
            state = self._page_states[self._route_key(route)]
            if row["status"] != "budget_truncated" or state["done"]:
                raise ValueError("cannot continue an incomplete route")
            size = self.budgets.page_size
            if route["provider"] == "europepmc":
                if not valid_public_cursor(state["cursor"]):
                    raise ValueError("invalid continuation cursor")
                url = epmc_search_url(route["query"], size, state["cursor"])
            elif route["provider"] in _INDEXES:
                url = _INDEXES[route["provider"]].url(route["query"], size, state["page"])
            elif route["provider"] == "crossref" and state["ranked"]:
                url = ranked_crossref_url(route["query"], size + state["offset"],
                                          journal_only="crossref_filter" in self.plan,
                                          publishers=route.get("publisher_extra", False))
            else:
                raise ValueError("unsupported keyword pagination protocol")
            if url in self.replay or url in next_urls:
                raise ValueError("repeated continuation")
            next_urls[url] = {**route, "page": state["page"]}
        return next_urls

    def _supplement_from(self, earlier: Discovery) -> None:
        """Reuse existing first pages and failures. Only additional endpoints may use the network."""
        if (earlier.out_dir is not None or earlier.client is not None or earlier.replay is None
                or earlier.plan["topic"].get("domain") != "keywords" or self.plan["topic"].get("domain") != "keywords"):
            raise ValueError("only saved public keyword searches can be supplemented")
        initial, combined = _supplement_routes(earlier.plan, self.plan)
        if ([r["url"] for r in earlier.requests] != list(initial)
                or set(earlier.replay) | earlier.replay_failures != set(initial)):
            raise ValueError("incomplete prior keyword snapshot")
        self.replay = earlier.replay
        self.replay_failures = set(earlier.replay_failures)
        self.failure_hints = earlier.failure_hints.copy()
        self.retry_urls = set(combined) - set(initial)

    def _continue_from(self, previous: Discovery) -> None:
        pauses = previous.continuation_pauses()
        urls = previous.next_keyword_urls(keep_failures=bool(pauses))
        size = previous.budgets.page_size
        n = len(previous.requests) + len(urls)
        limits = dict(requests=n, pages=n, records=n * size, depth=0, page_size=size)
        expected = {**previous.plan, "budgets": limits}
        if pauses:
            expected["paused_sources"] = pauses
        for route in urls.values():
            if route["provider"] == "crossref":
                expected.setdefault("crossref_window_from", route["page"])
        if not urls or self.plan != expected:
            raise ValueError("continuation must match the previous protocol and add one round only")
        self.replay = previous.replay
        self.replay_failures = previous.replay_failures.copy()
        self.failure_hints = previous.failure_hints.copy()
        self.retry_urls = set(urls)

    @classmethod
    def inspect_sources(cls, capture: Path, plan: dict, earlier: dict) -> dict:
        """Recover the prior first pages even when new providers interleave them."""
        runner = cls(plan, None, replay_dir=capture, preserve_failures=True)
        earlier = validate_plan(earlier)
        initial, _ = _supplement_routes(earlier, plan)
        if (earlier["topic"] != plan["topic"]
                or not initial.keys() <= (runner.replay.keys() | runner.replay_failures)):
            raise ValueError("previous search inputs differ or are incomplete")
        runner.plan, runner.budgets = earlier, Budgets(**earlier["budgets"])
        report = runner.run()
        if [r["url"] for r in runner.requests] != list(initial):
            raise ValueError("previous keyword routes are incomplete")
        return report

    @classmethod
    def inspect_prefix(cls, capture: Path, plan: dict, earlier: dict) -> dict:
        """Re-run an earlier keyword round from the current, verified snapshots in memory."""
        runner = cls(plan, None, replay_dir=capture, preserve_failures=bool(plan.get("paused_sources")))
        earlier = validate_plan(earlier)
        limits = Budgets(**earlier["budgets"])
        expected = {**plan, "budgets": earlier["budgets"]}
        if "crossref_window_from" not in earlier:
            expected.pop("crossref_window_from", None)
        if (earlier != expected or earlier["topic"].get("domain") != "keywords" or limits.depth
                or limits.page_size != runner.budgets.page_size or limits.pages != limits.requests
                or limits.requests >= runner.budgets.requests or limits.records != limits.pages * limits.page_size):
            raise ValueError("invalid earlier keyword round")
        runner.plan, runner.budgets = earlier, limits
        report = runner.run()
        if len(runner.requests) != limits.requests or runner.continuation_pauses() != earlier.get("paused_sources", {}):
            raise ValueError("previous keyword pages are incomplete")
        return report

    def _stop(self, reason: str, route: dict) -> None:
        self.truncations.append({"reason": reason, "route": route})
        audit_route = {key: value for key, value in route.items() if key != "page"}
        audit = self._coverage_for(audit_route)
        audit["status"] = "budget_truncated"
        audit["reason"] = reason
        raise BudgetStop(reason)

    @staticmethod
    def _route_key(route: dict) -> str:
        return json.dumps(route, sort_keys=True, ensure_ascii=False, separators=(",", ":"))

    @staticmethod
    def _coverage_priority(route: dict) -> tuple[int, str]:
        route_class = route.get("route_class")
        if route_class in {"user_alias", "user_keyword"}:
            return 1, route_class
        if route_class == "source_baseline":
            return 3, "source_baseline"
        if route_class == "topic_terms":
            return 4, "topic_terms"
        if route.get("kind") == "seed" or "seed" in route:
            return 2, "seed_routes"
        return 5, "discovered_neighbor_routes"

    def _coverage_for(self, route: dict) -> dict:
        key = self._route_key(route)
        if key not in self._coverage_index:
            priority_order, priority = self._coverage_priority(route)
            row = {"route": dict(route), "status": "unattempted", "page_attempts": 0,
                   "pages_validated": 0, "reported_total": None, "returned": 0,
                   "pages": [], "reason": None, "priority_order": priority_order,
                   "priority": priority}
            if route.get("route_class") in {"user_keyword", "user_alias"}:
                term = route["query"]
                if route["provider"] == "europepmc":
                    term = epmc_term(term)
                row["term_matches"] = _empty_term_matches(term)
            if route.get("provider") == "crossref" and route.get("kind") == "query":
                row["crossref_types"] = {}
            self._coverage_index[key] = row
            self.coverage.append(row)
        return self._coverage_index[key]

    def _fail_coverage(self, route: dict, reason: str, *, recovery: str | None = None) -> None:
        audit = self._coverage_for(route)
        audit["status"] = "partial" if audit["pages_validated"] else "failed"
        audit["reason"] = reason
        if recovery:
            audit["recovery"] = recovery

    def _record_execution_error(self, route: dict, error: Exception, previous_errors: int) -> None:
        if len(self.errors) > previous_errors:
            return
        audit = self._coverage_for(route)
        reason = audit["reason"]
        if reason is None or reason == "more_pages_available":
            reason = "route_execution_failure"
            self._fail_coverage(route, reason)
        self.errors.append({"route": route, "error_type": type(error).__name__, "reason": reason})

    @staticmethod
    def _interleave(lanes: list[list[dict]]) -> list[dict]:
        """Take one route from each priority lane per round, preserving lane order."""
        positions = [0] * len(lanes)
        result = []
        while True:
            advanced = False
            for index, lane in enumerate(lanes):
                if positions[index] < len(lane):
                    result.append(lane[positions[index]])
                    positions[index] += 1
                    advanced = True
            if not advanced:
                return result

    def _get(self, url: str, route: dict, *, page: int | None = None) -> tuple[dict, int]:
        if len(self.requests) >= self.budgets.requests:
            self._stop("request_budget", route)
        if not _safe_endpoint(url):
            raise ValueError("endpoint is not a fixed trusted API")
        number = len(self.requests) + 1
        request_route = route if page is None else {**route, "page": page}
        entry = {"request_id": number, "url": url, "route": request_route, "status": "unavailable",
                 "origin": "missing"}
        self.requests.append(entry)
        try:
            if self.replay is not None and url in self.replay:
                entry["origin"] = "snapshot"
                body = self.replay[url].read()
            elif url in self.replay_failures:
                # Preserve retry eligibility only for explicitly logged transfer failures.
                # A missing, malformed or unplanned page cannot create a new retry.
                raise RequestNotSent()
            elif self.client is not None and (self.replay is None or url in self.retry_urls):
                # Only a URL independently regenerated by the validated protocol
                # can be sent, and each recorded failure gets at most one retry.
                self.retry_urls.discard(url)
                host = urlsplit(url).netloc
                if host in self._health.paused:
                    raise RequestNotSent("provider_paused")
                entry.update(origin="network", status="failed")
                response = self.client.request(url, max_bytes=MAX_JSON, accept="application/json")
                if response.status != 200:
                    raise NetworkError("unexpected API status", status=response.status,
                                       category="incomplete_response" if response.status == 206 else "http")
                reject_access_check(response.body)
                self._health.observe(host)
                body = response.body
            else:
                raise ValueError("requested response absent from replay")
            entry["status"] = "unavailable"
            if len(body) > MAX_JSON:
                raise ValueError("response exceeds 4 MiB")
            name = f"response_{number:04d}.json"
            if self.out_dir is not None:
                with (self.out_dir / name).open("xb") as stream:
                    stream.write(body)
            entry.update(status="received", file=name, sha256=hashlib.sha256(body).hexdigest(), bytes=len(body))
            value = _decode_json(body)
            if not isinstance(value, dict) or registry_failed(value):
                raise ValueError("API response is not a success object")
            return value, number
        except RequestNotSent as exc:
            entry.update(origin="missing", status="interrupted")
            if url in self.failure_hints:
                entry["previous_failure"] = self.failure_hints[url]
            self._fail_coverage(route, "request_or_response_failure", recovery="retry_failed")
            self.errors.append({"request_id": number, "route": request_route,
                                "error_type": "RequestNotSent", "reason": "provider_paused"
                                if str(exc) == "provider_paused" else "request_not_sent"})
            raise
        except KeyboardInterrupt:
            if entry["status"] == "failed":
                entry["status"] = "interrupted"
            raise
        except Exception as exc:
            # No exception text: third-party errors can include tokens or private URLs.
            if entry["status"] == "failed":
                entry["error_type"] = type(exc).__name__
                status = getattr(exc, "status", None)
                if type(status) is int and 100 <= status <= 599:
                    entry["http_status"] = status
                if isinstance(exc, NetworkError):
                    self._health.observe(host, exc)
                    entry["failure_category"] = exc.category
            # Only failed transfers are retried. Received bytes are always replayed,
            # even when decoding them or validating their contents failed.
            if entry["status"] == "failed":
                recovery = "retry_failed"
            elif entry["status"] == "received":
                recovery = "new_search"
            else:
                recovery = "check_snapshot" if entry["origin"] == "missing" else "check_local"
            self._fail_coverage(route, "request_or_response_failure", recovery=recovery)
            self.errors.append({"request_id": number, "route": request_route, "error_type": type(exc).__name__,
                                "reason": "request_or_response_failure",
                                **{k: entry[k] for k in ("failure_category", "http_status") if k in entry}})
            raise

    def _page(self, data: dict, kind: str, offset: int, expected_total: int | None,
              previous_search_rows: list[dict]) -> tuple[list[dict], int, int]:
        total = data.get("hitCount")
        if type(total) is not int or total < 0:
            raise ValueError("missing/noninteger hitCount")
        if expected_total is not None and total != expected_total:
            raise ValueError("hitCount changed during pagination")
        container, field = {"search": ("resultList", "result"),
                            "references": ("referenceList", "reference"),
                            "citations": ("citationList", "citation")}[kind]
        wrapper = data.get(container)
        if registry_page_failed(data, container, field):
            raise ValueError("invalid Europe PMC result status")
        # APIs can omit the list at zero; a declared positive count cannot.
        rows = [] if total == 0 and wrapper is None else wrapper.get(field) if isinstance(wrapper, dict) else None
        if rows is None and total == 0 and wrapper == {}:
            rows = []
        if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
            raise ValueError("invalid result list")
        for row in rows:
            if kind == "search":
                title = row.get("title")
                if not _epmc_id(row.get("source"), row.get("id")) or not isinstance(title, str):
                    raise ValueError("invalid indexed article metadata")
                if not title.strip() and not _untitled_patent(row):
                    raise ValueError("missing indexed article title")
            if kind == "search" or row.get("source") in ("MED", "PMC"):
                check_epmc_ids(row)
        overlap = 0
        if kind == "search" and rows and previous_search_rows and rows[0] in previous_search_rows:
            previous_tail = previous_search_rows[previous_search_rows.index(rows[0]):]
            if len(previous_tail) < len(rows) and rows[:len(previous_tail)] == previous_tail:
                overlap = len(previous_tail)
        remaining = max(0, total - offset)
        expected = min(self.budgets.page_size, remaining)
        # Europe PMC can include a suffix of the old page at the head of the new one.
        # Count new rows toward hitCount and allow the overlap to occupy page slots.
        if len(rows) > self.budgets.page_size or expected not in (len(rows), len(rows) - overlap):
            raise ValueError("page count is inconsistent with hitCount")
        return rows, total, overlap

    def _identity(self, item: dict) -> list[str]:
        result = []
        epmc = _epmc_id(item.get("source"), item.get("id"))
        if epmc:
            result.append(f"epmc:{epmc[0]}:{epmc[1]}")
        doi = _doi(item.get("doi") or item.get("DOI"))
        if doi:
            result.append(f"doi:{doi}")
        return result

    def _canonical(self, candidate_id: str | None) -> str | None:
        while candidate_id in self.identity_redirects:
            candidate_id = self.identity_redirects[candidate_id]
        return candidate_id

    def _add(self, item: dict, route: dict, request_id: int | None) -> tuple[str | None, bool]:
        if self.observations >= self.budgets.records:
            self._stop("record_budget", route)
        self.observations += 1
        ids = self._identity(item)
        observation = {"payload": item, "route": route, "request_id": request_id}
        if route.get("route_class") == "user_keyword":
            # Candidate merging changes encounter order. Keep the provider's original
            # position so a duplicate in a second search need not use a reading slot.
            observation["query_rank"] = self._coverage_for(route)["term_matches"]["checked"] + 1
        index = route.get("provider")
        if index in ("openaire", "doaj", "dblp") and (reason := item.get(index + "_hold")) and not ids:
            self.unresolved.append({**observation, "reason": index + "_" + reason})
            return None, False
        if route.get("provider") == "europepmc" and route.get("kind") == "query" and _untitled_patent(item):
            self.unresolved.append({**observation, "reason": "europepmc_patent_without_title"})
            return None, False
        if route.get("provider") == "crossref" and route.get("kind") == "query":
            types = self._coverage_for(route)["crossref_types"]
            kind = item.get("type", "unknown")
            types[kind] = types.get(kind, 0) + 1
            if kind == "component" and not item.get("title"):
                # Components (figures, supplementary media) can lack a title.
                # Preserve the raw item, but never manufacture an article title.
                self.unresolved.append({**observation, "reason": "crossref_component_without_title"})
                return None, False
            if _project_grant(item):
                self.unresolved.append({**observation, "reason": "crossref_project_grant"})
                return None, False
        if not ids:
            self.unresolved.append(observation)
            return None, False
        return self.groups.register(ids, observation)

    def _pages(self, kind: str, route: dict, *, query: str | None = None,
               epmc: tuple[str, str] | None = None, one_page: bool = False):
        route_key = self._route_key(route)
        state = self._page_states.setdefault(route_key, {"cursor": "*", "offset": 0, "total": None,
            "page": 1, "done": False, "seen_cursors": set(), "seen_pages": set(),
            "seen_identifiers": set(), "previous_search_rows": []})
        audit = self._coverage_for(route)
        if state["done"]:
            return
        while True:
            if self.pages >= self.budgets.pages:
                self._stop("page_budget", route)
            if len(self.requests) >= self.budgets.requests:
                self._stop("request_budget", route)
            cursor, offset, total, page = state["cursor"], state["offset"], state["total"], state["page"]
            self.page_attempts += 1
            audit["page_attempts"] += 1
            if kind == "search":
                url = epmc_search_url(query, self.budgets.page_size, cursor)
            elif kind in _INDEXES:
                url = _INDEXES[kind].url(query, self.budgets.page_size, page)
            else:
                assert epmc is not None
                url = EPMC + f"/{epmc[0]}/{epmc[1]}/{kind}?" + urlencode(
                    {"format": "json", "pageSize": self.budgets.page_size, "page": page})
            try:
                data, request_id = self._get(url, route, page=page)
            except BudgetStop:
                raise
            except Exception:
                state["done"] = True
                raise
            try:
                if kind in _INDEXES:
                    if kind == "dblp":
                        info, field = {"total": dblp_keyword.total_hits(data)}, "total"
                    else:
                        info, field = {"openalex": (data.get("meta"), "count"),
                                       "openaire": (data.get("header"), "numFound"),
                                       "doaj": (data, "total")}[kind]
                    if (total is not None and isinstance(info, dict) and type(info.get(field)) is int
                            and info[field] >= 0 and info[field] != total):
                        audit["page_issue"] = "total_changed"
                    kwargs = {"term": query} if kind in ("doaj", "dblp") else {}
                    raw_rows, count = _INDEXES[kind].parse_page(data, page, self.budgets.page_size, total, **kwargs)
                    overlap = 0
                else:
                    if total is not None and type(data.get("hitCount")) is int and data["hitCount"] != total:
                        audit["page_issue"] = "total_changed"
                    raw_rows, count, overlap = self._page(data, kind, offset, total, state["previous_search_rows"])
                total = count
                digest = hashlib.sha256(json.dumps(raw_rows, sort_keys=True).encode()).hexdigest()
                if raw_rows and digest in state["seen_pages"]:
                    audit["page_issue"] = "repeated_id"
                    raise ValueError("repeated page payload")
                rows = raw_rows[overlap:]
                page_ids = set()
                for row in rows:
                    ids = self._identity(row)
                    if kind in _INDEXES:
                        if not ids and kind + "_hold" not in row:
                            raise ValueError("invalid indexed DOI")
                        work = row[_INDEX_ID[kind]]
                        if work in page_ids or work in state["seen_identifiers"]:
                            audit["page_issue"] = "repeated_id"
                            raise ValueError("repeated index work")
                        page_ids.add(work)
                    # A source/id identifies an API row; DOI-only bibliography
                    # entries are monitored when an index ID is unavailable.
                    if ids:
                        if ids[0] in state["seen_identifiers"] or ids[0] in page_ids:
                            audit["page_issue"] = "repeated_id"
                            raise ValueError("repeated indexed identity during pagination")
                        page_ids.add(ids[0])
                state["seen_identifiers"].update(page_ids)
                state["seen_pages"].add(digest)
                next_offset = offset + len(rows)
                done = next_offset >= total
                page_entry = {"request_id": request_id, "page": page, "reported_total": total,
                              "returned": len(rows), "offset": offset, "status": "page_validated"}
                if overlap:
                    page_entry["boundary_duplicates_skipped"] = overlap
                if kind == "search":
                    state["previous_search_rows"] = raw_rows
                self.pages += 1
                audit["pages_validated"] += 1
                audit["reported_total"] = total
                audit["returned"] += len(rows)
                audit["pages"].append(page_entry)
                state.update(total=total, offset=next_offset, done=done)
                if done:
                    state["done"] = True
                    audit["status"] = "zero_hit" if total == 0 else "api_reported_end"
                    audit["reason"] = None
                else:
                    audit["status"] = "partial"
                    audit["reason"] = "more_pages_available"
                for item in rows:
                    yield item, request_id
                if done:
                    return
                if kind == "search":
                    nxt = data.get("nextCursorMark")
                    if (not isinstance(nxt, str) or not nxt or len(nxt) > 4096
                            or nxt == cursor or nxt in state["seen_cursors"]):
                        raise ValueError("missing or cyclic pagination cursor")
                    state["seen_cursors"].add(cursor)
                    state["cursor"] = nxt
                elif kind in _INDEXES and page >= _INDEXES[kind].MAX_PAGES:
                    state["done"] = True
                    audit.update(status="budget_truncated", reason=kind + "_page_limit")
                    self.truncations.append({"reason": kind + "_page_limit", "route": route})
                    return
                state["page"] = page + 1
                if one_page:
                    return
            except BudgetStop:
                raise
            except (ValueError, TypeError) as exc:
                self.errors.append({"request_id": request_id, "route": route,
                                    "error_type": type(exc).__name__, "reason": "malformed_or_repeated_page"})
                self._fail_coverage(route, "malformed_or_repeated_page", recovery="new_search")
                state["done"] = True
                raise

    def _crossref(self, doi: str, parent: str, depth: int, seed: dict | None = None) -> list[tuple[dict, str]]:
        route = {"kind": "references", "provider": "crossref", "parent": parent,
                 "seed": seed or {"doi": doi}, "direction": "backward", "depth": depth}
        audit = self._coverage_for(route)
        if self.pages >= self.budgets.pages:
            self._stop("page_budget", route)
        if len(self.requests) >= self.budgets.requests:
            self._stop("request_budget", route)
        self.page_attempts += 1
        audit["page_attempts"] += 1
        data, rid = self._get(CROSSREF + quote(doi, safe=""), route)
        message = data.get("message")
        if (data.get("status") != "ok" or not isinstance(message, dict)
                or registry_page_failed(data, "message", "reference") or _doi(message.get("DOI")) != doi):
            self._fail_coverage(route, "reference_metadata_identity_mismatch")
            raise ValueError("Crossref response identity mismatch")
        rows = message.get("reference")
        if rows is None:
            self.pages += 1
            audit["pages_validated"] += 1
            audit["status"] = "reference_metadata_absent"
            audit["reason"] = "reference_list_not_deposited"
            audit["pages"].append({"request_id": rid, "page": 1, "reported_total": None,
                                   "returned": 0, "offset": 0, "status": "metadata_absent"})
            return []
        if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
            self._fail_coverage(route, "invalid_reference_list")
            raise ValueError("invalid Crossref reference list")
        reported = message.get("reference-count")
        if reported is not None and (type(reported) is not int or reported < len(rows)):
            self._fail_coverage(route, "invalid_reference_count")
            raise ValueError("invalid Crossref reference-count")
        self.pages += 1
        audit["pages_validated"] += 1
        if reported is not None and reported > len(rows):
            self.truncations.append({"reason": "crossref_deposit_subset", "route": route})
            audit["status"] = "partial"
            audit["reason"] = "crossref_deposit_subset"
        else:
            audit["status"] = "api_reported_end"
        audit["reported_total"] = reported
        audit["returned"] = len(rows)
        audit["pages"].append({"request_id": rid, "page": 1, "reported_total": reported,
                               "returned": len(rows), "offset": 0, "status": "page_validated"})
        frontier = []
        for row in rows:
            child, _ = self._add(row, route, rid)
            if child:
                self.edges.append({"from": parent, "to": child, "kind": "references",
                                   "provider": "crossref", "request_id": rid, "depth": depth})
                frontier.append(({"doi": _doi(row.get("DOI"))}, child))
        return frontier

    def _crossref_search_pages(self, query: str, route: dict, *, one_page: bool = False):
        route_key = self._route_key(route)
        state = self._page_states.setdefault(route_key, {"cursor": "*", "offset": 0, "total": None,
            "page": 1, "done": False, "seen_cursors": set(), "seen_dois": set()})
        audit = self._coverage_for(route)
        if state["done"]:
            return
        while True:
            if self.pages >= self.budgets.pages:
                self._stop("page_budget", route)
            if len(self.requests) >= self.budgets.requests:
                self._stop("request_budget", route)
            cursor, offset, total, page = state["cursor"], state["offset"], state["total"], state["page"]
            self.page_attempts += 1
            audit["page_attempts"] += 1
            cursor_url = CROSSREF.rstrip("/") + "?" + urlencode(
                {"query": query, "rows": self.budgets.page_size, "cursor": cursor})
            # Our 5,000-observation cap keeps every offset below Crossref's
            # 10,000 limit. Don't mix score-sorted cursors and offset pages.
            journal_only = "crossref_filter" in self.plan
            publishers = route.get("publisher_extra", False)
            if "ranked" not in state:
                old_cursor = self.replay is not None and (
                    cursor_url in self.replay or cursor_url + "&sort=score&order=desc" in self.replay)
                state["ranked"] = (journal_only or publishers
                                   or (route.get("route_class") == "user_keyword" and not old_cursor))
            ranked = state["ranked"]
            window_from = self.plan.get("crossref_window_from")
            window = window_from is not None and page >= window_from
            if window and (not ranked or page > 3):
                self._stop("page_budget", route)
            request_offset = 0 if window else offset
            requested = self.budgets.page_size + (offset if window else 0)
            if ranked:
                url = ranked_crossref_url(query, requested, request_offset, journal_only=journal_only,
                                          publishers=publishers)
            else:
                url = cursor_url
                # Honor exact pre-sort replay URLs for existing topic protocols.
                if min(self.budgets.pages, self.budgets.requests) == 1 and (self.replay is None or url not in self.replay):
                    url += "&sort=score&order=desc"
            try:
                data, rid = self._get(url, route, page=page)
            except BudgetStop:
                raise
            except Exception:
                state["done"] = True
                raise
            try:
                message = data.get("message")
                if (data.get("status") != "ok" or not isinstance(message, dict)
                        or registry_page_failed(data, "message", "items")):
                    raise ValueError("Crossref search response is not a success message")
                count, rows = message.get("total-results"), message.get("items")
                if (type(count) is not int or count < 0
                        or not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows)
                        or len(rows) != min(requested, max(0, count - request_offset))):
                    raise ValueError("Crossref total/items/page count is invalid")
                if not window and total is not None and total != count:
                    audit["page_issue"] = "total_changed"
                    raise ValueError("Crossref total changed between offsets")
                # Crossref normally echoes query.search-terms. Validate it if present;
                # an omitted optional echo cannot establish a different query.
                echoed = message.get("query")
                if publishers and (not isinstance(echoed, dict) or echoed.get("search-terms") != query
                                   or "start-index" not in echoed):
                    raise ValueError("Crossref publisher search lacks the exact query and offset")
                if echoed is not None:
                    if not isinstance(echoed, dict):
                        raise ValueError("Crossref query echo is invalid")
                    if "search-terms" in echoed and echoed["search-terms"] != query:
                        raise ValueError("Crossref returned another query")
                    if ranked and "start-index" in echoed and (
                            type(echoed["start-index"]) is not int or echoed["start-index"] != request_offset):
                        raise ValueError("Crossref returned another offset")
                page_dois = set()
                signatures = {}
                additions = []
                for row in rows:
                    doi, titles = _doi(row.get("DOI")), row.get("title")
                    if publishers and not _publisher_result(row, doi, self.plan["crossref_publisher_extra"]):
                        raise ValueError("Crossref publisher result lacks the selected registration details")
                    kind = row.get("type", "unknown")
                    if (not isinstance(kind, str) or not re.fullmatch(r"[a-z][a-z0-9-]{0,63}", kind)
                            or (journal_only and kind != "journal-article")):
                        raise ValueError("Crossref work type is invalid or does not match the requested type")
                    no_component_title = kind == "component" and (titles is None or titles == [])
                    valid_titles = (isinstance(titles, list) and titles
                                    and all(isinstance(title, str) and title.strip() for title in titles))
                    if not doi or not (no_component_title or valid_titles or _project_grant(row)
                                       or _original_title_only(row)):
                        raise ValueError("Crossref indexed work metadata is invalid")
                    if doi in page_dois or (not window and doi in state["seen_dois"]):
                        audit["page_issue"] = "repeated_id"
                        raise ValueError("Crossref repeated DOI during a query")
                    page_dois.add(doi)
                    if window_from is not None:
                        signatures[doi] = _ranked_item_signature(row)
                    if window and doi in state["seen_dois"]:
                        if state["signatures"][doi] != signatures[doi]:
                            audit["page_issue"] = "prior_changed"
                            raise ValueError("Crossref previous work changed")
                    else:
                        additions.append(row)
                window_details = {}
                if window:
                    # Offset pages retrieved hours apart may skip or duplicate works.
                    # Count only the difference against a validated, complete wider set.
                    if not state["seen_dois"].issubset(page_dois):
                        audit["page_issue"] = "prior_missing"
                        raise ValueError("Crossref window omits a previous work")
                    window_details = {"request_offset": request_offset, "requested": requested,
                                      "response_rows": len(rows), "verified_previous": offset,
                                      "previous_total": total}
                    rows = additions
                if window_from is not None:
                    state.setdefault("signatures", {}).update(signatures)
                state["seen_dois"].update(page_dois)
                total = count
                next_offset = offset + len(rows)
                done = next_offset >= total
                page_entry = {"request_id": rid, "page": page, "reported_total": total,
                              "returned": len(rows), "offset": offset, "status": "page_validated",
                              **window_details}
                self.pages += 1
                audit["pages_validated"] += 1
                audit["reported_total"] = total
                audit["returned"] += len(rows)
                audit["pages"].append(page_entry)
                state.update(total=total, offset=next_offset, done=done)
                if done:
                    state["done"] = True
                    audit["status"] = "zero_hit" if total == 0 else "api_reported_end"
                    audit["reason"] = None
                else:
                    audit["status"] = "partial"
                    audit["reason"] = "more_pages_available"
                for row in rows:
                    yield row, rid
                if done:
                    return
                if not ranked:
                    nxt = message.get("next-cursor")
                    if (not isinstance(nxt, str) or not nxt or len(nxt) > 4096
                            or nxt == cursor or nxt in state["seen_cursors"]):
                        raise ValueError("Crossref missing or cyclic cursor")
                    state["seen_cursors"].add(cursor)
                    state["cursor"] = nxt
                state["page"] = page + 1
                if one_page:
                    return
            except BudgetStop:
                raise
            except (ValueError, TypeError) as exc:
                self.errors.append({"request_id": rid, "route": route, "error_type": type(exc).__name__,
                                    "reason": "malformed_or_repeated_page"})
                self._fail_coverage(route, "malformed_or_repeated_page", recovery="new_search")
                state["done"] = True
                raise

    def _run_task_page(self, task: dict) -> None:
        route, action = task["route"], task["action"]
        key = self._route_key(route)
        term_matches = self._coverage_for(route).get("term_matches")
        previous_errors = len(self.errors)
        try:
            if task.get("provider") == "crossref":
                stream = self._crossref_search_pages(task["query"], route, one_page=True)
            elif task.get("provider") in _INDEXES:
                stream = self._pages(task["provider"], route, query=task["query"], one_page=True)
            elif action in {"query", "resolve"}:
                query = task["query"]
                if action == "resolve":
                    query = f'DOI:"{task["doi"]}"'
                stream = self._pages("search", route, query=query, one_page=True)
            else:
                stream = self._pages(task["kind"], route, epmc=task["epmc"], one_page=True)
            for item, request_id in stream:
                if action == "resolve":
                    if _doi(item.get("doi")) != task["doi"]:
                        self.errors.append({"route": route, "error_type": "ValueError",
                                            "reason": "doi_resolution_identity_mismatch"})
                        self._fail_coverage(route, "doi_resolution_identity_mismatch")
                        self._page_states[key]["done"] = True
                        continue
                    self._add(item, route, request_id)
                    ident = _epmc_id(item.get("source"), item.get("id"))
                    if ident:
                        result = {"epmc": ident, "parent": task["parent"], "depth": task["depth"]}
                        if result not in self._task_results.setdefault(key, []):
                            self._task_results[key].append(result)
                elif action == "citation":
                    child, _ = self._add(item, route, request_id)
                    if not child:
                        continue
                    kind = task["kind"]
                    parent = self._canonical(task["parent"])
                    self.edges.append({"from": parent if kind == "references" else child,
                        "to": child if kind == "references" else parent, "kind": "references",
                        "discovery_direction": kind, "provider": "europepmc", "request_id": request_id,
                        "depth": task["depth"]})
                    ident = _epmc_id(item.get("source"), item.get("id"))
                    child_seed = ({"source": ident[0], "id": ident[1]} if ident
                                  else {"doi": _doi(item.get("doi"))})
                    result = {"seed": child_seed, "parent": child, "depth": task["depth"]}
                    if result not in self._task_results.setdefault(key, []):
                        self._task_results[key].append(result)
                else:
                    self._add(item, route, request_id)
                    if term_matches is not None:
                        _count_term_match(term_matches, item)
            # A later retry may recover a paused page and unlock another URL.
            # Keep the exact original round order. Never spend another provider's slot on that URL.
            limit = self.plan.get("paused_sources", {}).get(route.get("provider"))
            audit = self._coverage_for(route)
            if limit and audit["page_attempts"] >= limit and audit["reason"] == "more_pages_available":
                self._page_states[key]["done"] = True
                audit.update(status="budget_truncated", reason="provider_page_limit")
                self.truncations.append({"reason": "provider_page_limit", "route": route})
        except BudgetStop:
            raise
        except Exception as exc:
            # The adapter already records failures tied to a specific request.
            # Only add a generic error for a failure during observation handling.
            self._record_execution_error(route, exc, previous_errors)
            self._page_states.setdefault(key, {})["done"] = True

    def _run_scheduled(self, tasks: list[dict], *, first_round_only: bool = False,
                       reserve_pages: int = 0) -> bool:
        """Give every route one page before fairly sharing continuation pages.

        ``first_round_only`` lets the caller introduce newly discovered seed
        routes before any keyword route receives its second page.
        """
        unique: list[dict] = []
        seen = set()
        for task in tasks:
            key = self._route_key(task["route"])
            self._coverage_for(task["route"])
            if key not in seen:
                seen.add(key)
                unique.append(task)
        for task in unique:
            key = self._route_key(task["route"])
            if key in self._page_states:
                continue
            if (first_round_only and reserve_pages
                    and (self.pages >= self.budgets.pages - reserve_pages
                         or len(self.requests) >= self.budgets.requests - reserve_pages)):
                # Keep a deterministic slice of the budget for seed fallback
                # or newly unlocked citations; these routes will rejoin the
                # same round-robin below.
                return False
            try:
                self._run_task_page(task)
            except BudgetStop:
                return True
        if first_round_only:
            return False
        while True:
            active = [task for task in unique
                      if not self._page_states.get(self._route_key(task["route"]), {}).get("done", False)]
            if not active:
                return False
            for task in active:
                if self.pages >= self.budgets.pages:
                    try:
                        self._stop("page_budget", task["route"])
                    except BudgetStop:
                        return True
                try:
                    self._run_task_page(task)
                except BudgetStop:
                    return True

    def run(self) -> dict:
        stopped = False
        seed_by_key: dict[str, dict] = {}
        seed_task_rows: dict[str, dict] = {}
        user_alias_tasks: list[dict] = []
        seed_tasks: list[dict] = []
        source_tasks: list[dict] = []
        term_tasks: list[dict] = []

        def citation_task(seed: dict, parent: str, depth: int, epmc: tuple[str, str], kind: str,
                          route: dict | None = None) -> dict:
            direction = "backward" if kind == "references" else "forward"
            route = route or {"kind": kind, "provider": "europepmc", "seed": seed,
                              "direction": direction, "depth": depth}
            return {"action": "citation", "provider": "europepmc", "route": route,
                    "kind": kind, "epmc": epmc, "parent": parent, "depth": depth}

        def audit_seed(seed: dict, parent: str) -> dict:
            resolve_route = None
            if "doi" in seed:
                resolve_route = {"kind": "resolve_doi", "provider": "europepmc", "seed": seed,
                                 "doi": seed["doi"]}
            backward_route = {"kind": "references", "provider": "europepmc", "seed": seed,
                              "direction": "backward", "depth": 1}
            forward_route = {"kind": "citations", "provider": "europepmc", "seed": seed,
                             "direction": "forward", "depth": 1}
            row = {"seed": seed, "registration": {"status": "pending"},
                   "doi_resolution": {"status": "not_required" if resolve_route is None else "unattempted",
                                      "route": resolve_route},
                   "backward_citations": {"status": "unattempted", "route": backward_route},
                   "forward_citations": {"status": "unattempted", "route": forward_route}}
            self.seed_routes.append(row)
            if resolve_route is not None:
                self._coverage_for(resolve_route)
            self._coverage_for(backward_route)
            self._coverage_for(forward_route)
            seed_task_rows[self._route_key(seed)] = row
            return row

        # Pre-register every seed's independent audit routes before any record or
        # network budget can stop work; then add seed observations before searches.
        for seed in self.plan["seeds"]:
            audit_seed(seed, "")
        for seed in self.plan["seeds"]:
            registration_route = {"kind": "seed"}
            self._coverage_for(registration_route)
            seed_row = seed_task_rows[self._route_key(seed)]
            try:
                parent, _ = self._add(seed, registration_route, None)
            except BudgetStop:
                stopped = True
                self._coverage_for(registration_route).update(status="budget_truncated", reason="record_budget")
                break
            seed_row["registration"] = {"status": "registered"}
            seed_by_key[self._route_key(seed)] = {"seed": seed, "parent": parent or "", "depth": 0}
            epmc = _epmc_id(seed.get("source"), seed.get("id"))
            if epmc and self.budgets.depth == 0:
                for field in ("backward_citations", "forward_citations"):
                    self._coverage_for(seed_row[field]["route"]).update(
                        status="budget_truncated", reason="depth_budget")
            elif epmc:
                for kind, field in (("references", "backward_citations"), ("citations", "forward_citations")):
                    route = seed_row[field]["route"]
                    seed_tasks.append(citation_task(seed, parent or "", 1, epmc, kind, route))
            else:
                route = seed_row["doi_resolution"]["route"]
                seed_tasks.append({"action": "resolve", "provider": "europepmc", "route": route,
                    "query": f'DOI:"{seed["doi"]}"', "doi": seed["doi"], "parent": parent or "", "depth": 0})

        sources = self.plan["sources"]
        keywords = self.plan["topic"].get("domain") == "keywords"
        direct_terms = self.plan["topic"]["terms"] if keywords else self.plan["aliases"]
        route_class = "user_keyword" if keywords else "user_alias"
        for alias in direct_terms:
            if "europepmc" in sources:
                query = epmc_keyword(alias)
                user_alias_tasks.append({"action": "query", "provider": "europepmc", "query": query,
                    "route": {"kind": "query", "provider": "europepmc", "query": query,
                             "route_class": route_class}})
            if "crossref" in sources and alias in self.plan["crossref_queries"]:
                user_alias_tasks.append({"action": "query", "provider": "crossref", "query": alias,
                    "route": {"kind": "query", "provider": "crossref", "query": alias,
                             "route_class": route_class}})
            for provider in _INDEXES:
                if provider in sources:
                    user_alias_tasks.append({"action": "query", "provider": provider, "query": alias,
                        "route": {"kind": "query", "provider": provider, "query": alias,
                                  "route_class": route_class}})
        # Keep the full unfiltered first pass ahead of the optional search for accessible copies.
        if "europepmc_open_extra" in self.plan:
            for query in self.plan["queries"][len(direct_terms):]:
                user_alias_tasks.append({"action": "query", "provider": "europepmc", "query": query,
                    "route": {"kind": "query", "provider": "europepmc", "query": query,
                              "route_class": "user_keyword"}})
        if "crossref_publisher_extra" in self.plan:
            for query in self.plan["crossref_queries"]:
                user_alias_tasks.append({"action": "query", "provider": "crossref", "query": query,
                    "route": {"kind": "query", "provider": "crossref", "query": query,
                              "route_class": "user_keyword", "publisher_extra": True}})
        if not keywords and "europepmc" in sources and self.plan["queries"]:
            query = self.plan["queries"][0]
            source_tasks.append({"action": "query", "provider": "europepmc", "query": query,
                "route": {"kind": "query", "provider": "europepmc", "query": query,
                         "route_class": "source_baseline"}})
            for query in self.plan["queries"][1:]:
                term_tasks.append({"action": "query", "provider": "europepmc", "query": query,
                    "route": {"kind": "query", "provider": "europepmc", "query": query,
                             "route_class": "topic_terms"}})
        if not keywords and "crossref" in sources:
            alias_set = set(self.plan["aliases"])
            for query in self.plan["crossref_queries"]:
                if query not in alias_set:
                    term_tasks.append({"action": "query", "provider": "crossref", "query": query,
                        "route": {"kind": "query", "provider": "crossref", "query": query,
                                 "route_class": "topic_terms"}})

        citation_tasks: list[dict] = []
        discovered: list[dict] = []
        crossref_fallback_done: set[str] = set()

        def crossref_seed_fallback(seed: dict, row: dict, parent: str) -> bool:
            """Use Crossref only after DOI resolution completes without an identity."""
            seed_key = self._route_key(seed)
            if seed_key in crossref_fallback_done:
                return False
            crossref_fallback_done.add(seed_key)
            backward_epmc = row["backward_citations"]["route"]
            forward_epmc = row["forward_citations"]["route"]
            self._coverage_for(backward_epmc).update(status="unavailable", reason="no_europepmc_identity")
            self._coverage_for(forward_epmc).update(
                status="unavailable", reason="crossref_has_no_forward_endpoint")
            crossref_route = {"kind": "references", "provider": "crossref", "parent": parent,
                              "seed": seed, "direction": "backward", "depth": 1}
            row["backward_citations"] = {"route": crossref_route}
            previous_errors = len(self.errors)
            try:
                refs = self._crossref(seed["doi"], parent, 1, seed)
                discovered.extend({"seed": child, "parent": child_id, "depth": 1}
                                  for child, child_id in refs)
            except BudgetStop:
                return True
            except Exception as exc:
                self._record_execution_error(crossref_route, exc, previous_errors)
            return False

        first_pass = self._interleave([user_alias_tasks, seed_tasks, source_tasks, term_tasks])
        for task in first_pass:
            self._coverage_for(task["route"])
        if stopped:
            for task in first_pass:
                audit = self._coverage_for(task["route"])
                audit.update(status="budget_truncated", reason="record_budget")
            for row in self.seed_routes:
                if row["registration"]["status"] == "pending":
                    row["registration"] = {"status": "budget_truncated", "reason": "record_budget"}
                for field in ("doi_resolution", "backward_citations", "forward_citations"):
                    route = row[field].get("route")
                    if route:
                        self._coverage_for(route).update(status="budget_truncated", reason="record_budget")
        else:
            # Spend one fair first page per route, then let explicit DOI seeds
            # add their fallback/citation work before broad-query continuations.
            doi_seeds = (sum("doi" in seed for seed in self.plan["seeds"])
                         if self.budgets.depth > 0 else 0)
            available = min(self.budgets.pages, self.budgets.requests)
            reserve = min(2 * doi_seeds, max(0, available - 1))
            stopped = self._run_scheduled(first_pass, first_round_only=True,
                                          reserve_pages=reserve) or stopped

        # Resolve explicit DOI seeds to Europe PMC before attempting their two
        # citation directions. Crossref is a bounded backward-reference fallback.
        if not stopped:
            for seed in self.plan["seeds"]:
                if "doi" not in seed:
                    continue
                row = seed_task_rows[self._route_key(seed)]
                resolve_route = row["doi_resolution"]["route"]
                resolved = self._task_results.get(self._route_key(resolve_route), [])
                parent = self._canonical(seed_by_key[self._route_key(seed)]["parent"]) or seed_by_key[self._route_key(seed)]["parent"]
                if resolved and self.budgets.depth > 0:
                    for result in resolved:
                        epmc = result["epmc"]
                        for kind, field in (("references", "backward_citations"), ("citations", "forward_citations")):
                            route = row[field]["route"]
                            citation_tasks.append(citation_task(seed, parent, 1, epmc, kind, route))
                elif self.budgets.depth == 0:
                    for field in ("backward_citations", "forward_citations"):
                        route = row[field]["route"]
                        self._coverage_for(route).update(status="budget_truncated", reason="depth_budget")
                else:
                    resolve_state = self._page_states.get(self._route_key(resolve_route))
                    # An unattempted or paginating resolver is not evidence
                    # that Europe PMC lacks an identity; let it finish first.
                    if resolve_state is not None and resolve_state["done"]:
                        stopped = crossref_seed_fallback(seed, row, parent) or stopped
                        if stopped:
                            break
            if not stopped:
                # Existing active keyword/DOI routes and newly unlocked seed
                # citations share the same continuation round-robin.
                scheduled_routes = self._interleave(
                    [user_alias_tasks, citation_tasks, seed_tasks, source_tasks, term_tasks])
                stopped = self._run_scheduled(scheduled_routes)

                # A DOI resolver that was still active during the first
                # round may now have reached a terminal zero-hit/failure
                # state. Only then may its explicit Crossref fallback run.
                if not stopped and self.budgets.depth > 0:
                    for seed in self.plan["seeds"]:
                        if "doi" not in seed:
                            continue
                        row = seed_task_rows[self._route_key(seed)]
                        resolve_route = row["doi_resolution"]["route"]
                        if self._task_results.get(self._route_key(resolve_route)):
                            continue
                        resolve_state = self._page_states.get(self._route_key(resolve_route))
                        if resolve_state is not None and resolve_state["done"]:
                            parent = self._canonical(seed_by_key[self._route_key(seed)]["parent"])
                            stopped = crossref_seed_fallback(seed, row, parent) or stopped
                            if stopped:
                                break

                # A paginated DOI resolver may find its exact identity only on
                # a continuation page. Add its citation routes without
                # allowing those pages to be hidden behind all keyword pages.
                scheduled = {self._route_key(task["route"]) for task in citation_tasks}
                for seed in self.plan["seeds"]:
                    if "doi" not in seed:
                        continue
                    row = seed_task_rows[self._route_key(seed)]
                    resolved = self._task_results.get(self._route_key(row["doi_resolution"]["route"]), [])
                    if not resolved or self.budgets.depth == 0:
                        continue
                    parent = self._canonical(seed_by_key[self._route_key(seed)]["parent"])
                    for result in resolved:
                        for kind, field in (("references", "backward_citations"), ("citations", "forward_citations")):
                            route = row[field]["route"]
                            key = self._route_key(route)
                            if key not in scheduled:
                                citation_tasks.append(citation_task(seed, parent, 1, result["epmc"], kind, route))
                                scheduled.add(key)
                if not stopped and citation_tasks:
                    scheduled_routes = self._interleave(
                        [user_alias_tasks, citation_tasks, seed_tasks, source_tasks, term_tasks])
                    stopped = self._run_scheduled(scheduled_routes)

        for task in [*seed_tasks, *citation_tasks]:
            if task.get("action") == "citation":
                discovered.extend(self._task_results.get(self._route_key(task["route"]), []))

        # Expand newly discovered citation neighbors breadth-first. Every level
        # still gives backward and forward routes a first page before continuations.
        visited = {self._route_key(seed) for seed in self.plan["seeds"]}
        frontier = discovered
        while frontier and not stopped:
            next_frontier: list[dict] = []
            level_tasks: list[dict] = []
            doi_tasks: list[dict] = []
            for node in frontier:
                seed = node["seed"]
                node_key = self._route_key(seed)
                if node_key in visited:
                    continue
                visited.add(node_key)
                depth = node["depth"]
                if depth >= self.budgets.depth:
                    self.truncations.append({"reason": "depth_budget", "route": {"seed": seed, "depth": depth}})
                    continue
                parent = self._canonical(node["parent"]) or node["parent"]
                epmc = _epmc_id(seed.get("source"), seed.get("id"))
                if epmc:
                    for kind in ("references", "citations"):
                        direction = "backward" if kind == "references" else "forward"
                        route = {"kind": kind, "provider": "europepmc", "seed": seed,
                                 "direction": direction, "depth": depth + 1}
                        task = citation_task(seed, parent, depth + 1, epmc, kind, route)
                        level_tasks.append(task)
                else:
                    doi = seed.get("doi", "")
                    route = {"kind": "resolve_doi", "provider": "europepmc", "seed": seed, "doi": doi}
                    task = {"action": "resolve", "provider": "europepmc", "route": route,
                            "query": f'DOI:"{doi}"', "doi": doi, "parent": parent, "depth": depth}
                    doi_tasks.append(task)
            if doi_tasks:
                stopped = self._run_scheduled(self._interleave([doi_tasks]))
                if stopped:
                    break
                for task in doi_tasks:
                    route = task["route"]
                    for result in self._task_results.get(self._route_key(route), []):
                        seed = {"source": result["epmc"][0], "id": result["epmc"][1]}
                        parent = result["parent"]
                        for kind in ("references", "citations"):
                            direction = "backward" if kind == "references" else "forward"
                            cite_route = {"kind": kind, "provider": "europepmc", "seed": seed,
                                          "direction": direction, "depth": task["depth"] + 1}
                            cite_task = citation_task(seed, parent, task["depth"] + 1,
                                                       result["epmc"], kind, cite_route)
                            level_tasks.append(cite_task)
                    if not self._task_results.get(self._route_key(route)):
                        parent = task["parent"]
                        doi = task["doi"]
                        crossref_route = {"kind": "references", "provider": "crossref", "parent": parent,
                                          "seed": task["route"]["seed"], "direction": "backward",
                                          "depth": task["depth"] + 1}
                        previous_errors = len(self.errors)
                        try:
                            refs = self._crossref(doi, parent, task["depth"] + 1,
                                                  task["route"].get("seed"))
                            next_frontier.extend({"seed": child, "parent": child_id,
                                                  "depth": task["depth"] + 1} for child, child_id in refs)
                        except BudgetStop:
                            stopped = True
                            break
                        except Exception as exc:
                            self._record_execution_error(crossref_route, exc, previous_errors)
            if stopped:
                break
            if level_tasks:
                stopped = self._run_scheduled(self._interleave([level_tasks]))
                for task in level_tasks:
                    next_frontier.extend(self._task_results.get(self._route_key(task["route"]), []))
            frontier = next_frontier

        if stopped and self.truncations:
            stop_reason = self.truncations[-1]["reason"]
            for audit in self.coverage:
                if audit["status"] == "unattempted":
                    audit["reason"] = stop_reason
                elif audit["status"] == "partial" and audit["reason"] == "more_pages_available":
                    audit.update(status="budget_truncated", reason=stop_reason)

        # Seed route summaries mirror the route-level audit without conflating
        # DOI lookup, backward references, and forward citations.
        for row in self.seed_routes:
            for field in ("doi_resolution", "backward_citations", "forward_citations"):
                detail = row[field]
                route = detail.get("route")
                if route:
                    coverage = self._coverage_for(route)
                    detail["status"] = coverage["status"]
                    if coverage["reason"] is not None:
                        detail["reason"] = coverage["reason"]
                    else:
                        detail.pop("reason", None)
        self.groups.finalize()
        # Bridge observations can unify two stable IDs while their work is queued.
        # Resolve every graph/provenance parent only after all unions have settled.
        for edge in self.edges:
            edge["from"], edge["to"] = self._canonical(edge["from"]), self._canonical(edge["to"])
        for candidate in self.candidates:
            for observation in candidate["observations"]:
                route = observation["route"]
                if "parent" in route:
                    route["parent"] = self._canonical(route["parent"])
        for row in self.unresolved + self.coverage + self.errors + self.truncations + self.requests:
            if "parent" in row.get("route", {}):
                row["route"]["parent"] = self._canonical(row["route"]["parent"])
        for seed_result in self.seed_routes:
            route = seed_result["backward_citations"].get("route", {})
            if "parent" in route:
                route["parent"] = self._canonical(route["parent"])
        return {"schema_version": 2, "topic_fingerprint": self.plan["topic_fingerprint"],
                "plan_sha256": plan_digest(self.plan),
                "status": "partial" if self.errors or self.truncations else "bounded_retrieval_finished",
                "candidate_status": "unreviewed", "approval": None, "exhaustive_recall": False,
                "counts": {"requests": len(self.requests), "page_attempts": self.page_attempts,
                           "pages": self.pages, "observations": self.observations,
                           "candidates": len(self.candidates), "unresolved": len(self.unresolved), "edges": len(self.edges)},
                "candidates": self.candidates, "unresolved_references": self.unresolved, "edges": self.edges,
                "coverage": self.coverage, "seed_routes": self.seed_routes,
                "errors": self.errors, "truncations": self.truncations,
                "identity_redirects": self.identity_redirects}


def _write_json(path: Path, value: Any, *, compact: bool = False) -> None:
    with path.open("x", encoding="utf-8", newline="\n") as stream:
        layout = {"separators": (",", ":")} if compact else {"indent": 2}
        json.dump(value, stream, ensure_ascii=False, sort_keys=True, allow_nan=False, **layout)
        stream.write("\n")


def execute(plan: dict, out_dir: Path, *, online: bool = False, client: Any | None = None,
            replay_dir: Path | None = None, retry_failed_dir: Path | None = None,
            request_usage: dict[str, int] | None = None, preserve_failures: bool = False,
            extend: Discovery | None = None, supplement: Discovery | None = None,
            retry_only: frozenset[str] | None = None, expected_index_hash: str | None = None) -> dict:
    """Output directory must be absent or empty; create no changes in input areas."""
    if online and replay_dir is not None:
        raise ValueError("online and replay are mutually exclusive")
    if retry_failed_dir is not None and (not online or client is None):
        raise ValueError("retrying failed requests requires explicit online mode and client")
    if extend is not None and supplement is not None:
        raise ValueError("choose either a new page or additional terms")
    if (extend is not None or supplement is not None) and (online is not True or client is None or retry_failed_dir is not None):
        raise ValueError("continuation requires its own explicit online mode and client")
    if out_dir.is_symlink() or any(parent.is_symlink() for parent in out_dir.parents):
        raise ValueError("output path cannot traverse symlinks")
    if out_dir.exists() and (not out_dir.is_dir() or any(out_dir.iterdir())):
        raise ValueError("output directory must be fresh and empty")
    runner = Discovery(plan, out_dir, client=client if online else None, replay_dir=replay_dir,
                       retry_failed_dir=retry_failed_dir, preserve_failures=preserve_failures,
                       expected_index_hash=expected_index_hash)
    if retry_only is not None:
        if not retry_failed_dir or not retry_only or not retry_only <= runner.retry_urls:
            raise ValueError("retry selection must contain only previously failed requests")
        runner.replay_failures = runner.retry_urls - retry_only
        runner.retry_urls.intersection_update(retry_only)
    saved = replay_dir or retry_failed_dir
    if extend is not None:
        runner._continue_from(extend)
        saved = extend.replay_dir
    if supplement is not None:
        runner._supplement_from(supplement)
        saved = supplement.replay_dir
    if saved is not None and out_dir.resolve().is_relative_to(saved.resolve()):
        raise ValueError("replay and retry outputs must be outside the input directory")
    out_dir.mkdir(parents=True, exist_ok=True)
    _write_json(out_dir / "plan.json", plan)
    try:
        if not online and replay_dir is None:
            report = {"schema_version": 2, "status": "offline_plan", "topic_fingerprint": plan["topic_fingerprint"],
                      "network_requests": 0, "candidate_status": "unreviewed", "approval": None,
                      "exhaustive_recall": False}
        else:
            report = runner.run()
    finally:
        # A cancelled retrieval can still replay completed responses without publishing a final report.
        _write_json(out_dir / "responses.json", runner.requests)
        if request_usage is not None:
            origins = Counter(row["origin"] for row in runner.requests)
            request_usage.update({key: origins[key] for key in ("network", "snapshot", "missing")})
    _write_json(out_dir / "discovery.json", report, compact=True)
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Plan or explicitly execute bounded literature recovery; outputs remain unreviewed")
    subject = parser.add_mutually_exclusive_group()
    subject.add_argument("--topic", help="Profile name or JSON file (default: pantothenate)")
    subject.add_argument("--keyword", action="append", help="Search only these literal phrases; repeat for variants")
    subject.add_argument("--from-plan", type=Path,
                         help="Use a saved plan.json unchanged. Offline unless --online is explicit.")
    parser.add_argument("--source", choices=_KEYWORD_SOURCES, action="append",
                        help="repeat for multiple providers, default europepmc. OpenAlex, OpenAIRE, DOAJ and dblp are for literal keywords only")
    parser.add_argument("--crossref-journal-only", action="store_true",
                        help="Limit Crossref text searches to journal articles; citations are unchanged")
    parser.add_argument("--crossref-publisher-extra", action="store_true",
                        help="Also search Crossref DOI prefixes with supported reading routes. Metadata only")
    parser.add_argument("--europepmc-open-extra", action="store_true",
                        help="Also search Europe PMC for open full text after the regular keyword queries")
    parser.add_argument("--alias", action="append", default=[])
    parser.add_argument("--aliases-json", type=Path, help="strict JSON array of literal phrases")
    parser.add_argument("--seeds-json", type=Path, help="array of {source,id} or {doi}")
    parser.add_argument("--out-dir", type=Path, required=True)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--online", action="store_true")
    mode.add_argument("--replay", type=Path, help="replay prior plan and response snapshots without network")
    parser.add_argument("--email", default="", help="API contact passed only in User-Agent")
    parser.add_argument("--retry-failed", type=Path,
                        help="With --online, reuse snapshots and retry only failed/interrupted requests in DIR")
    parser.add_argument("--max-requests", type=int)
    parser.add_argument("--max-pages", type=int)
    parser.add_argument("--max-records", type=int)
    parser.add_argument("--max-depth", type=int)
    parser.add_argument("--page-size", type=int, help="default 100, or 20 when DOAJ is selected (maximum 50)")
    args = parser.parse_args(argv)
    saved = args.replay or args.retry_failed
    limits = {"requests": args.max_requests, "pages": args.max_pages, "records": args.max_records,
              "depth": args.max_depth, "page_size": args.page_size}
    if args.retry_failed and not args.online:
        parser.error("--retry-failed requires --online")
    if args.from_plan and saved:
        parser.error("--from-plan cannot be combined with --replay or --retry-failed")
    overrides = (args.topic is not None or args.keyword or args.alias or args.aliases_json or args.source
                 or args.seeds_json or args.crossref_journal_only or args.europepmc_open_extra
                 or args.crossref_publisher_extra or any(v is not None for v in limits.values()))
    if (saved or args.from_plan) and overrides:
        parser.error("Do not override the terms, sources, seeds or limits of a saved plan.")
    if args.crossref_journal_only and (args.replay or "crossref" not in (args.source or [])):
        parser.error("--crossref-journal-only requires --source crossref and cannot alter a replay")
    if args.keyword and (args.replay or args.alias or args.aliases_json):
        parser.error("--keyword defines an independent search; repeat it without --alias, --aliases-json or --replay")
    if (args.alias or args.aliases_json) and not args.topic and not args.replay:
        print("Aliases extend the default pantothenate topic. Use --keyword for a separate subject.", file=sys.stderr)
    try:
        if args.from_plan:
            plan = validate_plan(_read_json(args.from_plan))
        elif saved:
            # Replay uses the saved protocol exactly, not silently changed defaults.
            plan = _read_json(saved / "plan.json")
        else:
            aliases = validate_aliases(_read_json(args.aliases_json)) if args.aliases_json else []
            seeds = _read_json(args.seeds_json) if args.seeds_json else []
            topic = keyword_topic(args.keyword) if args.keyword else load_discovery_topic(args.topic or "pantothenate")
            if "doaj" in (args.source or []) and args.page_size is None:
                limits["page_size"] = 20
            plan = build_plan(topic, aliases + args.alias, seeds, Budgets(**{k: v for k, v in limits.items() if v is not None}),
                              sources=args.source, crossref_journal_only=args.crossref_journal_only,
                              europepmc_open_extra=args.europepmc_open_extra,
                              crossref_publisher_extra=args.crossref_publisher_extra)
        client = HttpClient(email=args.email, retries=0, allow_redirects=False) if args.online else None
        usage = {}
        report = execute(plan, args.out_dir, online=args.online, client=client, replay_dir=args.replay,
                         retry_failed_dir=args.retry_failed, request_usage=usage)
        summary = {key: report[key] for key in ("status", "candidate_status")}
        if "counts" in report:
            routes = report["coverage"]
            summary.update(mode="replay" if args.replay else "retry_failed" if args.retry_failed else "online",
                           counts=report["counts"], request_usage=usage,
                           coverage=Counter(row["status"] for row in routes),
                           reasons=sorted({row["reason"] for row in routes if row.get("reason")}),
                           errors=len(report["errors"]))
            failures = Counter(e["failure_category"] for e in report["errors"] if "failure_category" in e)
            if failures:
                summary["failure_categories"] = failures
            if recovery := Counter(row["recovery"] for row in routes if "recovery" in row):
                summary["recovery"] = recovery
            if any("term_matches" in row for row in routes):
                summary["term_matches"] = [
                    {"provider": row["route"]["provider"], "status": row["status"], **row["term_matches"],
                     **({"crossref_types": row["crossref_types"]} if "crossref_types" in row else {})}
                    for row in routes if "term_matches" in row]
        print(json.dumps(summary))
        return 2 if report["status"] == "partial" else 0
    except (ValueError, OSError, KeyError, TypeError):
        print("discovery failed: invalid input, replay, or output directory; existing files were not overwritten", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
