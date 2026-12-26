"""Deterministic claim checks. A text match is not a judgement of scientific support."""
from __future__ import annotations

import hashlib
import json
import re
from collections import Counter

from .quantities import normalize_scientific_text, reading_key, readings


def claim_id(record_hash: str, claim: dict) -> str:
    """Bind the author-supplied content and current card IDs, not row numbers or generated checks."""
    payload = {key: claim[key] for key in ("kind", "text", "context", "attribution") if key in claim}
    payload.update(record_hash=record_hash, evidence_ids=sorted(claim["evidence_ids"]))
    raw = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]


ISSUE_TEXT = {
    "ambiguous_quantity": "检查疑似不完整的数值、计量单位或科学计数法",
    "context_value_or_unit_not_in_claim": "结论未写出所填的完整数值和单位，核对正负号、范围与误差",
    "context_value_or_unit_not_in_quote": "同一条原文读数中找不到所填数值和单位",
    "numeric_hint_not_in_evidence_quote": "结论中的读数与所引原文不一致",
    "ambiguous_attribution": "有多组可能混淆的读数，请指明对象和原文片段",
    "invalid_attribution": "请用本条结论所引的证据卡和原句中唯一、完整的片段定位对象",
    "subject_or_condition_mismatch": "对象、组别、指标或条件不对应，回查结论和原句",
    "unlinked_condition": "主要读数和其他读数分散在不同证据中，请拆开核对",
}
_UNSPECIFIED = {"not_reported", "not_applicable", "not_checked", "source_unavailable"}
_LITERAL_FIELDS = ("subject", "group", "model", "dataset", "split", "condition", "metric_name")
_CONTEXT_FIELDS = (
    "product", "host", "strain", "intervention", "comparator", "cultivation", "medium", "time", "scale",
    "target_material", "protected_material", "composition", "chemistry", "temperature", "duration", "geometry",
)
# Explicit labels only. Do not infer ownership from word distance, especially
# when the label is missing or there are several possible owners.
_LABEL = re.compile(
    r"(?:(?<![A-Za-z0-9_])(?P<en>(?i:model|group|dataset|device|sample|sensor|strain|condition))\s+"
    r"|(?P<zh>模型|数据集|设备|样品|传感器|菌株|条件|组别)\s*)"
    r"(?P<name>[A-Z0-9][A-Za-z0-9_-]{0,35})(?![A-Za-z0-9_%])"
    r"|(?<![A-Za-z0-9_])(?P<group>[A-Z0-9]+)\s*组"
)
_ZH = {"模型": "model", "数据集": "dataset", "设备": "device", "样品": "sample",
       "传感器": "sensor", "菌株": "strain", "条件": "condition", "组别": "group"}
_QUALIFIERS = {
    "metric": {
        "accuracy": r"\baccuracy\b|准确率", "precision": r"\bprecision\b|精确率|查准率",
        "recall": r"\brecall\b|召回率|查全率", "f1": r"\bf1(?:[- ]score)?\b|F1分数",
        "titer": r"\btit(?:er|re)\b|效价", "yield": r"\byield\b|得率|收率",
        "productivity": r"\bproductivity\b|生产强度", "conversion": r"\bconversion\b|转化率",
    },
    "split": {
        "test": r"\btest(?:ing)?[ -](?:set|split|data|accuracy|loss|score|performance)\b|测试集",
        "validation": r"\bvalidation[ -](?:set|split|data|accuracy|loss|score|performance)\b|验证集",
        "train": r"\btrain(?:ing)?[ -](?:set|split|data|accuracy|loss|score|performance)\b|训练集",
    },
    "arm": {"control": r"\bcontrol (?:group|arm)\b|对照组", "treatment": r"\btreatment (?:group|arm)\b|处理组|实验组"},
}


def _labels(text: str) -> dict[str, set[str]]:
    result: dict[str, set[str]] = {}
    for match in _LABEL.finditer(normalize_scientific_text(text)):
        key = (match["en"] or _ZH.get(match["zh"], "group")).lower()
        result.setdefault(key, set()).add(match["name"] or match["group"])
    return result


def _contains(text: str, value: str) -> bool:
    value = " ".join(normalize_scientific_text(value).split())
    if not value:
        return False
    left = r"(?<![A-Za-z0-9_])" if value[0].isascii() and value[0].isalnum() else ""
    right = r"(?![A-Za-z0-9_])" if value[-1].isascii() and value[-1].isalnum() else ""
    return re.search(left + re.escape(value) + right, " ".join(normalize_scientific_text(text).split())) is not None


