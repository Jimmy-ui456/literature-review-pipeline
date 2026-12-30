"""Read-only links from visible draft sentences to rechecked, approved claims."""
from __future__ import annotations

import argparse
import html
import json
import re
import sys
from collections import Counter, OrderedDict, defaultdict
from itertools import chain, islice
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import NamedTuple

from .citation_numbers import (BIBLIOGRAPHY_TOKEN, BRACKETS, bibliography_doi_forms, bibliography_dois, bracket_matches,
                               markdown_citation_mask, markdown_comment_views, markdown_content, markdown_literal_spans,
                               rendered_numbers, word_citation_types)
from .claim_checks import ISSUE_TEXT, _check_quantities
from .core import norm_doi
from .engineering import NS, _document_input, digest, reference_comparisons, split_document, text_digest
from .outputs import _write_csv
from .quantities import QuantitySignal, Reading, classify_quantity_signal, readings
from .synthesis_sources import Catalog, load_catalog

_PMID_LABEL = r"(?<![A-Za-z0-9_])(?ai:PMID)"
_PMID = re.compile(_PMID_LABEL + r"(?:\s*[:：])?\s*([1-9][0-9]{0,9})(?=$|[\s;；，。！？)\]）】]|[.,](?!\d))")
_BIB_TOKEN = re.compile(rf"{BIBLIOGRAPHY_TOKEN.pattern}|(?P<pmid>{_PMID_LABEL})(?=\s*[:：\d])")
_BOUNDARY = re.compile(r"[。！？]|[.!?](?=\s|\[|$)")
_SPACE = re.compile(r"\s*")
_TERMINAL = re.compile(r"[。.]$")
_HINTS = {
    **ISSUE_TEXT,
    "missing_citation": "未找到本句的方括号引文",
    "invalid_citation_group": "编号组合无效，未采用部分编号",
    "undefined_citation": "参考文献表中缺少此编号",
    "identifier_missing": "请补充可核对的 DOI 或 PMID",
    "markdown_reference_comment": "书目中的 HTML 注释影响论文编号，候选结论仅供比对，请核对可见的 DOI 或 PMID 后重查",
    "invalid_pmid": "文末 PMID 不完整或含有其他字符，请核实整条书目",
    "ambiguous_reference": "同一编号存在多个来源或同一来源重复编号",
    "unapproved_source": "所引来源未在当前已审核材料中找到",
    "source_mismatch": "已审原句与本句引用的文献不对应",
    "wording_changed": "本句与所引文献的已审结论不完全相同，核对改写和限定条件",
    "ambiguous_claim": "可能对应多条已审结论，请人工确认",
    "multiple_sources": "同一句对应多篇已审文献，请逐篇确认读数归属和条件是否可比",
    "withheld_source": "本句涉及暂缓使用的文献，请逐篇核对",
    "citation_position": "引文位于句中或句首，请核对其所指范围",
    "word_fields_uncertain": "请在 Word 中核对本句和对应书目的引文域、页码及交叉引用，并检查修订和隐藏文字",
}


def _wording(text: str) -> str:
    return _TERMINAL.sub("", " ".join(text.split())).rstrip()


def _markdown_display(text: str) -> str:
    return html.unescape(re.sub(r"\\([_\W])", r"\1", text))


def _display_spans(raw: str, leading: int):
    """Map raw Markdown spans to the decoded, stripped coordinates of split_document."""
    def width(part):
        return len(_markdown_display(part).replace("\u200b", ""))

    cursor, offset = 0, -leading
    for start, end in markdown_literal_spans(raw):
        offset += width(raw[cursor:start])
        after = offset + width(raw[start:end])
        yield offset, after
        cursor, offset = end, after


def _markdown_lines(
        lines: list[str], *, originals: dict[int, tuple[str, int]] | None = None,
        comment_views: dict[int, str] | None = None,
) -> tuple[list[str], bool]:
    kept, unclosed = markdown_content(lines)
    if comment_views is not None:
        # Determine the markup before decoding literal escapes and entities.
        comment_views.update((i, _markdown_display(line)) for i, line in markdown_comment_views(kept).items())
    decoded = [_markdown_display(line) for line in kept]
    if originals is not None:
        # The same displayed text can have different markup. Keep only affected
        # source lines, keyed by nonblank paragraph number, until they are read.
        paragraph = 0
        for raw, line in zip(kept, decoded, strict=True):
            visible = line.replace("\u200b", "")
            if not visible.strip():
                continue
            paragraph += 1
            if raw != visible and ("`" in visible or "<" in visible) and ("[" in visible or "［" in visible):
                originals[paragraph] = raw, len(visible) - len(visible.lstrip())
    return decoded, unclosed


