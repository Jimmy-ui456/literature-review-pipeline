"""Traceable evidence cards and a fail-closed, human-reviewed synthesis boundary."""
from __future__ import annotations

import hashlib
import json
import os
import re
from collections.abc import Iterator
from copy import deepcopy
from pathlib import Path

from .claim_checks import ISSUE_TEXT, check_record_quantities, claim_id
from .core import PAGE_MARKER_RE, find_terms, key_for, keyword_hits, known_locator, record_fingerprint, split_sentences
from .jsonio import loads, read_bounded
from .models import Record
from .outputs import _atomic_text_writer, _atomic_write_text, _md_text, _write_csv, _write_json_array
from .quantities import QuantitySignal, classify_quantity_signal, quantity_candidates, readings
from .topics import KeywordTopic, Topic


def text_hash(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


_BIBLIOGRAPHY = ("year", "authors", "publication_types", "journal", "publisher", "article_number", "standard_numbers")
_LOCATORS = ("volume", "issue", "pages")


def _reference_fields(rec: Record) -> dict:
    """Use exactly the same bibliography for review and export, independent of network logs."""
    matched = [check for check in rec.identity_checks if check.get("status") == "matched"]
    canonical = next((c for c in matched if c.get("source") == "crossref"), matched[0] if matched else {})
    reference = {"title": rec.title, "doi": rec.doi, "pmid": rec.pmid,
                 "author_parts": canonical.get("remote_author_parts") or []}
    for field in _BIBLIOGRAPHY:
        reference[field] = canonical.get("remote_" + field) or getattr(rec, field)
    for field in _LOCATORS:
        reference[field] = known_locator(canonical.get("remote_" + field) or "") or known_locator(getattr(rec, field))
    return reference


def _reference_hash(reference: dict) -> str:
    return text_hash(json.dumps(reference, ensure_ascii=False, sort_keys=True, separators=(",", ":")))


# Bump manually whenever evidence-card extraction or interpretation changes.
# This stable version is part of every evidence ID; it is not a run timestamp.
EVIDENCE_EXTRACTOR_VERSION = "1.2.1"
_SHA256_RE = re.compile(r"[0-9a-f]{64}\Z", re.I)


def _card_id(topic_hash: str, record_hash: str, reference_hash: str, source: dict) -> str:
    material = {"topic_hash": topic_hash, "record_hash": record_hash, "reference_sha256": reference_hash}
    for key in ("source_kind", "source_text_sha256", "start", "end", "pages", "material_dependencies", "extractor_version"):
        material[key] = source[key]
    return text_hash(json.dumps(material, ensure_ascii=False, sort_keys=True, separators=(",", ":")))[:24]


def bound_review_reference(item: dict, topic_hash: str) -> bool:
    """Check the saved links only. This cannot authenticate a reviewer or re-read the original source."""
    if (not isinstance(item, dict) or item.get("topic_hash") != topic_hash
            or item.get("review_status", "approved") != "approved" or item.get("decision", "include") != "include"
            or item.get("role") not in ("primary", "background", "method")
            or any(not isinstance(item.get(k), str) or not item[k].strip() for k in ("title", "reviewer", "reason"))
            or not isinstance(item.get("record_hash"), str) or not _SHA256_RE.fullmatch(item["record_hash"])
            or not isinstance(item.get("claims"), list) or not item["claims"]):
        return False
    try:
        fields = ("title", "doi", "pmid", "author_parts", *_BIBLIOGRAPHY, *_LOCATORS)
        reference_hash = _reference_hash({key: item[key] for key in fields})
        rec = Record(title=item["title"], doi=item["doi"], pmid=item["pmid"], year=item["year"], authors=item["authors"])
        if (not (rec.doi or rec.pmid) or item["record_key"] != key_for(rec)
                or item["reference_sha256"] != reference_hash):
            return False
        for claim in item["claims"]:
            ids, evidence = claim["evidence_ids"], claim["evidence"]
            if (not isinstance(ids, list) or not ids or not isinstance(evidence, list)
                    or len(set(ids)) != len(ids) or ids != [card["id"] for card in evidence]
                    or not isinstance(claim["text"], str) or not claim["text"].strip()
                    or claim["kind"] not in ("qualitative", "quantitative")):
                return False
            for card in evidence:
                if (card["eligible"] is not True or card["reference_sha256"] != reference_hash
                        or card["id"] != _card_id(topic_hash, item["record_hash"], reference_hash, card)):
                    return False
    except (AttributeError, KeyError, TypeError, ValueError):
        return False
    return True


def _dependency_hash(value: object, label: str) -> str:
    if value is None or value == "":
        return ""
    if not isinstance(value, str) or not _SHA256_RE.fullmatch(value):
        raise ValueError(f"{label} must be a 64-character SHA-256 hex digest")
    return value.lower()


def _normalize_supplemental_dependencies(
    dependencies: list[dict[str, str]] | None,
) -> tuple[list[dict[str, str]], bool]:
    if dependencies is None:
        return [], True
    if not isinstance(dependencies, list):
        raise ValueError("supplemental_dependencies must be a list")
    normalized = []
    hashes_complete = True
    for index, dependency in enumerate(dependencies, 1):
        if not isinstance(dependency, dict):
            raise ValueError(f"supplemental dependency {index} must be an object")
        if not set(dependency).issubset({"role", "sha256"}):
            raise ValueError(f"supplemental dependency {index} accepts only role and sha256")
        role = dependency.get("role")
        if (not isinstance(role, str) or not re.fullmatch(r"[a-z][a-z0-9_.:-]{0,63}", role)
                or role in {"abstract", "body_pdf"}):
            raise ValueError(f"supplemental dependency {index} has an invalid material role")
        digest = _dependency_hash(dependency.get("sha256"), f"supplemental dependency {index} sha256")
        if not digest:
            hashes_complete = False
        normalized.append({"role": role, "sha256": digest})
    normalized.sort(key=lambda dependency: (dependency["role"], dependency["sha256"]))
    return normalized, hashes_complete


def build_evidence_cards(
    rec: Record,
    topic: Topic,
    *,
    supplemental_dependencies: list[dict[str, str]] | None = None,
) -> None:
    """Build cards bound to the source material and extraction version.

    Callers may declare necessary supplemental materials with explicit role and
    SHA-256 values. A missing declared hash keeps PDF-derived cards ineligible.
    The normal CLI computes these hashes from files in its explicit local
    supplement manifest; it does not discover or download supplements.
    """
    rec.invalidate_evidence()
    rec.evidence = list(_generate_cards(rec, topic, supplemental_dependencies, EVIDENCE_EXTRACTOR_VERSION))


def _generate_cards(rec: Record, topic: Topic, supplemental_dependencies: list[dict[str, str]] | None,
                    version: str, selected: set[str] | None = None) -> Iterator[dict]:
    supplements, supplements_complete = _normalize_supplemental_dependencies(supplemental_dependencies)
    sources = []
    if rec.verified_abstract:
        sources.append(("verified_abstract", rec.verified_abstract, rec.identity_status == "verified"))
    elif rec.abstract:
        sources.append(("unverified_abstract", rec.abstract, False))
    if rec.results_excerpt:
        sources.append(("pdf_results", rec.results_excerpt,
                        rec.identity_status == "verified" and rec.pdf_identity_status == "matched"))
    if not sources:
        return
    topic_hash, record_hash = topic.fingerprint, record_fingerprint(rec)
    reference_hash = _reference_hash(_reference_fields(rec))
    input_blocked = bool(rec.input_conflicts)
    document_blocked = bool(rec.source_notices) or rec.relevance_status in ("excluded_document", "document_type_check")
    for kind, text, eligible in sources:
        source_text_hash = text_hash(text)
        if kind in {"verified_abstract", "unverified_abstract"}:
            material_dependencies = [{"role": "abstract", "sha256": source_text_hash}]
            dependencies_complete = True
            pdf_hash = ""
        else:
            pdf_hash = _dependency_hash(rec.pdf_sha256, "pdf_sha256")
            material_dependencies = [{"role": "body_pdf", "sha256": pdf_hash}, *supplements]
            dependencies_complete = bool(pdf_hash) and supplements_complete
        # Sentences arrive in source order. Advance the marker cursor even past
        # skipped short sentences, and retain every page crossed by a quotation.
        pdf_pages = rec.results_pages if kind == "pdf_results" else []
        markers = iter(())
        page_map_ok = True
        if kind == "pdf_results":
            locations = list(PAGE_MARKER_RE.finditer(text))
            observed = [int(m.group(1)) for m in locations]
            if pdf_pages and (not observed or observed[0] != pdf_pages[0]):
                observed.insert(0, pdf_pages[0])
            page_map_ok = (observed == pdf_pages and all(a < b for a, b in zip(observed, observed[1:]))
                           and len(locations) == len(re.findall(r"\[\[PAGE \d+]]", text)))
            if page_map_ok:
                markers = iter(locations)
            else:
                eligible = False
        marker = next(markers, None)
        page = pdf_pages[0] if pdf_pages and page_map_ok else None
        offset = 0
        for sentence in split_sentences(text):
            start = text.find(sentence, offset)
            if start < 0 or len(sentence) < 25:
                continue
            offset = start + len(sentence)
            while marker is not None and marker.start() <= start:
                page = int(marker.group(1))
                marker = next(markers, None)
            first_page = page
            pages = [page] if page else []
            while marker is not None and marker.start() < offset:
                page = int(marker.group(1))
                pages.append(page)
                marker = next(markers, None)
            pages = list(dict.fromkeys(pages))
            # Bind the location as well as the source. A new page map cannot
            # silently change the citation of an otherwise identical sentence.
            identity = _card_id(topic_hash, record_hash, reference_hash, {
                "source_kind": kind, "source_text_sha256": source_text_hash,
                "start": start, "end": offset, "pages": pages,
                "material_dependencies": material_dependencies, "extractor_version": version,
            })
            if selected is not None and identity not in selected:
                continue
            warning = ("请回查原文，核对数值对应的对象、对照、单位与条件。" if isinstance(topic, KeywordTopic)
                       else "同句出现不等于产量归属；需核对目标物、对照、单位和培养条件。")
            if not dependencies_complete:
                warning += " 材料依赖缺少有效SHA-256；此证据不得批准。"
            if not page_map_ok:
                warning += " PDF页码与原文标记不一致；此证据不得批准。"
            if input_blocked:
                warning += " 原始题录之间有冲突，须先核对，不能批准。"
            if document_blocked:
                warning += " 文献类型需核查，此证据不得批准。"
            yield {
                "id": identity, "source_kind": kind, "quote": sentence, "reference_sha256": reference_hash,
                "source_text_sha256": source_text_hash, "start": start, "end": offset,
                "pdf_sha256": rec.pdf_sha256 if kind == "pdf_results" else "",
                "material_dependencies": [dict(dependency) for dependency in material_dependencies],
                "extractor_version": version,
                "page_hint": first_page, "pages": pages, "section": "Results (heuristic)" if kind == "pdf_results" else "Abstract",
                "target_mentions": (keyword_hits(topic.products, sentence) if isinstance(topic, KeywordTopic)
                                    else find_terms(sentence, topic.products)),
                "quantity_candidates": quantity_candidates(sentence),
                "eligible": eligible and dependencies_complete and not (input_blocked or document_blocked), "warning": warning,
            }


def _current_evidence(rec: Record, topic: Topic, claims: list[dict]) -> bool:
    """Recheck only cited cards against the current record, including direct API use."""
    cited = {card["id"]: card for claim in claims for card in claim["evidence"]}
    version = next(iter(cited.values())).get("extractor_version")
    if not isinstance(version, str) or not version:
        return False
    # One extraction has one supplement set. The first dependency is the body
    # PDF, always rebuilt from the record. Abstract decisions are independent.
    pdf = next((card for card in cited.values() if card.get("source_kind") == "pdf_results"), None)
    supplements = None
    if pdf is not None:
        dependencies = pdf.get("material_dependencies")
        if not isinstance(dependencies, list) or not dependencies:
            return False
        supplements = dependencies[1:]
    try:
        remaining = set(cited)
        for expected in _generate_cards(rec, topic, supplements, version, remaining):
            card = cited[expected["id"]]
            # Additional reviewer annotations may coexist with generated fields.
            # JSON comparison distinguishes booleans from integer page offsets.
            if json.dumps({key: card[key] for key in expected}, sort_keys=True) != json.dumps(expected, sort_keys=True):
                return False
            remaining.remove(expected["id"])
            if not remaining:
                return True
    except (KeyError, ValueError, TypeError):
        return False
    return False


_AMBIGUOUS_REVIEW_NOTICE = "此人工审核标识对应 {count} 条候选记录，解决歧义前不能纳入或排除。"
_REVIEW_FILE_BYTES = 10 * 1024 * 1024
_TEMPLATE_TARGET_BYTES = 8 * 1024 * 1024
_TEMPLATE_MAX_DECISIONS = 25_000


def _review_identity_groups(records: list[Record]) -> dict[tuple[str, str], list[Record]]:
    groups: dict[tuple[str, str], list[Record]] = {}
    for rec in records:
        groups.setdefault((key_for(rec), record_fingerprint(rec)), []).append(rec)
    return groups


def _pending_decisions(records: list[Record]) -> Iterator[dict]:
    for (key, fingerprint), candidates in _review_identity_groups(records).items():
        decision = {"record_key": key, "record_hash": fingerprint, "decision": "pending",
                    "role": "primary", "reviewer": "", "reason": "", "claims": []}
        if len(candidates) > 1:
            decision["review_warning"] = _AMBIGUOUS_REVIEW_NOTICE.format(count=len(candidates))
        else:
            decision["reference_sha256"] = _reference_hash(_reference_fields(candidates[0]))
        yield decision


def review_template(records: list[Record], topic: Topic) -> dict:
    return {"schema_version": 1, "topic_hash": topic.fingerprint, "decisions": list(_pending_decisions(records))}


def _template_rows(decisions: Iterator[dict]) -> Iterator[bytes]:
    """Encode each v1 decision once at its final indent, including native line endings."""
    json_text = json.JSONEncoder(ensure_ascii=False, indent=2).encode
    newline = os.linesep.encode("ascii")
    indent = newline + b"      "
    separator = b"," + indent
    opening, closing = b"    {" + indent, newline + b"    }"
    # Keys come from the fixed v1 fields in _pending_decisions. Cache only
    # those labels, never identifiers, comments or other record data.
    labels = {}
    for decision in decisions:
        if not decision:
            yield b"    {}"
            continue
        fields = [opening]
        for key, value in decision.items():
            if key not in labels:
                labels[key] = json_text(key).encode("utf-8") + b": "
            if type(value) is str:
                token = json_text(value).encode("utf-8")
            elif type(value) is list and not value:
                token = b"[]"
            else:
                token = json_text(value).encode("utf-8").replace(b"\n", indent)
            fields.extend((labels[key], token, separator))
        fields[-1] = closing
        yield b"".join(fields)


def _write_review_templates(out_dir: Path, records: list[Record], topic: Topic) -> list[dict]:
    """Keep the count and byte splits stable without serializing oversized files first."""
    from itertools import chain, islice

    payload = {"schema_version": 1, "topic_hash": topic.fingerprint, "decisions": []}
    empty = json.dumps(payload, ensure_ascii=False, indent=2).replace("\n", os.linesep).encode("utf-8")
    # Only the final field (the empty decisions array) changes across parts.
    prefix, suffix = empty.rsplit(b"[]", 1)
    newline = os.linesep.encode("ascii")
    start, end = prefix + b"[" + newline, newline + b"  ]" + suffix
    separator = b"," + newline

    def blocks(rows: list[bytes]) -> Iterator[tuple[bytes, int]]:
        size = (len(start) + sum(map(len, rows)) + (len(rows) - 1) * len(separator) + len(end)
                if rows else len(empty))
        if size <= _TEMPLATE_TARGET_BYTES:
            if not rows:
                yield empty, 0
                return
            pieces = [start]
            for row in rows:
                pieces.extend((row, separator))
            pieces[-1] = end
            yield b"".join(pieces), len(rows)
        elif len(rows) <= 1:
            raise ValueError("单项人工审阅模板超出大小限制，请检查记录标识符")
        else:
            middle = len(rows) // 2
            yield from blocks(rows[:middle])
            yield from blocks(rows[middle:])

    pending = _pending_decisions(records)
    parts = []
    rows = list(_template_rows(islice(pending, _TEMPLATE_MAX_DECISIONS)))
    while True:
        # Look ahead only far enough to name the file. Serialize the next
        # decision with its own batch, not while writing this one.
        carry = next(pending, None)
        for data, count in blocks(rows):
            index = len(parts) + 1
            split = carry is not None or index > 1 or count < len(rows)
            name = f"review_decisions.part-{index:06}.template.json" if split else "review_decisions.template.json"
            with _atomic_text_writer(out_dir / name, buffering=1024) as handle:
                handle.buffer.write(data)
            del data
            parts.append({"file": name, "decisions": count})
        if carry is None:
            return parts
        rows.clear()
        rows.extend(_template_rows(chain((carry,), islice(pending, _TEMPLATE_MAX_DECISIONS - 1))))


def read_review_file(path: Path) -> tuple[object, int]:
    raw = read_bounded(path, _REVIEW_FILE_BYTES, "人工审阅文件超过10MB")
    return loads(raw, diagnostic_keys=_REVIEW_DIAGNOSTIC_KEYS), len(raw)


def load_review_payload(path: Path) -> object:
    return read_review_file(path)[0]


class ReviewDecisionError(ValueError):
    """Position in the input decisions, independent of the screened record order."""

    def __init__(self, number: int, reason: str, claim: int | None = None, *, hint: str | None = None):
        super().__init__(reason)
        self.number = number
        self.claim = claim
        self.hint = hint

    def __reduce__(self):
        # ValueError.args keeps the original message expected by API clients.
        return type(self), (self.number, str(self), self.claim), self.__dict__

    def in_file(self, part: int, number: int | None = None) -> ValueError:
        position = self.number if number is None else number
        claim = "" if self.claim is None else f"第 {self.claim} 条结论，"
        return ValueError(f"第 {part} 份审阅文件，第 {position} 条决定，{claim}{self.hint or self}")


def review_decision_items(payload: object, topic: Topic) -> list[dict]:
    if (not isinstance(payload, dict) or type(payload.get("schema_version")) is not int
            or payload.get("schema_version") != 1
            or payload.get("topic_hash") != topic.fingerprint or not isinstance(payload.get("decisions"), list)):
        raise ValueError("人工审阅文件版本/课题哈希不匹配，不能跨课题沿用纳入决定")
    decisions = payload["decisions"]
    for number, decision in enumerate(decisions, 1):
        if not isinstance(decision, dict):
            raise ReviewDecisionError(number, "人工审阅 decisions 必须为对象数组")
        if decision.get("decision") not in ("pending", "include", "exclude"):
            raise ReviewDecisionError(number, "decision 只能是 pending/include/exclude")
    return decisions


_NO_REVIEW_PAYLOAD = object()


def apply_review_decisions(records: list[Record], topic: Topic, path: Path | None = None, *,
                           payload: object = _NO_REVIEW_PAYLOAD, checks: list[dict] | None = None) -> list[dict]:
    if path is not None and payload is not _NO_REVIEW_PAYLOAD:
        raise ValueError("人工审阅仅可提供文件路径或已读取的内容")
    if path is not None or payload is not _NO_REVIEW_PAYLOAD:
        from .batch_notices import link_batch_notices
        link_batch_notices(records, use_checks=True)
    by_id = _review_identity_groups(records)
    for candidates in by_id.values():
        ambiguous = len(candidates) > 1
        for rec in candidates:
            rec.review_status = "blocked_ambiguous_identity" if ambiguous else "pending"
            rec.review_notes = _AMBIGUOUS_REVIEW_NOTICE.format(count=len(candidates)) if ambiguous else ""
    if path is not None:
        payload = load_review_payload(path)
    if payload is _NO_REVIEW_PAYLOAD:
        return []
    seen: set[tuple[str, str]] = set()
    approved: list[dict] = []
    reports = []
    # A malformed later decision must not leave earlier rows approved in memory.
    changes: list[tuple[Record, str, str]] = []
    for number, decision in enumerate(review_decision_items(payload, topic), 1):
        identity = (decision.get("record_key", ""), decision.get("record_hash", ""))
        if any(not isinstance(x, str) for x in identity) or identity not in by_id:
            raise ReviewDecisionError(number, "人工审阅记录重复、不存在或元数据已变更；请重新生成模板")
        label = decision.get("decision")
        candidates = by_id[identity]
        if len(candidates) != 1:
            continue
        if identity in seen:
            raise ReviewDecisionError(number, "人工审阅记录重复、不存在或元数据已变更；请重新生成模板")
        seen.add(identity)
        if label == "pending":
            continue
        rec = candidates[0]
        for field in ("reviewer", "reason"):
            if not isinstance(decision.get(field), str) or not decision[field].strip():
                raise ReviewDecisionError(number, f"人工决定缺少 {field}")
        notes = f"{decision['reviewer']}: {decision['reason']}"
        if label == "exclude":
            changes.append((rec, "excluded_by_reviewer", notes))
            continue
        if rec.identity_status != "verified" or rec.source_notices or rec.input_conflicts:
            changes.append((rec, "blocked_identity", notes))
            continue
        role = decision.get("role")
        if role not in ("primary", "background", "method"):
            raise ReviewDecisionError(number, "role 必须为 primary/background/method")
        if (rec.relevance_status in ("excluded_document", "document_type_check")
                or (role == "primary" and rec.relevance_status == "background_review")):
            changes.append((rec, "blocked_document_type", notes))
            continue
        reference = _reference_fields(rec)
        reference_hash = _reference_hash(reference)
        if decision.get("reference_sha256") != reference_hash:
            changes.append((rec, "blocked_evidence", notes))
            continue
        cards, duplicate_ids = {}, set()
        for card in rec.evidence:
            card_id = card.get("id")
            if not isinstance(card_id, str) or not card_id.strip():
                continue
            if card_id in cards:
                duplicate_ids.add(card_id)
            cards[card_id] = card
        claims = decision.get("claims")
        if not isinstance(claims, list) or not claims:
            changes.append((rec, "blocked_evidence", notes))
            continue
        checked_claims = []
        for index, claim in enumerate(claims, 1):
            if not isinstance(claim, dict) or not isinstance(claim.get("text"), str) or not claim["text"].strip():
                raise ReviewDecisionError(number, "每项 claim 必须有人工填写的 text", index)
            ids = claim.get("evidence_ids")
            if (not isinstance(ids, list) or not ids
                    or any(not isinstance(i, str) or i in duplicate_ids or i not in cards
                           or cards[i].get("eligible") is not True
                           or cards[i].get("reference_sha256") != reference_hash for i in ids)
                    or len(set(ids)) != len(ids)):
                changes.append((rec, "blocked_evidence", notes))
                break
            if claim.get("kind") not in ("qualitative", "quantitative"):
                raise ReviewDecisionError(number, "claim.kind 必须为 qualitative/quantitative", index)
            quantity_signal = classify_quantity_signal(claim["text"])
            if quantity_signal is QuantitySignal.NEEDS_REVIEW:
                raise ReviewDecisionError(number, "疑似数量表达需核对后才能批准", index)
            if claim["kind"] == "qualitative" and (quantity_signal is QuantitySignal.QUANTITATIVE
                                                  or readings(claim["text"])):
                raise ReviewDecisionError(number, "含定量信号的结论必须标为quantitative并填写完整context", index)
            if claim["kind"] == "qualitative" and "attribution" in claim:
                raise ReviewDecisionError(number, "仅定量结论可指定数值归属片段", index)
            if "attribution" in claim and not isinstance(claim["attribution"], dict):
                raise ReviewDecisionError(number, "attribution 必须是包含证据编号、对象和原文片段的对象", index)
            if claim["kind"] == "quantitative":
                context = claim.get("context")
                fields = context if isinstance(context, dict) else {}
                missing = [k for k in _REVIEW_CONTEXT_FIELDS
                           if not isinstance(fields.get(k), str) or not fields[k].strip()]
                if missing:
                    if isinstance(topic, KeywordTopic):
                        reason = ("定量结论须填写全部 context 字段。未报告写 not_reported，"
                                  "不适用写 not_applicable。字段为 " + ", ".join(_REVIEW_CONTEXT_FIELDS))
                        hint = "未报告写 not_reported，不适用写 not_applicable。"
                    else:
                        reason = ("定量 claim 必须填写产物、宿主、菌株、改造、对照、培养、培养基、指标、数值、"
                                  "单位、时间、规模和局限；缺失写 not_reported")
                        hint = "缺失写 not_reported。"
                    raise ReviewDecisionError(number, reason, index, hint=(
                        "定量结论须填写全部 context 字段。" + hint + "请补齐非空文本字段 " + ", ".join(missing)))
                if context["metric"] not in {"titer", "yield", "productivity", "conversion", "other"}:
                    raise ReviewDecisionError(number, "metric 必须区分 titer/yield/productivity/conversion/other", index)
            # Generated results can never be supplied by a decision file.
            checked = {k: v for k, v in claim.items() if k not in {"claim_id", "quantity_check", "evidence"}}
            checked.update(claim_id=claim_id(identity[1], claim), evidence=[cards[i] for i in ids])
            checked_claims.append(checked)
        else:
            if not _current_evidence(rec, topic, checked_claims):
                changes.append((rec, "blocked_evidence", notes))
                continue
            # Re-read only current, eligible cards. Keep the original review
            # atomic: an unresolved claim withholds the entire reference.
            check_record_quantities(checked_claims)
            _check_page_decimals(rec.results_excerpt, cards, checked_claims)
            _check_distinct_claims(checked_claims, number)
            blocked = any(c.get("quantity_check", {}).get("issues") for c in checked_claims)
            status = "blocked_quantity" if blocked else "approved"
            changes.append((rec, status, notes))
            item = {"record_key": identity[0], "record_hash": identity[1], "topic_hash": topic.fingerprint,
                    **reference, "reference_sha256": reference_hash, "role": role,
                    "reviewer": decision["reviewer"], "reason": decision["reason"],
                    "claims": checked_claims, "identity_checks": rec.identity_checks}
            if checks is not None:
                reports.extend(_claim_report(item, status))
            if not blocked:
                approved.append(item)
    for rec, status, notes in changes:
        rec.review_status, rec.review_notes = status, notes
    if checks is not None:
        checks.extend(reports)
    return deepcopy(approved)


# A number with its own decimal point on either side is a separate reading.
_PAGE_DECIMAL = re.compile(
    rf"(?<![\d.．])(?P<whole>\d+)\.\s+(?:{PAGE_MARKER_RE.pattern}\s*)+(?=\d+(?!\d|[.．]\d))"
)


def _check_page_decimals(text: str, cards: dict[str, dict], claims: list[dict]) -> None:
    """Veto clipped readings at a sentence break, never join pages into evidence."""
    if "[[PAGE " not in text:
        return
    # In "82. [page] 15%" the period separates cards. Either side can even
    # be too short for a card. Use the checked PDF text and original offsets.
    ends, starts = set(), set()
    for gap in _PAGE_DECIMAL.finditer(text):
        ends.add(gap.end("whole"))
        starts.add(gap.end())
    if not starts:
        return

    def clipped(match: dict) -> bool:
        card = cards[match["evidence_id"]]
        return card["source_kind"] == "pdf_results" and (
            card["start"] + match["start"] in starts or card["start"] + match["end"] in ends
        )

    for claim in claims:
        if check := claim.get("quantity_check"):
            valid = [m for m in check["matches"] if not clipped(m)]
            if len(valid) != len(check["matches"]):
                check["matches"] = valid
                if "page_split_reading" not in check["issues"]:
                    check["issues"].append("page_split_reading")


def _check_distinct_claims(claims: list[dict], number: int) -> None:
    submitted = set()
    for index, claim in enumerate(claims, 1):
        if claim["claim_id"] in submitted:
            raise ReviewDecisionError(number, "同一篇内重复提交了相同的结论和证据", index)
        submitted.add(claim["claim_id"])


_REVIEW_CONTEXT_FIELDS = (
    "product", "host", "strain", "intervention", "comparator", "cultivation",
    "medium", "metric", "value", "unit", "time", "scale", "limitations",
)
# Review events may quote schema names, never arbitrary user-entered keys.
_REVIEW_DIAGNOSTIC_KEYS = frozenset({
    "schema_version", "topic_hash", "decisions", "record_key", "record_hash", "reference_sha256",
    "decision", "role", "reviewer", "reason", "review_warning", "claims", "text", "kind", "evidence_ids",
    "context", "attribution", "evidence_id", *_REVIEW_CONTEXT_FIELDS,
})
_REVIEW_CLAIM_CSV_FIELDS = [
    "record_key", "title", "doi", "claim_index", "claim_id", "kind", "text", "role",
    *_REVIEW_CONTEXT_FIELDS, "context_json", "evidence_ids_json", "source_kinds_json", "evidence_json",
    "claim_json",
]

_CHECK_FIELDS = [
    "record_key", "doi", "claim_index", "claim_id", "review_status", "kind", "text", "value", "unit",
    "issues", "核对提示", "冲突字段", "需人工判读", "evidence_id", "source_kind", "pages", "section",
    "原句", "对应读数", "matches_json",
]


def _claim_report(item: dict, status: str) -> Iterator[dict]:
    """One line per claim/card association; never treat row count as paper count."""
    for index, claim in enumerate(item["claims"], 1):
        check = claim.get("quantity_check", {})
        context = claim.get("context") or {}
        issues = check.get("issues", [])
        for card in claim["evidence"]:
            matches = [m for m in check.get("matches", []) if m["evidence_id"] == card["id"]]
            yield {
                "record_key": item["record_key"], "doi": item["doi"], "claim_index": index,
                "claim_id": claim.get("claim_id", ""), "kind": claim["kind"], "text": claim["text"],
                "review_status": status, "value": context.get("value", "") if isinstance(context, dict) else "",
                "unit": context.get("unit", "") if isinstance(context, dict) else "",
                "issues": " | ".join(issues), "核对提示": "，".join(ISSUE_TEXT[k] for k in issues),
                "冲突字段": "、".join(check.get("conflicting_fields", [])),
                "需人工判读": "、".join(check.get("unchecked_fields", [])),
                "evidence_id": card["id"], "source_kind": card["source_kind"],
                "pages": ",".join(map(str, card.get("pages", []))), "section": card.get("section", ""),
                "原句": card["quote"], "对应读数": " | ".join(m["reading"] for m in matches),
                "matches_json": _review_json(matches),
            }


def _review_output_projection(approved: list[dict]) -> dict:
    """Build shared claim rows while retaining the approved JSON objects unchanged."""
    projected_items = []
    projected_claims = []
    for item in approved:
        item_claims = []
        for claim_index, claim in enumerate(item.get("claims", []), 1):
            row = {
                "item": item,
                "claim": claim,
                "claim_index": claim_index,
                "has_context": "context" in claim,
                "context": claim.get("context"),
                "evidence": claim.get("evidence", []),
            }
            item_claims.append(row)
            projected_claims.append(row)
        projected_items.append({"item": item, "claims": item_claims})
    return {"approved": approved, "items": projected_items, "claims": projected_claims}


def _review_display(value: object) -> str:
    if isinstance(value, str):
        return value
    if value is None:
        return "null"
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _review_json(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


# Only the separate reader file uses this order. The original cards also appear
# in checksummed record snapshots and in the evidence attached to approved claims.
_READER_FIELDS = (
    "id", "source_kind", "eligible", "warning", "quote",
    "section", "page_hint", "pages", "start", "end", "target_mentions", "quantity_candidates",
    "extractor_version", "reference_sha256", "source_text_sha256", "pdf_sha256", "material_dependencies",
)
_READER_KEYS = frozenset(_READER_FIELDS)


def _reader_labels() -> Iterator[tuple[str, str]]:
    """Keep source and eligibility together, and group each pair of offsets."""
    for index, key in enumerate(_READER_FIELDS):
        if not index:
            prefix = "        "
        elif key in {"eligible", "page_hint", "pages", "end"}:
            prefix = ", "
        else:
            prefix = ",\n        "
        yield key, prefix + json.dumps(key) + ": "


_READER_LABELS = tuple(_reader_labels())


def _write_card_reader(path: Path, records: list[Record]) -> None:
    # Keep the original bytes for mixed, extended or legacy schemas. Never
    # project a card onto a smaller set of fields.
    def standard(cards: list[dict]) -> bool:
        return type(cards) is list and all(type(card) is dict and card.keys() == _READER_KEYS for card in cards)

    populated = False
    for rec in records:
        if not standard(rec.evidence):
            _write_json_array(path, (
                {"record_key": key_for(row), "record_hash": record_fingerprint(row), "cards": row.evidence}
                for row in records
            ))
            return
        if rec.evidence:
            populated = True

    encode = json.JSONEncoder(ensure_ascii=False, allow_nan=False).encode

    def item(value: object) -> str:
        # Integer offsets and long sequences of page numbers are common.
        return str(value) if type(value) is int else encode(value)

    def field(value: object) -> str:
        if value is None:
            return "null"
        if type(value) is list:
            if not value:
                return "[]"
            if len(value) > 1:
                return "[\n          " + ",\n          ".join(map(item, value)) + "\n        ]"
        return item(value)

    # A single record can contain thousands of cards. Retain only one
    # formatted card and give each of its readings and dependencies a line.
    # The text layer already batches small writes. Keep the underlying buffer
    # small and avoid translating a second copy of each formatted card.
    # With no cards, retain the original platform-dependent JSON bytes.
    with _atomic_text_writer(path, buffering=1024, newline="\n" if populated else None) as handle:
        handle.write("[")
        for index, rec in enumerate(records):
            handle.write(",\n" if index else "\n")
            handle.write(f'  {{\n    "record_key": {encode(key_for(rec))},\n'
                         f'    "record_hash": {encode(record_fingerprint(rec))},\n    "cards": [')
            for number, card in enumerate(rec.evidence):
                if number:
                    handle.write(",")
                handle.write("\n      {\n")
                handle.write("".join(label + field(card[key]) for key, label in _READER_LABELS))
                handle.write("\n      }")
            if rec.evidence:
                handle.write("\n    ")
            handle.write("]\n  }")
        handle.write("\n]" if records else "]")


def write_review_bundle(out_dir: Path, records: list[Record], topic: Topic, approved: list[dict], *,
                        checks: list[dict] | None = None) -> list[dict]:
    projection = _review_output_projection(approved)
    templates = _write_review_templates(out_dir, records, topic)
    _write_json_array(out_dir / "review_ready.json", projection["approved"])
    rows = checks if checks is not None else (row for item in approved for row in _claim_report(item, "approved"))
    _write_csv(out_dir / "review_claim_checks.csv", rows, _CHECK_FIELDS)
    _write_card_reader(out_dir / "evidence_cards.json", records)
    _write_csv(out_dir / "identity_audit.csv", (
        {"title": rec.title, "doi": rec.doi, "pmid": rec.pmid, "identity_status": rec.identity_status,
         "relevance_status": rec.relevance_status, "review_status": rec.review_status,
         "checks": json.dumps(rec.identity_checks, ensure_ascii=False)} for rec in records
    ), ["title", "doi", "pmid", "identity_status", "relevance_status", "review_status", "checks"])
    lines = [f"# {_md_text(topic.name)}：人工审阅通过的写作材料", "",
             "本文件不是自动生成的综述。身份核验只证明数据库记录相符，不证明实验可重复；人工结论仍须负责任地审核。", "",
             "本投影保留输入字段，不验证科学事实或推断材料等级；摘要证据不会因导出而升级为正文证据。CSV按claim逐行导出，不代表独立研究计数。", "",
             f"研究问题：{_md_text(topic.question)}", "", f"通过门禁：{len(approved)} 篇。", ""]
    if not approved:
        lines.append("尚无可用于写作的已审阅证据。请填写人工审阅模板；不要将候选表直接用作参考文献。")
    for projected_item in projection["items"]:
        item = projected_item["item"]
        lines.extend([
            f"## {_md_text(_review_display(item.get('title', '')))}", "",
            f"DOI：{_md_text(_review_display(item.get('doi', '')))}；PMID：{_md_text(_review_display(item.get('pmid', '')))}；用途：{_md_text(_review_display(item.get('role', '')))}", "",
        ])
        for row in projected_item["claims"]:
            claim = row["claim"]
            lines.extend([
                f"### Claim {row['claim_index']}（{_md_text(_review_display(claim.get('kind', '')))}）", "",
                "人工结论：" + _md_text(_review_display(claim.get("text", ""))), "",
            ])
            if claim.get("claim_id"):
                lines.extend(["结论编号 " + _md_text(claim["claim_id"]), ""])
            if check := claim.get("quantity_check"):
                lines.extend(["数值对应只按原文核对，科学含义仍需人工判断。", ""])
                if check["unchecked_fields"]:
                    lines.extend(["需人工判读的字段 " + _md_text("、".join(check["unchecked_fields"])), ""])
                for m in check["matches"]:
                    lines.append(f"- {_md_text(m['reading'])} · {_md_text(m['evidence_id'])} "
                                 f"· 原句字符 [{m['start']}, {m['end']})")
                lines.append("")
            claim_metadata_fields = ("material_grade", "comparability")
            present_claim_metadata = [field for field in claim_metadata_fields if field in claim]
            if present_claim_metadata:
                lines.extend(["Claim-level metadata：", ""])
                for field in present_claim_metadata:
                    lines.append(
                        f"- claim.{field}: {_md_text(_review_display(claim[field]))}"
                    )
                lines.append("")
            context = row["context"]
            if not row["has_context"]:
                lines.extend(["Context：未提供（输入对象中不存在 context 字段）。", ""])
            elif context is None:
                lines.extend(["Context：显式 null（输入值为 null）。", ""])
            elif isinstance(context, dict):
                if context:
                    lines.extend(["Context：", ""])
                else:
                    lines.extend(["Context：空对象（输入为 {}）。", ""])
                for field in _REVIEW_CONTEXT_FIELDS:
                    value = context.get(field, "字段未提供（输入中不存在该字段）")
                    lines.append(f"- {_md_text(field)}: {_md_text(_review_display(value))}")
                for field, value in context.items():
                    if field not in _REVIEW_CONTEXT_FIELDS:
                        lines.append(f"- {_md_text(_review_display(field))}: {_md_text(_review_display(value))}")
                lines.append("")
            else:
                lines.extend(["Context：", "", "- context_value: " + _md_text(_review_display(context)), ""])

            for evidence_index, card in enumerate(row["evidence"], 1):
                if not isinstance(card, dict):
                    lines.extend([f"来源证据 {evidence_index}：", "", _md_text(_review_display(card)), ""])
                    continue
                position_fields = ("page_hint", "pages", "section", "start", "end")
                position = "; ".join(
                    f"{field}={_review_display(card[field])}"
                    for field in position_fields if field in card
                ) or "输入未提供"
                lines.extend([
                    f"来源证据 {evidence_index}：", "",
                    f"- id: {_md_text(_review_display(card.get('id', '输入未提供')))}",
                    f"- source_kind: {_md_text(_review_display(card.get('source_kind', '输入未提供')))}",
                    f"- source_position: {_md_text(position)}",
                ])
                for field in ("material_grade", "comparability"):
                    if field in card:
                        lines.append(
                            f"- evidence.{field}: {_md_text(_review_display(card[field]))}"
                        )
                for field in ("extractor_version", "material_dependencies"):
                    if field in card:
                        lines.append(
                            f"- {field}: {_md_text(_review_display(card[field]))}"
                        )
                if "warning" in card:
                    lines.append(f"- warning: {_md_text(_review_display(card['warning']))}")
                lines.extend(["- 原句：", "", "> " + _md_text(_review_display(card.get("quote", "原句未提供"))), ""])
    _atomic_write_text(out_dir / "review_materials.md", "\n".join(lines) + "\n")
    claim_rows = []
    for row in projection["claims"]:
        item, claim = row["item"], row["claim"]
        context = row["context"]
        evidence = row["evidence"]
        context_fields = context if isinstance(context, dict) else {}
        claim_rows.append({
            "record_key": item.get("record_key", ""),
            "title": item.get("title", ""),
            "doi": item.get("doi", ""),
            "claim_index": row["claim_index"],
            "claim_id": claim.get("claim_id", ""),
            "kind": claim.get("kind", ""),
            "text": claim.get("text", ""),
            "role": item.get("role", ""),
            **{field: context_fields.get(field, "") for field in _REVIEW_CONTEXT_FIELDS},
            "context_json": _review_json(context) if row["has_context"] else "",
            "evidence_ids_json": _review_json(claim.get("evidence_ids", [])),
            "source_kinds_json": _review_json([
                card.get("source_kind") if isinstance(card, dict) else card for card in evidence
            ]),
            "evidence_json": _review_json(evidence),
            "claim_json": _review_json(claim),
        })
    _write_csv(out_dir / "review_claims.csv", claim_rows, _REVIEW_CLAIM_CSV_FIELDS)
    # Only the reviewed subset may enter a reference-manager interchange file.
    from .reference_export import write_references

    write_references(out_dir, approved)
    return templates
