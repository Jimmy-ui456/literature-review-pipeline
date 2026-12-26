"""Read-only evidence changes by paper. No quotations or review decisions in the output."""
from __future__ import annotations

import csv
import json
import re
from collections import Counter, defaultdict
from dataclasses import dataclass
from pathlib import Path

from .candidate_diff import _alert_note, _alerts, _check_reason, _identifiers, _paired_indices
from .evidence import _reference_fields, _reference_hash, text_hash
from .models import Record
from .outputs import checked_screen_rows, excel_safe

_ORDER = ("需核对编号", "证据有变化", "仅第一轮有证据", "仅第二轮有证据", "仅版本或校验变化", "两轮相同")
_COLUMNS = ("序号", "题名", "DOI", "PMID", "PMCID", "卡数", "可送审卡数", "原文页码", "提取版本")
_GROUPS = {
    "来源类型": ("source_kind",), "原句或顺序": ("quote",), "原文位置": ("start", "end"),
    "原文页码": ("pages", "page_hint"), "材料": ("source_text_sha256", "material_dependencies", "pdf_sha256"),
    "数值提示": ("quantity_candidates",), "课题词命中": ("target_mentions",), "送审资格": ("eligible",),
    "提取版本": ("extractor_version",), "书目校验值": ("reference_sha256",), "卡编号": ("id",),
}
_TECHNICAL = {"提取版本", "书目校验值", "卡编号"}
_ENCODER = json.JSONEncoder(ensure_ascii=False, sort_keys=True, separators=(",", ":"))


@dataclass(slots=True)
class _Summary:
    identifiers: dict[str, str]
    fields: tuple
    signatures: dict[str, str]
    alerts: str

    @property
    def has_cards(self) -> bool:
        # Rows without cards still carry identifiers and possible source alerts.
        return bool(self.signatures)


def _summarize(row: Record, index: int, topic_hash: str) -> _Summary:
    cards = row.evidence
    common = (index, row.title, row.doi, row.pmid, row.pmcid)
    if not cards:
        return _Summary(_identifiers(row), (*common, 0, 0, "", ""), {}, _alerts(row))
    seen, pages, versions = set(), set(), set()
    for card in cards:
        uid = card.get("id")
        locations = card.get("pages")
        version = card.get("extractor_version")
        if (not isinstance(uid, str) or not re.fullmatch("[0-9a-f]{24}", uid) or uid in seen
                or type(card.get("eligible")) is not bool or not isinstance(locations, list)
                or any(type(p) is not int or p < 1 for p in locations)
                or not isinstance(version, str) or not version.strip()
                or not isinstance(card.get("quote"), str) or not card["quote"].strip()):
            raise ValueError(f"第 {index} 条的证据卡异常或编号重复，请检查原输出")
        seen.add(uid)
        pages.update(locations)
        versions.add(version)
    # Compare each ordered sequence, not sets. Equal counts can hide changed
    # pages, eligibility swaps or repeated quotations from different places.
    signatures = {"课题": topic_hash, "引用书目": _reference_hash(_reference_fields(row))}
    for name, keys in _GROUPS.items():
        # These comparisons are local to this invocation. A single field
        # needs no additional per-card wrapper to preserve its order.
        values = ([card.get(keys[0]) for card in cards] if len(keys) == 1
                  else [[card.get(k) for k in keys] for card in cards])
        signatures[name] = text_hash(_ENCODER.encode(values))
    fields = (*common, len(cards), sum(c["eligible"] for c in cards),
              "、".join(map(str, sorted(pages))), "、".join(sorted(versions)))
    return _Summary(_identifiers(row), fields, signatures, _alerts(row))


def _snapshot(folder: Path, manifest: dict) -> list[_Summary]:
    # Use only evidence embedded in the checksummed screened rows. These
    # summaries are never passed back as Records to screening or approval.
    data = checked_screen_rows(folder, manifest)
    return [_summarize(Record.from_dict(item), i, manifest["topic_hash"]) for i, item in enumerate(data, 1)]


def write_evidence_comparison(path: Path, runs: list[tuple[Path, dict]]) -> Counter:
    first, second = (_snapshot(folder, info) for folder, info in runs)
    groups = defaultdict(list)
    a, b = ([r.identifiers for r in batch] for batch in (first, second))
    for i, j, ambiguous in _paired_indices(a, b):
        old = first[i] if i is not None else None
        new = second[j] if j is not None else None
        if not ((old and old.has_cards) or (new and new.has_cards)):
            continue
        changes, reason = [], ""
        if ambiguous:
            label = "需核对编号"
            reason = _check_reason(a[i] if i is not None else b[j])
        elif not old or not old.has_cards:
            label = "仅第二轮有证据"
        elif not new or not new.has_cards:
            label = "仅第一轮有证据"
        else:
            changes = [k for k, v in old.signatures.items() if new.signatures[k] != v]
            if not changes:
                label = "两轮相同"
            elif _TECHNICAL.issuperset(changes):
                label = "仅版本或校验变化"
            else:
                label = "证据有变化"
        reason += _alert_note(old.alerts if old else "", new.alerts if new else "")
        groups[label].append(("、".join(changes), reason, old, new))

    blank = ("",) * len(_COLUMNS)
    with path.open("x", encoding="utf-8-sig", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(["变化", "变化字段", "核对原因", *(s + k for s in ("第一轮", "第二轮") for k in _COLUMNS)])
        for label in _ORDER:
            for changes, reason, old, new in groups[label]:
                fields = (*(old.fields if old else blank), *(new.fields if new else blank))
                writer.writerow([label, changes, reason, *(excel_safe(v) if v else v for v in fields)])
    return Counter({label: len(groups[label]) for label in _ORDER})