def _sentences(paragraph: str, excluded: bytes = b"", numeric_links: dict[int, int] | None = None):
    """Keep trailing citations with the preceding sentence, before or after the full stop."""
    start = 0
    for boundary in _BOUNDARY.finditer(paragraph):
        if boundary.start() < start or (excluded and excluded[boundary.start()]):
            continue
        end = boundary.end()
        while marker := BRACKETS.match(paragraph, _SPACE.match(paragraph, end).end()):
            if (paragraph.startswith("(", marker.end())
                    or excluded.find(b"\x01", marker.start(), marker.end()) >= 0):
                # Keep a link label attached to its destination. Its number
                # cannot be borrowed by the preceding sentence.
                break
            end = marker.end()
        if end > boundary.end() and paragraph[end:end + 1] in (".", "。"):
            end += 1
        if text := paragraph[start:end].strip():
            yield text
        start = end
        if marker and numeric_links and marker.start() in numeric_links:
            # A numeric link after a full stop belongs to neither assertion.
            # Keep it intact, without attaching its destination to the next sentence.
            start = numeric_links[marker.start()]
            yield paragraph[marker.start():start]
    if text := paragraph[start:].strip():
        yield text


class _Reference(NamedTuple):
    identifiers: set[str]
    invalid_pmid: bool
    from_field: bool = False
    visible_ids: set[str] | None = None


def _include_lead_dois(known: set[str], catalog: Catalog, refs: dict[str, str],
                       static_parts: dict[str, list[str]]) -> None:
    """A withheld record can reveal ambiguity, but can never supply a claim."""
    if not refs or not catalog.leads:
        return
    # Up to three spellings per DOI. Index small queues directly. For much
    # larger queues, keep only alternatives the displayed or static text uses.
    if len(catalog.leads) <= 3 * (len(refs) + len(static_parts)):
        known.update(lead.doi for lead in catalog.leads if lead.doi)
        return
    possible = set()
    for entry in chain(refs.values(), (" ".join(parts) for parts in static_parts.values())):
        for token in BIBLIOGRAPHY_TOKEN.finditer(entry):
            _, forms = bibliography_doi_forms(token[0])
            if len(forms) > 1:
                possible.update(forms)
    possible.difference_update(known)
    possible.discard("")
    if possible:
        known.update(possible.intersection(lead.doi for lead in catalog.leads if lead.doi))


def _identifiers(entry: str, known_dois: set[str]) -> _Reference:
    result = set()
    invalid = False
    for token in _BIB_TOKEN.finditer(entry):
        if token.lastgroup == "pmid":
            if match := _PMID.match(entry, token.start()):
                result.add("pmid:" + match[1])
            else:
                invalid = True
            continue
        result.update("doi:" + doi for doi in bibliography_dois(token[0], known_dois) if doi)
    return _Reference(result, invalid)


def _citations(sentence: str, references: dict[str, _Reference], duplicate: set[str],
               excluded: bytes = b"") -> tuple:
    """Remove only recognizable markers. Never borrow a citation from another sentence."""
    cited, markers, issues = [], [], []
    end = 0

    def replace(match: re.Match) -> str:
        nonlocal end
        display = match[0]
        if sentence.startswith("(", match.end()):
            return display
        try:
            numbers = rendered_numbers(display)
        except ValueError:
            markers.append(display)
            issues.append("invalid_citation_group")
            return " "
        if numbers:
            for n in numbers:
                if n not in references:
                    issues.append("undefined_citation")
                elif references[n].invalid_pmid:
                    issues.append("invalid_pmid")
                elif n in duplicate:
                    issues.append("ambiguous_reference")
                elif not references[n].identifiers:
                    issues.append("identifier_missing")
                else:
                    if references[n].from_field:
                        issues.append("word_fields_uncertain")
                    # Keep mixed identifiers for conflict checks, but a hidden
                    # identifier alone must not nominate a source.
                    if references[n].visible_ids is not None:
                        issues.append("markdown_reference_comment")
                        if not references[n].visible_ids:
                            continue
                    cited.append(references[n].identifiers)
        else:
            keys = _inline_keys(display)
            if not any(keys):
                return display
            if any(not k for k in keys):
                issues.append("identifier_missing")
            else:
                cited.extend([{k if k.startswith("pmid:") else "doi:" + k} for k in keys])
        if end and sentence[end:match.start()].strip():
            issues.append("citation_position")
        end = match.end()
        markers.append(display)
        return " "

    parts, last = [], 0
    for match in bracket_matches(sentence, excluded=excluded):
        parts.extend((sentence[last:match.start()], replace(match)))
        last = match.end()
    parts.append(sentence[last:])
    body = "".join(parts).strip()
    if end and _wording(sentence[end:]):
        issues.append("citation_position")
    return body, markers, cited, issues


