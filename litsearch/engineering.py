"""Engineering search planning and report preflight; never scientific approval.

Separate from the microbial screening/review schema. A report cannot acquire
evidence merely by mentioning a topic, finding a DOI, or importing old claims.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import unicodedata
import xml.etree.ElementTree as ET
from collections import Counter
from dataclasses import fields
from datetime import datetime, timezone
from functools import lru_cache
from itertools import chain
from pathlib import Path
from typing import Callable
from urllib.parse import urlencode, urlsplit, urlunsplit
from zipfile import BadZipFile, ZipFile

from .citation_numbers import (BIBLIOGRAPHY_TOKEN, DOI_RE, NUMERIC_GROUPS, REFERENCE_LABEL, URL_RE,
                               bibliography_dois, bibliography_heading, bracket_matches, markdown_citation_mask,
                               markdown_comment_views, markdown_content, rendered_numbers, word_text)
from .claim_checks import ISSUE_TEXT, check_quantities, snapshot_contains_quote
from .core import doi_url, norm_doi, norm_title, title_key
from .jsonio import loads, read_bounded
from .models import Record
from .net import HttpClient, NetworkError
from .outputs import _atomic_write_text, _write_csv
from .quantities import QuantitySignal, classify_quantity_signal, readings
from .source_notices import crossref_links, distinct_links

VERSION = "engineering-preflight-1.1"
KINDS = {"research", "review", "facility", "vendor", "institution", "hazard", "bibliography"}
LEVELS = {"full_text", "official_document", "abstract", "excerpt", "bibliographic", "unconfirmed"}
CONTEXT = ("target_material", "protected_material", "composition", "chemistry", "temperature",
           "duration", "geometry", "metric", "value", "unit", "measurement", "uncertainty", "limitations")
NS = {"w": "http://schemas.openxmlformats.org/wordprocessingml/2006/main"}


def digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def text_digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _snapshot_text(path: Path | None, expected: str | None) -> str | None:
    if path and path.is_file():
        raw = path.read_bytes()
        if hashlib.sha256(raw).hexdigest() == expected:
            return raw.decode("utf-8-sig")
    return None


def _decode_input(raw: bytes, fingerprint: bool) -> tuple[str, str | None]:
    return raw.decode("utf-8-sig"), hashlib.sha256(raw).hexdigest() if fingerprint else None


def read_json(path: Path) -> dict:
    return _json_input(path, fingerprint=False)[0]


def _json_input(path: Path, *, fingerprint: bool) -> tuple[dict, str | None]:
    raw = read_bounded(path, 20 * 1024 * 1024, "JSON input exceeds 20 MB")
    text, file_hash = _decode_input(raw, fingerprint)
    del raw
    data = loads(text)
    if not isinstance(data, dict):
        raise ValueError("JSON root must be an object")
    return data, file_hash


def load_protocol(name: str) -> dict:
    path = Path(name)
    if not path.is_file():
        if not re.fullmatch(r"[a-z][a-z0-9_-]{0,63}", name):
            raise ValueError("invalid protocol name")
        path = Path(__file__).with_name("profiles") / (name + ".json")
    p = read_json(path)
    if type(p.get("schema_version")) is not int or p.get("schema_version") != 1 or p.get("domain") != "engineering":
        raise ValueError("engineering protocol schema_version=1 required")
    if not isinstance(p.get("facets"), list) or not p["facets"]:
        raise ValueError("protocol requires facets")
    ids = set()
    for f in p["facets"]:
        if not isinstance(f, dict) or set(f) != {"id", "label", "terms", "query", "source_kinds"}:
            raise ValueError("invalid facet fields")
        if not isinstance(f["id"], str) or not re.fullmatch(r"[a-z][a-z0-9_-]{0,63}", f["id"]) or f["id"] in ids:
            raise ValueError("invalid or duplicate facet ID")
        ids.add(f["id"])
        for k in ("label", "query"):
            if not isinstance(f[k], str) or not f[k].strip():
                raise ValueError("facet label/query required")
        for k in ("terms", "source_kinds"):
            if not isinstance(f[k], list) or not f[k] or any(not isinstance(x, str) or not x for x in f[k]):
                raise ValueError("invalid facet vocabulary")
        if not set(f["source_kinds"]) <= KINDS:
            raise ValueError("unknown source kind")
    return p


def canonical_url(url: str) -> str:
    parts = urlsplit(url.rstrip(".,;。；"))
    # Keep query parameters: release versions and J-GLOBAL identities may live
    # there. Never merge two catalogs solely by a vendor/domain name.
    return urlunsplit((parts.scheme.casefold(), parts.netloc.casefold(), parts.path.rstrip("/"), parts.query, ""))


def load_catalog(path: Path) -> list[dict]:
    return _catalog_sources(read_json(path))


def _catalog_sources(data: dict) -> list[dict]:
    if (type(data.get("schema_version")) is not int or data.get("schema_version") != 1
            or not isinstance(data.get("sources"), list)):
        raise ValueError("catalog schema_version=1 with sources required")
    seen = set()
    for s in data["sources"]:
        if (not isinstance(s, dict) or not isinstance(s.get("id"), str) or not s["id"]
                or s["id"] in seen or s.get("kind") not in KINDS or s.get("access_level") not in LEVELS):
            raise ValueError("invalid source ID/kind/access level")
        seen.add(s["id"])
        for k in ("citation", "journal", "doi", "audit_note"):
            if not isinstance(s.get(k, ""), str):
                raise ValueError("invalid source metadata")
        if not isinstance(s.get("urls"), list) or not s["urls"] or any(
                not isinstance(u, str) or urlsplit(u).scheme not in {"https", "http"} or not urlsplit(u).netloc
                for u in s["urls"]):
            raise ValueError("source URL list required")
        if s.get("doi") and not norm_doi(s["doi"]):
            raise ValueError("invalid catalog DOI")
        if (not isinstance(s.get("journal_aliases", []), list)
                or any(not isinstance(x, str) or not x.strip() for x in s.get("journal_aliases", []))):
            raise ValueError("invalid journal alias list")
    return data["sources"]


def document_paragraphs(path: Path) -> list[str]:
    return _document_input(path, fingerprint=False)[0]


def _docx_input(path: Path, fingerprint: bool) -> tuple[bytes, str | None]:
    """Hash and extract from the same open file, including on concurrent replacement."""
    with path.open("rb") as handle:
        def checksum() -> str:
            handle.seek(0)
            value = hashlib.sha256()
            for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                value.update(chunk)
            return value.hexdigest()

        initial = checksum() if fingerprint else None
        try:
            with ZipFile(handle) as archive:
                if archive.namelist().count("word/document.xml") != 1:
                    raise ValueError("Expected exactly one DOCX main document")
                info = archive.getinfo("word/document.xml")
                if info.file_size > 30 * 1024 * 1024:
                    raise ValueError("DOCX XML exceeds 30 MB")
                xml = archive.read(info)
        except BadZipFile as exc:
            raise ValueError("Invalid DOCX archive") from exc
        if initial and initial != checksum():
            raise ValueError("DOCX changed while being read")
        if b"<!DOCTYPE" in xml:
            raise ValueError("DOCX XML must not contain a DTD")
        return xml, initial


def _document_input(path: Path, *, fingerprint: bool,
                    inspect_word: Callable[[bytes, ET.Element], None] | None = None) -> tuple[list[str], str | None]:
    if path.suffix.lower() == ".docx":
        xml, file_hash = _docx_input(path, fingerprint)
        try:
            root = ET.fromstring(xml)
        except ET.ParseError as exc:
            raise ValueError("Invalid DOCX XML") from exc
        if inspect_word:
            inspect_word(xml, root)
        return [word_text(p) for p in root.findall(".//w:body//w:p", NS)], file_hash
    if path.suffix.lower() not in {".md", ".txt"}:
        raise ValueError("document must be DOCX/Markdown/plain text")
    text, file_hash = _decode_input(path.read_bytes(), fingerprint)
    return text.splitlines(), file_hash


def split_document(
        paragraphs: list[str], *,
        inspect_reference: Callable[[str, int, int, str, int], None] | None = None,
) -> tuple[list[str], dict[str, str], list[str]]:
    """Report the label, paragraph, line offset, text and label end before joining reference lines.

    Offsets use visible paragraph text with zero-width spaces removed.
    """
    body, refs, errors = [], {}, []
    in_refs, current = False, ""
    for index, raw in enumerate(paragraphs):
        visible = raw.replace("\u200b", "")
        paragraph = visible.strip()
        if not paragraph:
            continue
        if not in_refs:
            heading = bibliography_heading(paragraph)
            if not heading:
                body.append(paragraph)
                continue
            if before := paragraph[:heading.start()].rstrip():
                body.append(before)
            in_refs = True
            paragraph = paragraph[heading.end():]
        cursor = len(visible.rstrip()) - len(paragraph) if inspect_reference else 0
        for raw_line in paragraph.splitlines(keepends=True):
            start = cursor
            cursor += len(raw_line)
            line = raw_line.strip()
            if not line or bibliography_heading(line):
                continue
            if m := REFERENCE_LABEL.match(line):
                current = str(int(m[1]))
                if current == "0":
                    errors.append("invalid_reference_number:0")
                if current in refs:
                    errors.append("duplicate_reference_number:" + current)
                refs[current] = line[m.end():].lstrip()
            elif current:
                refs[current] += " " + line
            if current and inspect_reference:
                start += len(raw_line) - len(raw_line.lstrip())
                inspect_reference(current, index, start, line, m.end() if m else 0)
    if not in_refs:
        errors.append("bibliography_heading_missing")
    return body, refs, errors


def reference_comparisons(paragraphs: list[str], refs: dict[str, str], views: dict[int, str]) -> dict[str, str]:
    """Only the original input can define an entry or establish its numbering."""
    if not refs or not views:
        return {}
    _, visible, _ = split_document([views.get(i, line) for i, line in enumerate(paragraphs)])
    return {n: visible.get(n, "") for n, text in refs.items() if text != visible.get(n, "")}


def _citations(text: str, errors: list[str] | None = None, paragraph: int = 0, *, markdown: bool = False) -> set[str]:
    ids: set[str] = set()
    mask = markdown_citation_mask(text) if markdown else b""
    for match in bracket_matches(text, excluded=mask):
        try:
            ids.update(rendered_numbers(match[0]))
        except ValueError:
            if errors is None:
                raise
            errors.append(f"invalid_citation_group:paragraph_{paragraph}:{match[0][:64]}")
    return ids


def _fold(text: str) -> str:
    return unicodedata.normalize("NFKC", text).casefold()


def _matches_terms(text: str, terms: list[str]) -> bool:
    text = _fold(text)
    return any(term in text and re.search(r"(?<![A-Za-z0-9])" + re.escape(term) + r"(?![A-Za-z0-9])", text)
               for term in terms)


def _measurement_text(text: str) -> str:
    # Exclude identifiers, URLs and citation numbering; hints never become data.
    clean = DOI_RE.sub(" ", URL_RE.sub(" ", text))
    return NUMERIC_GROUPS.sub(" ", clean)


def quantity_hints(text: str) -> list[str]:
    return [r.text for r in readings(_measurement_text(text))]


def _quote_replays(quote: str, content: str, normalize: Callable[[str], str] = norm_title) -> bool:
    """Keep the snapshot and claim checks on the same numeric and attribution rules."""
    source = normalize(content) if len(content) <= 512 * 1024 else norm_title(content)
    return snapshot_contains_quote(source, norm_title(quote))


def _reference_matches(refs: dict[str, str], sources: list[dict], comparisons: dict[str, str]):
    """Resolve both views of each entry against a single index in catalog order."""
    if not refs:
        return
    by_doi: dict[str, list[int]] = {}
    # A large catalog can have many more URLs than the draft uses.
    urls = {entry: {canonical_url(x) for x in links}
            for entry in chain(refs.values(), comparisons.values()) if (links := URL_RE.findall(entry))}
    wanted = {u for group in urls.values() for u in group}
    by_url: dict[str, list[int]] = {}
    for i, source in enumerate(sources):
        if source.get("doi"):
            by_doi.setdefault(norm_doi(source["doi"]), []).append(i)
        if wanted:
            # Many anchors on the same page still represent a single URL.
            for url in wanted.intersection(canonical_url(u) for u in source["urls"]):
                by_url.setdefault(url, []).append(i)

    def resolve(entry: str):
        tokens = [bibliography_dois(x, by_doi) for x in BIBLIOGRAPHY_TOKEN.findall(entry)]
        ambiguous = any(len(ids) > 1 for ids in tokens)
        dois = {doi for ids in tokens for doi in ids if doi} if not ambiguous else set()
        # A repeated URL or a DOI plus its link must not count a row twice.
        indices = set()
        if not ambiguous:
            for doi in dois:
                indices.update(by_doi.get(doi, ()))
            for url in urls.get(entry, ()):
                indices.update(by_url.get(url, ()))
        return dois, ambiguous, [sources[i] for i in sorted(indices)]

    for n, entry in refs.items():
        dois, ambiguous, matched = resolve(entry)
        visible_ids = None
        if n in comparisons and matched:
            _, _, visible = resolve(comparisons[n])
            visible_ids = {s["id"] for s in visible}
        yield n, entry, dois, ambiguous, matched, visible_ids


def _journal_named(source: dict, entry: str) -> bool:
    # Only explicit journal aliases from the catalog are allowed.
    key = title_key(entry)
    return title_key(source["journal"]) in key or any(
        title_key(alias) in key for alias in source.get("journal_aliases", []))


def audit_report(document: Path, catalog_path: Path, protocol: dict, claims_path: Path | None = None) -> dict:
    catalog, catalog_hash = _json_input(catalog_path, fingerprint=True)
    sources = _catalog_sources(catalog)
    del catalog
    by_id = {s["id"]: s for s in sources}
    paragraphs, document_hash = _document_input(document, fingerprint=True)
    markdown = document.suffix.lower() == ".md"
    skipped, unclosed = [], False
    if markdown:
        paragraphs, unclosed = markdown_content(paragraphs, skipped=skipped if claims_path else None)
    body, refs, hard = split_document(paragraphs)
    comparisons = reference_comparisons(paragraphs, refs, markdown_comment_views(paragraphs)) if markdown else {}
    del paragraphs
    if unclosed:
        hard.append("unclosed_markdown_fence")
    cited_numbers = [_citations(p, hard, i, markdown=markdown) for i, p in enumerate(body, 1)]
    used = {n for numbers in cited_numbers for n in numbers}
    hard.extend("undefined_citation:" + n for n in sorted(used - refs.keys(), key=int))
    references, map_ids = [], {}
    identity_groups: dict[str, list[str]] = {}
    for n, entry, dois, ambiguous, matched, visible_ids in _reference_matches(refs, sources, comparisons):
        # A publisher path and an exact catalog URL may point to different
        # records. Keep both for diagnostics, but do not cite either by guess.
        catalog_dois = {norm_doi(s["doi"]) for s in matched if s.get("doi")}
        keys = ["doi:" + doi for doi in sorted(catalog_dois)]
        keys.extend("source:" + s["id"] for s in matched if not s.get("doi"))
        conflict = len(keys) > 1 or len(dois | catalog_dois) > 1
        map_ids[n] = set() if conflict else {s["id"] for s in matched}
        notes = []
        if ambiguous:
            notes.append("ambiguous_doi_punctuation")
            hard.append("reference_" + n + ":ambiguous_doi_punctuation")
        elif conflict:
            notes.append("conflicting_source_identifiers")
            hard.append("reference_" + n + ":conflicting_source_identifiers")
        elif not matched:
            notes.append("catalog_match_missing")
        elif visible_ids is not None and not map_ids[n] <= visible_ids:
            map_ids[n].intersection_update(visible_ids)
            notes.append("markdown_reference_comment")
            hard.append("reference_" + n + ":markdown_reference_comment")
        for s in matched:
            if s.get("journal") and (not _journal_named(s, entry)
                                     or (n in comparisons and not _journal_named(s, comparisons[n]))):
                notes.append("journal_missing_or_conflicting:" + s["journal"])
                hard.append("reference_" + n + ":journal_missing_or_conflicting")
            if s["access_level"] in {"bibliographic", "unconfirmed"}:
                notes.append("limited_to_" + s["access_level"])
        # One entry may supply a DOI and its duplicate only a publisher URL.
        # Resolve both to the same catalog identity before counting duplicates.
        if not keys:
            keys = ["doi:" + d for d in sorted(dois)]
        for key in keys:
            identity_groups.setdefault(key, []).append(n)
        references.append({"number": n, "source_ids": sorted(map_ids[n]), "cited": n in used,
                           "access_levels": sorted({s["access_level"] for s in matched}), "issues": notes,
                           "entry": entry})
    duplicates = [list(v) for v in dict.fromkeys(tuple(sorted(set(v), key=int)) for v in identity_groups.values()
                                               if len(set(v)) > 1)]
    coverage = []
    for f in protocol["facets"]:
        terms = list(map(_fold, f["terms"]))
        hits = [numbers for p, numbers in zip(body, cited_numbers, strict=True) if _matches_terms(p, terms)]
        cited_sources = {sid for numbers in hits for n in numbers for sid in map_ids.get(n, ())}
        kinds = {by_id[s]["kind"] for s in cited_sources}
        supported = bool(kinds.intersection(f["source_kinds"]))
        coverage.append({"id": f["id"], "label": f["label"], "mention_count": len(hits),
                         "cited_source_kinds": sorted(kinds), "has_matching_source_kind": supported,
                         "status": "mentioned_with_source" if hits and supported else (
                             "mentioned_without_matching_source" if hits else "missing"),
                         "semantic_completeness": "not_assessed"})
    claim_checks: dict[str, dict] = {}
    claims_hash = None
    if claims_path:
        claims, claims_hash = _json_input(claims_path, fingerprint=True)
        if (type(claims.get("schema_version")) is not int or claims.get("schema_version") != 1
                or claims.get("document_sha256") != document_hash):
            raise ValueError("claim ledger is stale or has invalid schema")
        if not isinstance(claims.get("checks"), list):
            raise ValueError("claim ledger requires checks")
        invalid_hash = "claim ledger has duplicate/unmatched paragraph hash"
        for c in claims["checks"]:
            key = c.get("paragraph_sha256") if isinstance(c, dict) else None
            if not isinstance(key, str) or key in claim_checks:
                raise ValueError(invalid_hash)
            claim_checks[key] = c
        occurrences = Counter(map(text_digest, body))
        # A ledger only identifies a paragraph by hash. Ignoring a fenced
        # copy must not silently make a previously ambiguous key unique.
        if any(occurrences[key] != 1 for key in claim_checks):
            raise ValueError(invalid_hash)
        if claim_checks and any(text_digest(line.replace("\u200b", "").strip()) in claim_checks for line in skipped):
            raise ValueError(invalid_hash)
    del skipped
    quantities = []
    # Only this report's last eligible text. Reread and verify every snapshot
    # before lookup, even if its path, size and modification time are unchanged.
    prepare_snapshot = lru_cache(maxsize=1)(norm_title)
    for i, paragraph in enumerate(body, 1):
        hints = quantity_hints(paragraph)
        paragraph_hash = text_digest(paragraph)
        check = claim_checks.get(paragraph_hash)
        measured = _measurement_text(paragraph)
        uncertain = classify_quantity_signal(measured) is QuantitySignal.NEEDS_REVIEW
        if not hints and check is None and not uncertain:
            continue
        issues = ["ambiguous_quantity"] if uncertain else []
        detail = {}
        if check is None:
            issues.append("structured_data_check_missing")
        else:
            context = check.get("context", {})
            if not isinstance(context, dict) or any(not isinstance(context.get(k), str) or not context[k].strip()
                                                    for k in CONTEXT):
                issues.append("engineering_context_incomplete")
            elif any(context[k] == "not_reported" for k in CONTEXT[:-1]):
                issues.append("condition_or_measurement_not_reported")
            cids = check.get("source_ids", [])
            cited = {sid for n in cited_numbers[i - 1] for sid in map_ids.get(n, ())}
            if (not isinstance(cids, list) or not cids or any(not isinstance(s, str) for s in cids)
                    or not set(cids) <= cited):
                issues.append("claim_source_not_cited_here")
            elif any(by_id[s]["access_level"] in {"bibliographic", "unconfirmed"} for s in cids):
                issues.append("access_level_cannot_support_data")
            elif (len(cids) != 1 or canonical_url(str(check.get("source_url", ""))) not in {
                    canonical_url(u) for u in by_id[cids[0]]["urls"]}):
                issues.append("snapshot_source_binding_missing")
            snap = check.get("snapshot_path", "")
            path = (claims_path.parent / snap).resolve() if isinstance(snap, str) and snap.strip() else None
            content = _snapshot_text(path, check.get("snapshot_sha256"))
            if content is None:
                issues.append("source_snapshot_missing_or_changed")
            else:
                quote = check.get("quote", "")
                if (not isinstance(quote, str) or not _quote_replays(quote, content, prepare_snapshot)
                        or not isinstance(check.get("locator"), str) or not check["locator"].strip()):
                    issues.append("quote_or_locator_not_replayable")
                elif ("engineering_context_incomplete" not in issues and isinstance(cids, list)
                      and len(cids) == 1 and isinstance(cids[0], str)):
                    detail = check_quantities(measured, context,
                                              [{"id": cids[0], "quote": quote}], check.get("attribution"))
                    issues.extend(detail.pop("issues"))
                    detail.update(locator=check["locator"], source_id=cids[0])
        quantities.append({"paragraph": i, "paragraph_sha256": paragraph_hash, "hints": hints,
                           "text": paragraph, "issues": issues, **detail,
                           "status": "needs_review" if issues else "mechanical_checks_complete",
                           "scientific_support": "not_automatically_assessed"})
    return {"schema_version": 1, "tool_version": VERSION, "status": "preflight_only",
            "scientific_approval": False,
            "inputs": {"document": {"path": str(document.resolve()), "sha256": document_hash},
                       "catalog": {"path": str(catalog_path.resolve()), "sha256": catalog_hash},
                       "claims_sha256": claims_hash,
                       "protocol_sha256": text_digest(json.dumps(protocol, sort_keys=True, ensure_ascii=False))},
            "hard_issues": hard, "references": references, "duplicate_groups": duplicates,
            "uncited_reference_numbers": sorted(refs.keys() - used, key=int),
            "coverage": coverage, "quantity_checks": quantities,
            "review_items": sum(bool(x["issues"]) for x in references) + sum(bool(x["issues"]) for x in quantities)
                            + sum(x["status"] != "mentioned_with_source" for x in coverage) + len(duplicates)}


def search_crossref(protocol: dict, client: HttpClient, out: Path, budget: int = 30, page_size: int = 20,
                    *, on_checkpoint: Callable[[str, frozenset[str], bool], None] | None = None) -> dict:
    """Bounded keyword candidate retrieval with raw page checkpoints.

    The bounded relevance-ranked search uses offsets (maximum 1000 records),
    rather than deep cursors which may use index order instead of relevance.
    Completion uses item count/total-results. Repeated DOI-only pages fail.
    No keyword hit is promoted to verified identity or relevant evidence.
    After a candidate file is committed, on_checkpoint receives the file SHA256,
    this page's DOIs and whether the page ended before the expected count.
    """
    records, facets, identities = [], [], {}
    columns = tuple(f.name for f in fields(Record))

    def save_records(page_dois, short_page):
        text = json.dumps([{name: getattr(r, name) for name in columns} for r in records],
                          ensure_ascii=False, separators=(",", ":"))
        _atomic_write_text(out / "raw_records.json", text)
        if on_checkpoint is not None:
            on_checkpoint(text_digest(text), frozenset(page_dois), short_page)

    for facet in protocol["facets"]:
        received, page, seen_pages = 0, 0, set()
        result = {"facet": facet["id"], "query": facet["query"], "status": "running", "received": 0}
        while received < budget:
            rows = min(page_size, budget - received)
            url = "https://api.crossref.org/works?" + urlencode({"query": facet["query"], "sort": "score",
                                                               "order": "desc", "rows": rows, "offset": received})
            try:
                data = client.get_json(url)
                page += 1
                raw_path = out / f"raw_{facet['id']}_{page:03}.json"
                _atomic_write_text(raw_path, json.dumps(data, ensure_ascii=False, separators=(",", ":")))
                _atomic_write_text(out / f"provenance_{facet['id']}_{page:03}.json", json.dumps({
                    "url": url, "fetched_at_utc": datetime.now(timezone.utc).isoformat(),
                    "raw_file": raw_path.name, "sha256": digest(raw_path)}, ensure_ascii=False, indent=2))
                msg = data.get("message")
                if not isinstance(msg, dict) or not isinstance(msg.get("items"), list) or type(msg.get("total-results")) is not int:
                    raise ValueError("invalid Crossref result shape")
                echoed = msg.get("query")
                if (not isinstance(echoed, dict) or not isinstance(echoed.get("search-terms"), str)
                        or norm_title(echoed["search-terms"]) != norm_title(facet["query"])):
                    raise ValueError("Crossref did not confirm the requested search terms")
                items, total = msg["items"], msg["total-results"]
                if total < received + len(items) or len(items) > rows:
                    raise ValueError("invalid Crossref counts")
                batch = []
                for item in items:
                    if (not isinstance(item, dict) or not norm_doi(item.get("DOI")) or not isinstance(item.get("title"), list)
                            or not item["title"] or any(not isinstance(x, str) for x in item["title"])):
                        raise ValueError("Crossref candidate DOI/title missing")
                    date = (item.get("published") or item.get("issued") or {}).get("date-parts") or [[]]
                    rec = Record(title=norm_title(" ".join(item["title"])), doi=norm_doi(item["DOI"]),
                                 year=str(date[0][0]) if date[0] and date != [[None]] else "",
                                 journal=norm_title(" ".join(item.get("container-title") or [])),
                                 authors=[" ".join(str(a.get(k) or "") for k in ("given", "family")).strip()
                                          for a in item.get("author") or []],
                                 volume=str(item.get("volume") or ""), issue=str(item.get("issue") or ""),
                                 pages=str(item.get("page") or item.get("article-number") or ""),
                                 publication_types=[str(item.get("type") or "")],
                                 url=doi_url(item["DOI"]),
                                 abstract=norm_title(item.get("abstract") or ""),
                                 source_ids=["Crossref-query:" + facet["id"]], source_notices=crossref_links(item))
                    batch.append(rec)
                sig = tuple(sorted(r.doi for r in batch))
                if batch and sig in seen_pages:
                    raise ValueError("repeated Crossref DOI page")
                seen_pages.add(sig)
                for r in batch:
                    existing = identities.get(r.doi)
                    if existing and title_key(existing.title) != title_key(r.title):
                        records.append(r)  # preserve conflicting identities for later verification
                    elif existing:
                        existing.source_ids = sorted(set(existing.source_ids + r.source_ids))
                        existing.source_notices = distinct_links(existing.source_notices + r.source_notices)
                    else:
                        identities[r.doi] = r
                        records.append(r)
                received += len(batch)
                result.update(received=received, total=total)
                short_page = received < total and len(items) < rows
                save_records(sig, short_page)
                if short_page:
                    raise ValueError("short Crossref page before total exhausted")
                if received >= total:
                    result["status"] = "complete_for_query"
                    break
                if received >= budget:
                    result["status"] = "budget_truncated"
                    break
            except (NetworkError, ValueError, TypeError, KeyError, AttributeError, IndexError) as exc:
                result.update(status="failed", error=str(exc))
                break
        facets.append(result)
        _atomic_write_text(out / "search_progress.json", json.dumps(facets, ensure_ascii=False, indent=2))
    return {"schema_version": 1, "source": "crossref", "facets": facets,
            "candidate_count": len(records), "identity_verified": False, "relevance_verified": False,
            "protocol_sha256": text_digest(json.dumps(protocol, sort_keys=True, ensure_ascii=False)),
            "status": "failed" if any(x["status"] == "failed" for x in facets) else (
                "budget_truncated" if any(x["status"] == "budget_truncated" for x in facets) else "complete_for_queries")}


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="工程主题分面检索、数据条件与引用预检；不代替专业核查")
    parser.add_argument("action", choices=("plan", "search", "audit"))
    parser.add_argument("--protocol", default="wet_etch")
    parser.add_argument("--document")
    parser.add_argument("--catalog")
    parser.add_argument("--claims")
    parser.add_argument("--budget", type=int, default=30, help="每个主题Crossref候选预算；非穷尽检索")
    parser.add_argument("--page-size", type=int, default=20)
    parser.add_argument("--email", default="", help="可选真实联系邮箱；不写入运行记录")
    parser.add_argument("--out-dir", required=True)
    args = parser.parse_args(argv)
    if not 1 <= args.budget <= 1000 or not 1 <= args.page_size <= 100:
        parser.error("budget 1–1000; page-size 1–100 required")
    if args.action == "audit" and (not args.document or not args.catalog):
        parser.error("audit requires --document and --catalog")
    out = Path(args.out_dir)
    if out.exists() and any(out.iterdir()):
        parser.error("output directory must be new/empty")
    protocol = load_protocol(args.protocol)
    out.mkdir(parents=True, exist_ok=True)
    _atomic_write_text(out / "protocol_snapshot.json", json.dumps(protocol, ensure_ascii=False, indent=2))
    manifest = {"tool_version": VERSION, "action": args.action, "started_at_utc": datetime.now(timezone.utc).isoformat(),
                "network_used": args.action == "search", "status": "running", "scientific_approval": False}
    manifest["code_sha256"] = {name: digest(Path(__file__).with_name(name)) for name in (
        "engineering.py", "verification.py", "citation_numbers.py", "quantities.py", "claim_checks.py")}
    _atomic_write_text(out / "run_manifest.json", json.dumps(manifest, ensure_ascii=False, indent=2))
    try:
        if args.action == "plan":
            result = {"facets": protocol["facets"], "official_queries": protocol.get("official_queries", []),
                      "status": "planned_not_executed"}
        elif args.action == "search":
            result = search_crossref(protocol, HttpClient(email=args.email), out, args.budget, args.page_size)
        else:
            result = audit_report(Path(args.document), Path(args.catalog), protocol, Path(args.claims) if args.claims else None)
            fields = ["id", "label", "mention_count", "status", "semantic_completeness"]
            _write_csv(out / "coverage.csv", [{k: x[k] for k in fields} for x in result["coverage"]], fields)
            _write_csv(out / "quantity_checks.csv", ({
                "paragraph": x["paragraph"], "hints": " | ".join(x["hints"]),
                "issues": " | ".join(x["issues"]), "text": x["text"],
                "核对提示": "，".join(ISSUE_TEXT.get(k, k) for k in x["issues"]),
                "来源": x.get("source_id", ""), "位置": x.get("locator", ""),
                "冲突字段": "、".join(x.get("conflicting_fields", [])),
                "需人工判读": "、".join(x.get("unchecked_fields", [])),
            } for x in result["quantity_checks"]),
                ["paragraph", "hints", "issues", "text", "核对提示", "来源", "位置", "冲突字段", "需人工判读"])
        _atomic_write_text(out / "result.json", json.dumps(result, ensure_ascii=False, indent=2))
        code = 2 if result.get("hard_issues") or result.get("review_items") or result["status"] == "failed" else (
            3 if result["status"] == "budget_truncated" else 0)
        manifest.update(status=result["status"], exit_code=code, finished_at_utc=datetime.now(timezone.utc).isoformat())
        _atomic_write_text(out / "run_manifest.json", json.dumps(manifest, ensure_ascii=False, indent=2))
        print(json.dumps({"output": str(out.resolve()), "status": result["status"], "exit_code": code}, ensure_ascii=False))
        return code
    except (ValueError, OSError) as exc:
        manifest.update(status="failed", error=str(exc))
        _atomic_write_text(out / "run_manifest.json", json.dumps(manifest, ensure_ascii=False, indent=2))
        parser.exit(2, str(exc) + "\n")


if __name__ == "__main__":
    raise SystemExit(main())
