"""Deterministic claim checks. A text match is not a judgement of scientific support."""
from __future__ import annotations

import hashlib
import json
import re
from collections import Counter

from .quantities import SCORE_METRICS, normalize_scientific_text, reading_key, readings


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
    "unverified_qualifier": "原句未明确给出结论中的指标、组别或数据集划分",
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
_NAME = r"(?:[A-Z0-9][A-Za-z0-9_-]{0,35}|[a-z]|[a-z]{1,18}[-_]?\d{1,6})"
_LABEL = re.compile(
    r"(?:(?<![A-Za-z0-9_])(?P<en>(?i:model|group|data[ -]?set|device|sample|sensor|strain|condition))"
    r"(?:\s*[-_:]\s*|\s+)|(?P<zh>模型|数据集|设备|样品|传感器|菌株|条件|组别|组)\s*[-_:]?\s*)"
    rf"(?P<name>{_NAME})(?![A-Za-z0-9_%]|\.\d)"
    rf"|(?<![A-Za-z0-9_])(?P<prefix>{_NAME})\s*(?P<suffix>组|模型|数据集|设备|样品|传感器|菌株)"
)
_CODE = re.compile(r"(?<![A-Za-z0-9_])(?:[A-Za-z]{2,20}[-_]?\d{1,6})(?:[-_.][A-Za-z0-9]{1,12})?(?![A-Za-z0-9_])")
_OTHER_VALUE = r"(?<![A-Za-z0-9_.])[-+−]?(?:\d+(?:\.\d+)?|\.\d+)(?![A-Za-z0-9_]|\.\d)"
_LIST_SEP = r"\s*(?:[,，、]|and|or|vs\.?|versus|和|与|及|或)\s*"
_LEFT_VALUE = re.compile(rf"{_OTHER_VALUE}{_LIST_SEP}$", re.I)
_RIGHT_VALUE = re.compile(rf"{_LIST_SEP}{_OTHER_VALUE}", re.I)
_BETWEEN_VALUES = re.compile(_LIST_SEP, re.I)
_ZH = {"模型": "model", "数据集": "dataset", "设备": "device", "样品": "sample",
       "传感器": "sensor", "菌株": "strain", "条件": "condition", "组别": "group", "组": "group"}
_QUALIFIERS = {
    "metric": {
        **SCORE_METRICS,
        "titer": r"\btit(?:er|re)\b|效价", "yield": r"\byield\b|得率|收率",
        "productivity": r"\bproductivity\b|生产强度", "conversion": r"\bconversion\b|转化率",
    },
    "split": {
        name: rf"\b{term}[ -](?:set|split|data|accuracy|precision|recall|F1|AUC|AUROC|loss|score|performance)\b|{zh}"
        for name, term, zh in (("test", "test(?:ing)?", "测试集"), ("validation", "validation", "验证集"),
                               ("train", "train(?:ing)?", "训练集"))
    },
    "arm": {"control": r"\bcontrol (?:group|arm)\b|对照组", "treatment": r"\btreatment (?:group|arm)\b|处理组|实验组"},
}


def _labels(text: str) -> dict[str, set[str]]:
    result: dict[str, set[str]] = {}
    for match in _LABEL.finditer(text):
        key = (match["en"] or _ZH[match["zh"] or match["suffix"]]).lower().replace(" ", "").replace("-", "")
        result.setdefault(key, set()).add(match["name"] or match["prefix"])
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


def _context_checks(text: str, quote: str, context: dict, local: set) -> tuple[list, list, list, bool]:
    conflicts, unchecked, missing = [], [], []
    text, quote = normalize_scientific_text(text), normalize_scientific_text(quote)
    given, source = _labels(text), _labels(quote)
    ambiguous = any(len(labels) > 1 for group in (given, source) for labels in group.values())
    for kind, labels in given.items():
        if source.get(kind) != labels:
            conflicts.append(kind)
    # Alphanumeric product/model codes can appear without a label. Require
    # the same complete code, never a substring (for example X-10 vs X-100).
    if set(_CODE.findall(text)) - set(_CODE.findall(quote)):
        conflicts.append("identifier")
    for field, names in _QUALIFIERS.items():
        expected = {k for k, pattern in names.items() if re.search(pattern, text, re.I)}
        present = {k for k, pattern in names.items() if re.search(pattern, quote, re.I)}
        if field in ("arm", "split") and max(len(expected), len(present)) > 1:
            ambiguous = True
        if expected and present and expected != present:
            conflicts.append(field)
        if expected and not present:
            missing.append(field)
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
            if any(r.key not in local for r in values):
                conflicts.append(field)
        elif not _contains(quote, value):
            (conflicts if _contains(text, value) else unchecked).append(field)
    return conflicts, unchecked, missing, ambiguous


def _dimension(key: tuple[str, str]) -> str:
    value, unit = key
    if unit:
        return unit
    if value.lower().startswith(("n", "p", "r")):
        return "statistic:" + value[0].lower()
    return "ratio" if ":" in value else "unitless"


def _shared_value(text: str, values: list) -> bool:
    """A bare neighbour in '0.81 and 0.92' or '82.1 and 92.1%' also needs an owner."""
    for i, reading in enumerate(values):
        start = values[i - 1].end if i else 0
        end = values[i + 1].start if i + 1 < len(values) else len(text)
        if (i and _dimension(values[i - 1].key) == "unitless" and reading.key[1]
                and _BETWEEN_VALUES.fullmatch(text, start, reading.start)):
            return True
        if (_LEFT_VALUE.search(text[max(start, reading.start - 64):reading.start])
                or _RIGHT_VALUE.match(text[reading.end:min(reading.end + 64, end)])):
            return True
    return False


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
    keys = {r.key for r in claim}
    if primary not in keys:
        issues.append("context_value_or_unit_not_in_claim")
    available = set()
    units = Counter()
    targets = []
    for uid, quote, offset in sources:
        values = readings(quote)
        local = {r.key for r in values}
        available.update(local)
        units.update(_dimension(r.key) for r in values)
        if primary in local:
            targets.append((quote, local, values))
        for r in values:
            if r.key in keys:
                result["matches"].append({"evidence_id": uid, "reading": r.text,
                                          "start": r.start + offset, "end": r.end + offset,
                                          "primary": r.key == primary})
    if not targets:
        issues.append("context_value_or_unit_not_in_quote")
    if keys - available:
        issues.append("numeric_hint_not_in_evidence_quote")
    if (any(units[_dimension(key)] > 1 for key in keys)
            or any(n > 1 for n in Counter(_dimension(r.key) for r in claim).values())
            or _shared_value(text, claim)):
        issues.append("ambiguous_attribution")
    if len(targets) == 1:
        quote, local, values = targets[0]
        if (keys & available) - local:
            issues.append("unlinked_condition")
        conflicts, unchecked, missing, ambiguous = _context_checks(text, quote, context, local)
        if (ambiguous or _shared_value(quote, values)) and "ambiguous_attribution" not in issues:
            issues.append("ambiguous_attribution")
        if conflicts:
            result["conflicting_fields"] = sorted(set(conflicts))
            issues.append("subject_or_condition_mismatch")
        if missing:
            issues.append("unverified_qualifier")
        result["unchecked_fields"] = sorted(set(unchecked + missing))
    return result