def _inline_keys(display: str) -> list[str]:
    """Keep empty slots to prevent partial matches in a multi-source marker."""
    parts = (s.strip() for s in re.split("[;；]", display[1:-1]))
    return [norm_doi(s) or ("pmid:" + m[1] if (m := _PMID.fullmatch(s)) else "") for s in parts]


class _Index:
    def __init__(self, catalog: Catalog):
        # One audit only. Reuse exact text and its readings, never candidates,
        # card identities or decisions.
        self._parsed: OrderedDict[str, list[Reading]] = OrderedDict()
        self.claims = catalog.claims
        self.by_source = defaultdict(set)
        self.by_text = defaultdict(set)
        for uid, claim in self.claims.items():
            self.by_text[_wording(claim.text)].add(uid)
            if doi := norm_doi(claim.paper["doi"]):
                self.by_source["doi:" + doi].add(uid)
            if pmid := claim.paper["pmid"]:
                self.by_source["pmid:" + pmid].add(uid)

    def redundant_identifier(self, original: _Reference, visible: _Reference) -> bool:
        """An extra name is harmless only when it cannot narrow the reviewed claims."""
        if (visible.invalid_pmid or len(original.identifiers) != 2 or len(visible.identifiers) != 1
                or not visible.identifiers < original.identifiers):
            return False
        doi, pmid = sorted(original.identifiers)
        return (doi.startswith("doi:") and pmid.startswith("pmid:") and doi in self.by_source
                and self.by_source[doi] == self.by_source.get(pmid))

    def _parse(self, text: str) -> list[Reading]:
        if len(text) > 2048:
            return readings(text)
        if (values := self._parsed.get(text)) is not None:
            self._parsed.move_to_end(text)
            return values
        values = readings(text)
        # Bound both the number of text keys and the retained measurements.
        # Dense tables still get the complete check on every occurrence.
        if len(values) <= 32:
            if len(self._parsed) == 128:
                self._parsed.popitem(last=False)
            self._parsed[text] = values
        return values

    def _has_reading(self, text: str) -> bool:
        return bool(self._parse(text)) or classify_quantity_signal(text) != QuantitySignal.NONE

    def inspect(self, sentence: str, references: dict, duplicate: set, word_issues: list,
                excluded: bytes = b"") -> dict | None:
        body, markers, cited, issues = _citations(sentence, references, duplicate, excluded)
        exact = self.by_text.get(_wording(body), set())
        if not markers:
            if not exact and not self._has_reading(body):
                # A link can obscure an otherwise exact qualitative claim.
                # The stripped view can request review, never establish a match.
                if not excluded:
                    return None
                plain = "".join(" " if flag else c for c, flag in zip(sentence, excluded, strict=True))
                if _wording(plain) not in self.by_text:
                    return None
            issues.append("missing_citation")
        if word_issues:
            issues.append("word_fields_uncertain")
        associated, candidates = set(), set()
        has_reading = None
        for identifiers in cited:
            sources = [self.by_source.get(k, set()) for k in identifiers]
            ids = set.intersection(*sources)
            if len({i.split(":", 1)[0] for i in identifiers}) != len(identifiers):
                issues.append("ambiguous_reference")
            matches = ids & exact
            if not matches:
                if not ids:
                    issues.append("unapproved_source")
                if exact:
                    issues.append("source_mismatch")
                elif ids:
                    issues.append("wording_changed")
                # Only a mixed candidate list needs a signal to narrow it.
                # Exact matches already have revalidated readings in the catalog.
                numeric = {uid for uid in ids if self.claims[uid].data["kind"] == "quantitative"}
                if numeric and numeric != ids:
                    if has_reading is None:
                        has_reading = self._has_reading(body)
                    if has_reading:
                        ids = numeric
                candidates.update(ids)
            elif len(matches) > 1:
                issues.append("ambiguous_claim")
                candidates.update(matches)
            else:
                uid, = matches
                if self.claims[uid].caution:
                    issues.append("withheld_source")
                if uid in associated:
                    issues.append("ambiguous_reference")
                associated.add(uid)
        # The same words in two studies do not establish that one number
        # describes both populations, or that their conditions are comparable.
        if len(associated) > 1:
            issues.append("multiple_sources")
        if issues:
            candidates.update(associated or exact)
            associated.clear()
        if len(candidates) > 1 and "multiple_sources" not in issues:
            issues.append("ambiguous_claim")
        detail = {}
        if len(candidates) == 1:
            claim = self.claims[next(iter(candidates))]
            if claim.caution:
                issues.append("withheld_source")
            data = claim.data
            if data["kind"] == "quantitative":
                detail = _check_quantities(body, data["context"], data["evidence"], data.get("attribution"),
                                           self._parse)
                issues.extend(detail.pop("issues"))
        return {"text": sentence, "markers": markers, "sources": [sorted(group) for group in cited],
                "status": "needs_review" if issues else "matched", "issues": list(dict.fromkeys(issues)),
                "claim_ids": sorted(associated), "candidate_ids": sorted(candidates)[:5],
                "candidate_count": len(candidates), **detail}