def _excerpt(card: dict, attribution: dict, text: str) -> tuple[str, int] | None:
    """Resolve a unique literal span, without turning the tail of a number into evidence."""
    fragment, subject = attribution.get("excerpt"), attribution.get("subject")
    if not all(isinstance(s, str) and s.strip() for s in (fragment, subject)):
        return None
    quote = card["quote"]
    start = quote.find(fragment)
    if start < 0 or quote.find(fragment, start + 1) >= 0:
        return None
    end = start + len(fragment)
    if ((start and re.fullmatch(r"[A-Za-z0-9_]{2}", quote[start - 1:start + 1]))
            or re.fullmatch(r"[A-Za-z0-9_]{2}", quote[end - 1:end + 1])):
        return None
    if not _contains(text, subject) or not _contains(fragment, subject) or not re.search(r"[^\W\d_]", subject):
        return None
    if any(r.start < start < r.end or r.start < end < r.end for r in readings(quote)):
        return None
    return fragment, start


def _context_checks(text: str, quote: str, context: dict) -> tuple[list[str], list[str], bool]:
    conflicts, unchecked = [], []
    given, source = _labels(text), _labels(quote)
    ambiguous = any(len(labels) > 1 for group in (given, source) for labels in group.values())
    for kind, labels in given.items():
        if source.get(kind) != labels:
            conflicts.append(kind)
    for field, names in _QUALIFIERS.items():
        expected = {k for k, pattern in names.items() if re.search(pattern, text, re.I)}
        present = {k for k, pattern in names.items() if re.search(pattern, quote, re.I)}
        if field in ("arm", "split") and max(len(expected), len(present)) > 1:
            ambiguous = True
        if expected and present and expected != present:
            conflicts.append(field)
        if field == "metric" and context.get("metric") in names and any(
                labels and context["metric"] not in labels for labels in (expected, present)):
            conflicts.append(field)
    for field in (*_LITERAL_FIELDS, *_CONTEXT_FIELDS):
        if field not in context:
            continue
        value = context[field]
        if not isinstance(value, str) or not value.strip():
            conflicts.append(field)
            continue
        if value in _UNSPECIFIED:
            continue
        if field in _LITERAL_FIELDS:
            if not (_contains(text, value) and _contains(quote, value)):
                conflicts.append(field)
            continue
        # Legacy notes may be prose, translations or interpretations. Expose
        # them as unchecked rather than asserting a semantic equivalence.
        values = readings(value)
        if values:
            keys = {r.key for r in readings(quote)}
            if any(r.key not in keys for r in values):
                conflicts.append(field)
        elif not _contains(quote, value):
            (conflicts if _contains(text, value) else unchecked).append(field)
    return conflicts, unchecked, ambiguous


def check_quantities(text: str, context: dict, cards: list[dict], attribution: dict | None = None) -> dict:
    """Check the claim, its structured reading, and only its explicitly cited cards.

    Offsets in matches are relative to the complete, unchanged card quotation.
    A reviewer can narrow a multi-arm quotation; never pick a convenient number
    from a second arm, an unrelated card or a unit conversion.
    """
    issues: list[str] = []
    result = {"issues": issues, "matches": [], "conflicting_fields": [], "unchecked_fields": []}
    if attribution is not None:
        selected = [card for card in cards if isinstance(attribution, dict)
                    and card["id"] == attribution.get("evidence_id")]
        if len(selected) != 1 or not (span := _excerpt(selected[0], attribution, text)):
            issues.append("invalid_attribution")
            return result
        sources = [(selected[0]["id"], *span)]
    else:
        sources = [(card["id"], card["quote"], 0) for card in cards]
    claim = readings(text)
    unit = context["unit"].strip()
    primary = reading_key(context["value"], "" if unit == "not_applicable" else unit)
    if primary not in {r.key for r in claim}:
        issues.append("context_value_or_unit_not_in_claim")
    keys = {r.key for r in claim}
    available = set()
    units = Counter()
    targets = []
    for uid, quote, offset in sources:
        values = readings(quote)
        local = {r.key for r in values}
        available.update(local)
        units.update(r.key[1] for r in values)
        if primary in local:
            targets.append((quote, local))
        for r in values:
            if r.key in keys:
                result["matches"].append({"evidence_id": uid, "reading": r.text,
                                          "start": r.start + offset, "end": r.end + offset,
                                          "primary": r.key == primary})
    if not targets:
        issues.append("context_value_or_unit_not_in_quote")
    if keys - available:
        issues.append("numeric_hint_not_in_evidence_quote")
    if any(units[u] > 1 for _, u in keys) or any(n > 1 for n in Counter(r.key[1] for r in claim).values()):
        issues.append("ambiguous_attribution")
    if len(targets) == 1:
        quote, local = targets[0]
        if (keys & available) - local:
            issues.append("unlinked_condition")
        conflicts, unchecked, ambiguous = _context_checks(text, quote, context)
        if ambiguous and "ambiguous_attribution" not in issues:
            issues.append("ambiguous_attribution")
        if conflicts:
            result["conflicting_fields"] = sorted(set(conflicts))
            issues.append("subject_or_condition_mismatch")
        result["unchecked_fields"] = unchecked
    return result