def _claim_entry(claim) -> dict:
    """Store source locations once even if a claim occurs repeatedly in a long draft."""
    cards = []
    for card in claim.data["evidence"]:
        cards.append({k: card[k] for k in ("id", "source_kind", "source_text_sha256", "section", "pages",
                                             "start", "end") if k in card})
    return {"record_key": claim.key, "review_runs": claim.runs, "evidence": cards,
            "readings": claim.data.get("quantity_check", {}).get("matches", [])}


def _ordinary_field_markers(root, field_masks: dict[int, bytes]) -> dict[int, list[int]]:
    """Locate citations from ordinary fields and measurements containing page numbers."""
    from .citation_numbers import NUMERIC_GROUPS, ordinary_field_text_nodes, word_field_mask, word_text

    page_numbers = set()
    ordinary = ordinary_field_text_nodes(root, page_numbers=page_numbers)
    if not ordinary:
        return {}

    affected = {}
    number = 0
    for index, paragraph in enumerate(root.findall(".//w:body//w:p", NS)):
        # Mirror split_document's trimming and numbering without modifying the
        # draft, its text, the position of a repeated sentence or its digest.
        raw = word_text(paragraph).replace("\u200b", "")
        if not raw.strip():
            continue
        number += 1
        if not any(el in ordinary for el in paragraph.iter()):
            continue
        mask = word_field_mask(paragraph, ordinary, strip_zero_width=True)
        field_masks[index] = mask
        leading = len(raw) - len(raw.lstrip())
        offsets = []
        for mark in bracket_matches(raw):
            if mask.find(b"\x01", mark.start(), mark.end()) < 0:
                continue
            if NUMERIC_GROUPS.fullmatch(mark[0]) or any(_inline_keys(mark[0])):
                offsets.append(mark.start() - leading)
        if page_numbers and any(el in page_numbers for el in paragraph.iter()):
            # Repagination can change a displayed score without editing the text.
            pages = word_field_mask(paragraph, page_numbers, strip_zero_width=True)
            offsets.extend(r.start - leading for r in readings(raw)
                           if pages.find(b"\x01", r.start, r.end) >= 0)
        if offsets:
            affected[number] = sorted(offsets)
    return affected


def audit(document: Path, catalog: Catalog) -> dict:
    word_issues = []
    field_markers = {}
    field_masks = {}

    def inspect_word(xml, root):
        field_markers.update(_ordinary_field_markers(root, field_masks))
        codes = "".join(t.text or "" for t in root.findall(".//w:instrText", NS))
        codes += "".join(t.get("{" + NS["w"] + "}instr", "") for t in root.findall(".//w:fldSimple", NS))
        if any(root.find(".//w:" + name, NS) is not None for name in ("del", "ins", "vanish", "moveFrom")):
            word_issues.append("revisions_or_hidden_text")
        types = word_citation_types(codes)
        if "endnote" in types:
            word_issues.append("endnote_fields_require_review")
        if "zotero" in types:
            from litsearch_zotero.dynamic_citations import _verify_root, parse_xml
            fields = _verify_root(parse_xml(xml))
            if not fields["numeric_correspondence_verified"] or fields["coverage_warnings"]:
                word_issues.extend(fields["errors"] + fields["coverage_warnings"] or ["verify_zotero_numbers"])

    paragraphs, checksum = _document_input(document, fingerprint=True, inspect_word=inspect_word)
    excluded, unclosed = 0, False
    markdown = document.suffix.lower() == ".md"
    originals = {}
    comment_views = {}
    if markdown:
        original_count = len(paragraphs)
        paragraphs, unclosed = _markdown_lines(paragraphs, originals=originals, comment_views=comment_views)
        excluded = original_count - len(paragraphs)
    # Build a second view of references using the very same line boundaries.
    # Mask fields only in this view. The displayed values remain review candidates.
    static_parts = {}
    field_labels = set()

    def inspect_reference(number, index, start, line, label_end):
        if mask := field_masks.get(index):
            span = mask[start:start + len(line)]
            if b"\x01" in span[:label_end]:
                field_labels.add(number)
            if b"\x01" in span[label_end:]:
                line = "".join("\x00" if marked and not c.isspace() else c
                               for c, marked in zip(line, span, strict=True))
        if label_end:
            static_parts[number] = [line[label_end:].lstrip()]
        else:
            static_parts[number].append(line)

    body, refs, errors = split_document(paragraphs, inspect_reference=inspect_reference if field_masks else None)
    comparisons = reference_comparisons(paragraphs, refs, comment_views)
    # Explicit DOI/PMID markers work without a numbered bibliography.
    if errors == ["bibliography_heading_missing"]:
        errors.clear()
    if unclosed:
        errors.append("unclosed_markdown_fence")
    index = _Index(catalog)
    known_dois = {k[4:] for k in index.by_source if k.startswith("doi:")}
    _include_lead_dois(known_dois, catalog, refs, static_parts)
    references = {n: _identifiers(entry, known_dois) for n, entry in refs.items()}
    for n, entry in comparisons.items():
        visible = _identifiers(entry, known_dois)
        if visible != references[n] and not index.redundant_identifier(references[n], visible):
            references[n] = references[n]._replace(visible_ids=visible.identifiers)
    for n, parts in static_parts.items():
        plain = " ".join(parts)
        if n in field_labels or (plain != refs[n] and _identifiers(plain, known_dois) != references[n]):
            references[n] = references[n]._replace(from_field=True)
    del known_dois
    uses = Counter(k for ref in references.values() for k in ref.identifiers)
    duplicate = {n for n, ref in references.items() if any(uses[k] > 1 for k in ref.identifiers)}
    duplicate.update(e.partition(":")[2] for e in errors if e.startswith("duplicate_reference_number:"))
    rows, unassessed = [], 0
    for p, paragraph in enumerate(body, 1):
        fingerprint = None
        markers = iter(field_markers.get(p, ()))
        suspect = next(markers, None)
        cursor = 0
        numeric_links = {}
        mask = b""
        if markdown:
            source = originals.pop(p, None)
            spans = _display_spans(*source) if source else None
            mask = markdown_citation_mask(paragraph, numeric_links=numeric_links, literals=spans)
        for n, sentence in enumerate(_sentences(paragraph, mask, numeric_links), 1):
            local_issues = word_issues
            if suspect is not None or mask:
                cursor = paragraph.index(sentence, cursor) + len(sentence)
                if suspect is not None and suspect < cursor:
                    local_issues = ["ordinary_field_in_citation"]
                    while suspect is not None and suspect < cursor:
                        suspect = next(markers, None)
            label_mask = mask[cursor - len(sentence):cursor] if mask else b""
            result = index.inspect(sentence, references, duplicate, local_issues, label_mask)
            if result is None:
                unassessed += 1
                continue
            if fingerprint is None:
                fingerprint = text_digest(paragraph)
            rows.append({"paragraph": p, "sentence": n, "paragraph_sha256": fingerprint, **result})
    flagged = sum(bool(row["issues"]) for row in rows)
    linked = {uid for row in rows for uid in row["claim_ids"]}
    return {"schema_version": 1, "scientific_approval": False, "scope": "main_body_visible_text",
            "excluded_markdown_lines": excluded,
            "document_sha256": checksum, "runs": catalog.runs, "document_issues": errors + word_issues,
            "status": "needs_review" if flagged or errors or word_issues or not rows else "matched",
            "counts": {"matched": len(rows) - flagged, "needs_review": flagged, "unassessed": unassessed},
            "claim_index": {uid: _claim_entry(catalog.claims[uid]) for uid in sorted(linked)},
            "sentences": rows}


def _hint_ids(row: dict) -> tuple[str, ...]:
    """Only trust a single, well-formed reference for queue navigation."""
    if len(row["markers"]) != 1 or len(row["sources"]) != 1:
        return ()
    issues = row["issues"]
    if issues == ["withheld_source"]:
        return tuple(row["sources"][0])
    if ("unapproved_source" in issues and set(issues) <= {
            "unapproved_source", "source_mismatch", "ambiguous_claim", "withheld_source"}):
        return tuple(row["sources"][0])
    return ()


def _lookup_value(value: str, prefix: str = "") -> str:
    """Never present a clipped or direction-changing identifier as a lookup key."""
    if not value or len(prefix) + len(value) > 128 or not value.isascii() or not value.isprintable():
        return ""
    return f"「{prefix}{value}」"


def _cited_labels(ids: tuple[str, ...]) -> str:
    return "和 ".join("DOI" + _lookup_value(key[4:]) if key.startswith("doi:")
                     else "PMID" + _lookup_value(key[5:]) for key in ids)


_PUBLICATION_HINTS = {
    "retracted": "的身份核验结果标为撤稿",
    "retraction_label": "有撤回相关标记",
    "publication_update": "有出版更新线索",
}


class _SourceHints(NamedTuple):
    unapproved: dict[tuple[str, ...], str]
    conflicts: dict[tuple[str, ...], str]
    publication: dict[tuple[str, ...], str]


def _source_hints(catalog: Catalog, sentences: list[dict]) -> _SourceHints:
    """Index only the cited identifiers, without promoting a lead to a claim."""
    batches_by_step = {step: defaultdict(set) for step in (
        "recheck_quantity", "metadata_conflict", "verify", "document_type",
        "review_pdf", "review_abstract", *_PUBLICATION_HINTS)}
    if not any(lead.step in batches_by_step for lead in catalog.leads):
        return _SourceHints({}, {}, {})
    # _Index.inspect sorts each reference (DOI first). Index the few cited
    # keys once so a large review queue can be scanned without reformatting it.
    by_doi, by_pmid, pairs = {}, {}, {}
    for row in sentences:
        if not (ids := _hint_ids(row)):
            continue
        if len(ids) == 2:
            doi, pmid = ids
            pairs[doi.removeprefix("doi:"), pmid.removeprefix("pmid:")] = ids
        elif ids[0].startswith("doi:"):
            by_doi[ids[0].removeprefix("doi:")] = ids
        else:
            by_pmid[ids[0].removeprefix("pmid:")] = ids

    # The checks table uses a DOI-first record_key and has no separate PMID column.
    # Only the held row itself can supply a DOI for a PMID-only citation.
    held_dois: dict[tuple[str, ...], str | None] = {}
    for lead in catalog.leads:
        # Match the record's own identifiers, never those of an article mentioned by a notice.
        batches = batches_by_step.get(lead.step)
        if batches is None:
            continue
        # The original queue can still list a card that another batch put on hold.
        if lead.caution and lead.step in ("verify", "review_pdf", "review_abstract"):
            continue
        if lead.candidate is None and lead.step in ("review_pdf", "review_abstract"):
            continue
        if ids := by_doi.get(lead.doi):
            batches[ids].add(lead.run)
        if ids := by_pmid.get(lead.pmid):
            batches[ids].add(lead.run)
            if lead.step == "recheck_quantity" and held_dois.setdefault(ids, lead.doi) != lead.doi:
                held_dois[ids] = None
        # A DOI and PMID in one reference must occur on the same record.
        if pairs and (ids := pairs.get((lead.doi, lead.pmid))):
            batches[ids].add(lead.run)
    del by_doi, by_pmid, pairs

    def numbers(runs: set[int]) -> str:
        return "、".join(map(str, sorted(runs)))

    def check_location(ids: tuple[str, ...]) -> str:
        doi = held_dois.get(ids, "")
        if doi is None:
            return "该 PMID 对应多个 record_key。请逐批对照复核清单，再查 review_claim_checks.csv。"
        value = _lookup_value(doi, "doi:") if doi else _lookup_value(ids[0])
        if value:
            return f"请在 review_claim_checks.csv 的 record_key 列查找{value}。按整格匹配，逐条核对原句。"
        return "请先在复核清单核对完整的 record_key，再查 review_claim_checks.csv。"

    # Point to the rows that caused each warning, never to a pending copy with a propagated caution.
    hints = {ids: (f"第 {numbers(runs)} 批中，所引 {_cited_labels(ids)} 对应的记录因数值或归属存疑暂缓使用。"
                   f"{check_location(ids)}")
             for ids, runs in batches_by_step["recheck_quantity"].items()}
    conflict_hints = {
        ids: (f"第 {numbers(runs)} 批中，与所引 {_cited_labels(ids)} 同号的记录有书目冲突。核清前请勿引用。"
              "若有 identity_audit.csv，请在同一行整格匹配所引编号，逐条核对题名和标识符。")
        for ids, runs in batches_by_step["metadata_conflict"].items()
    }
    signals = defaultdict(list)
    for step, label in _PUBLICATION_HINTS.items():
        for ids, runs in batches_by_step[step].items():
            signals[ids].append(f"第 {numbers(runs)} 批{label}。")
    type_batches = batches_by_step["document_type"]

    def publication_hint(ids: tuple[str, ...]) -> str:
        messages = "".join(signals.get(ids, ()))
        advice = "核对原文和通知各自的编号及影响范围。" if messages else ""
        # A title containing "correction" may describe a technical method.
        # Only the queue action, never the title itself, warrants this hint.
        if runs := type_batches.get(ids):
            messages += f"第 {numbers(runs)} 批需核对文献类型。"
            advice += "查看建议操作为“核对文献类型”的行，对照题名、文献类型和“下一步”。"
        return (f"按正文所引 {_cited_labels(ids)} 查到同号记录。{messages}核清前请勿引用。"
                f"若有 review_queue.csv，请在同一行整格匹配所引编号，{advice}")

    publication = {ids: publication_hint(ids) for ids in signals.keys() | type_batches.keys()}

    def verify_notice(runs: set[int]) -> str:
        return f"第 {numbers(runs)} 批有与所引编号相同的待核验记录，核实前请勿引用。"

    pending = batches_by_step["verify"]
    pdf = batches_by_step["review_pdf"]
    abstracts = batches_by_step["review_abstract"]
    # Resolve holds first. A card and a pending identity check may point to different batches.
    for ids in chain(pdf, abstracts):
        if ids in hints or ids in conflict_hints or ids in publication:
            continue
        notice = verify_notice(pending[ids]) if ids in pending else ""
        if runs := pdf.get(ids):
            notice += f"第 {numbers(runs)} 批建议核对正文。"
        if runs := abstracts.get(ids):
            notice += f"第 {numbers(runs)} 批建议核对摘要，未核全文。"
        hints[ids] = (f"{notice}同号只供查找，证据卡仍待人工审核，不能据此引用。"
                      f"若有 review_queue.csv，请按正文所引 {_cited_labels(ids)} 在同一行整格匹配，查看“下一步”。"
                      "在建议核对的批次，用该行的完整 record_hash 查 evidence_cards.json（如有），对照 record_key、题名和原文。")
    for ids, runs in pending.items():
        if ids not in hints and ids not in conflict_hints and ids not in publication:
            hints[ids] = (f"{verify_notice(runs)}若有 review_queue.csv，请在同一行核对 {_cited_labels(ids)}。"
                          "编号须整格匹配，再看“下一步”。")
    return _SourceHints(hints, conflict_hints, publication)


def _rows(report, catalog):
    sources = None
    for row in report["sentences"]:
        notice = conflict = publication = ""
        if ids := _hint_ids(row):
            if sources is None:
                sources = _source_hints(catalog, report["sentences"])
            conflict = sources.conflicts.get(ids, "")
            publication = sources.publication.get(ids, "")
            if "unapproved_source" in row["issues"]:
                notice = sources.unapproved.get(ids, "") + conflict + publication
        hints = [k for k in row["issues"] if k != "unapproved_source"] if notice else row["issues"]
        if row["candidate_ids"] and "source_mismatch" in row["issues"]:
            if conflict:
                notice += "书目冲突提示针对正文所引编号。"
            notice += "本行的文献信息和审核批次来自候选文献。"
        base = {"paragraph": row["paragraph"], "sentence": row["sentence"], "status": row["status"],
                "引用": " ".join(row["markers"]), "正文": row["text"], "issues": " | ".join(row["issues"]),
                "核对提示": notice + "，".join(_HINTS[k] for k in hints)}
        for uid in row["claim_ids"] or row["candidate_ids"] or [""]:
            if not uid:
                yield base
                continue
            claim = catalog.claims[uid]
            hint = base["核对提示"]
            if claim.caution:
                reasons = [_HINTS[k] for k in hints if k != "withheld_source"]
                if "source_mismatch" in row["issues"]:
                    reasons.append("以下提示针对候选文献")
                hint = notice + "。".join([*reasons, claim.caution])
                # A withheld exact match already lists its own holds, including numerical checks.
                if (conflict or publication) and row["issues"] == ["withheld_source"]:
                    hint += "。" + conflict + publication
            shown = len(row["candidate_ids"])
            if row["candidate_count"] > shown:
                if hint and not hint.endswith("。"):
                    hint += "。"
                hint += (f"本句有 {row['candidate_count']} 条候选结论，仅列出 {shown} 个候选编号。"
                         "顺序不代表匹配程度，请对照各批 review_ready.json 核对文献和原句，并另查暂缓记录。")
            for card in claim.data["evidence"]:
                yield {**base, "核对提示": hint, "claim_id": uid if row["claim_ids"] else "",
                       "候选编号": uid if row["candidate_ids"] else "", "已审结论": claim.text,
                       "doi": claim.paper["doi"], "pmid": claim.paper["pmid"], "evidence_id": card["id"],
                       "审核批次": ",".join(map(str, claim.runs)), "区段": card.get("section", ""),
                       "原句起点": card["start"], "原句终点": card["end"],
                       "原文指纹": card["source_text_sha256"],
                       "来源": card["source_kind"], "页码": ",".join(map(str, card.get("pages", []))),
                       "原句": card["quote"]}


def run(document: Path, runs: list[Path], out: Path) -> dict:
    # A new destination is the same for all runs. Resolve each input independently.
    destination = None if out.exists() or out.is_symlink() else out.resolve()
    if destination is None or any(destination.is_relative_to(p.resolve()) for p in runs):
        raise ValueError("请在输入目录外使用尚不存在的新输出目录")
    catalog = load_catalog(runs, reading_details=False)
    report = audit(document, catalog)
    out.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=out.parent, prefix=".links-") as temp:
        folder = Path(temp) / "report"
        folder.mkdir()
        path = folder / "claim_links.csv"
        _write_csv(path, _rows(report, catalog), [
            "paragraph", "sentence", "status", "引用", "正文", "issues", "核对提示", "claim_id", "候选编号",
            "已审结论", "doi", "pmid", "evidence_id", "审核批次", "来源", "页码", "区段",
            "原句起点", "原句终点", "原文指纹", "原句"])
        report["csv_sha256"] = digest(path)
        # Keep the existing JSON layout without holding the whole encoded
        # document in memory. Group encoder fragments to avoid tiny writes.
        chunks = json.JSONEncoder(ensure_ascii=False, indent=2).iterencode(report)
        with (folder / "result.json").open("w", encoding="utf-8") as handle:
            while batch := "".join(islice(chunks, 1024)):
                handle.write(batch)
        folder.rename(out)
    return report


def _input_error(exc: ValueError | OSError, document: Path, runs: list[Path]) -> str:
    """Clarify missing inputs without disguising integrity or output errors."""
    if not isinstance(exc, (FileNotFoundError, NotADirectoryError)) or not exc.filename:
        return str(exc)
    missing = Path(exc.filename)
    if missing == document:
        return f"找不到 --document 指定的稿件 {document}。"
    for n, folder in enumerate(runs, 1):
        if folder != missing.parent:
            continue
        if folder.is_file():
            reason = "指定了单个文件"
        elif not folder.exists():
            reason = "目录不存在"
        elif missing.name == "run_manifest.json" and (folder / "synthesis_manifest.json").is_file():
            reason = "指定了综述编排结果"
        else:
            reason = f"缺少 {missing.name}"
        return (f"第 {n} 个 --run {reason}。请选择包含 run_manifest.json 和 review_ready.json 的"
                f"完整主管线审核目录。当前路径为 {folder}")
    return str(exc)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="离线核对正文与已审结论的逐句关联，不改稿件，不评定科学支持度")
    parser.add_argument("--run", type=Path, action="append", required=True,
                        help="包含 run_manifest.json 的完整主管线审核目录，可重复")
    parser.add_argument("--document", type=Path, required=True, help="现有 DOCX、Markdown 或 TXT 稿件")
    parser.add_argument("--out-dir", type=Path, required=True, help="新的核对结果目录")
    args = parser.parse_args(argv)
    try:
        report = run(args.document, args.run, args.out_dir)
    except (ValueError, OSError) as exc:
        print(f"正文核对未完成。{_input_error(exc, args.document, args.run)}", file=sys.stderr)
        return 1
    if not any(batch["approved"] for batch in report["runs"]):
        print("所选批次没有通过审核的文献，暂时无法关联正文。请先确认 --run 目录和 review_ready.json，"
              "如有 review_queue.csv，可按其中的建议操作核对。", file=sys.stderr)
    print(json.dumps({**report["counts"], "status": report["status"], "scientific_approval": False,
                      "report": str((args.out_dir / "claim_links.csv").resolve())}, ensure_ascii=False))
    return 0 if report["status"] == "matched" else 2


if __name__ == "__main__":
    raise SystemExit(main())
