"""Compare two retained lists by explicit identifiers, without reusing any trust decisions."""
from __future__ import annotations

import csv
import re
from collections import Counter, defaultdict
from pathlib import Path

from .article_ids import valid_pmid
from .core import _retracted_type, norm_doi
from .models import SOURCE_QUARANTINE, BibliographyRow, Record
from .outputs import excel_safe
from .review_queue import _SOURCE_GROUPS, publication_group
from .source_notices import distinct_links, incomplete_notices, source_withdrawal, typed_notices


_ORDER = ("需核对编号", "仅第二轮", "同编号有变化", "仅第一轮", "两轮相同")
_COLUMNS = ("序号", "资料分组", "题名", "DOI", "PMID", "PMCID", "年份", "来源编号")
_COMPARE = {"title": "题名", "abstract": "摘要", "authors": "作者", "year": "年份",
            "journal": "期刊", "volume": "卷", "issue": "期", "pages": "页码"}
_AMBIGUOUS = -1
_EUROPE_PMC_ID = re.compile(r"EuropePMC:[A-Z]{2,4}:[\w-]{1,80}", re.ASCII)


def _identifiers(rec: Record | BibliographyRow) -> dict[str, str]:
    # Preserve invalid fields as empty values. Even a valid second key
    # must not make a malformed record look like an unambiguous match.
    keys = {}
    if rec.doi:
        keys["DOI"] = norm_doi(rec.doi)
    if rec.pmid:
        keys["PMID"] = rec.pmid if valid_pmid(rec.pmid) else ""
    if rec.pmcid:
        keys["PMCID"] = rec.pmcid.upper() if re.fullmatch(r"(?ai:PMC)[1-9][0-9]*", rec.pmcid) else ""
    return keys


def _unique_peer(ids: dict[str, str], counts: Counter, index: dict, peers: list[dict[str, str]]) -> int | None:
    """Reject invalid, repeated or contradictory keys before accepting a single peer."""
    if not ids:
        return _AMBIGUOUS
    found = None
    for key in ids.items():
        if not key[1] or counts[key] > 1:
            return _AMBIGUOUS
        hit = index.get(key)
        if hit is None:
            continue
        if hit == _AMBIGUOUS or (found is not None and hit != found):
            return _AMBIGUOUS
        found = hit
    if found is not None:
        # A second identifier may conflict even if it had no match in the index.
        other = peers[found]
        for field, value in ids.items():
            if field in other and other[field] != value:
                return _AMBIGUOUS
    return found


def _links(keys: list[dict[str, str]], peers: list[dict[str, str]]) -> list[int | None]:
    """Return a unique peer, no overlap, or an unresolved link in linear time."""
    index = {}
    for j, ids in enumerate(peers):
        for key in ids.items():
            index[key] = _AMBIGUOUS if key in index else j
    counts = Counter(key for ids in keys for key in ids.items())
    return [_unique_peer(ids, counts, index, peers) for ids in keys]


def _paired_indices(a: list[dict[str, str]], b: list[dict[str, str]]):
    """Only pair reciprocal unique links. Account for every other row once."""
    forward, reverse = _links(a, b), _links(b, a)
    for i, j in enumerate(forward):
        if j is None:
            yield i, None, False
        elif j == _AMBIGUOUS or reverse[j] != i:
            yield i, None, True
        else:
            yield i, j, False
    for j, i in enumerate(reverse):
        if i is None:
            yield None, j, False
        elif i == _AMBIGUOUS or forward[i] != j:
            yield None, j, True


def _fields(records: list[Record], pos: int | None) -> tuple:
    if pos is None:
        return ("",) * len(_COLUMNS)
    r = records[pos]
    # Keep the original source identifier for manual lookup, not as a join
    # key. Never dump arbitrary source metadata or local paths into the sheet.
    source = " | ".join(v for v in r.source_ids if _EUROPE_PMC_ID.fullmatch(v))
    return pos + 1, _SOURCE_GROUPS[publication_group(r)], r.title, r.doi, r.pmid, r.pmcid, r.year, source


def _check_reason(ids: dict[str, str]) -> str:
    if not ids:
        return "缺少 DOI、PMID 和 PMCID，核对题名、年份和来源编号。"
    if not all(ids.values()):
        return "编号格式待核。请查看原始书目。"
    return "编号重复、互相矛盾或另一条记录有异常，无法一一对应。"


def _alerts(row: Record) -> str:
    """Carry structured warnings only. Never copy a private note or infer a review decision."""
    notices = row.source_notices
    flags = []
    if (row.identity_status == "retracted" or (notices and source_withdrawal(notices))
            or (row.publication_types and _retracted_type(row))):
        flags.append("有撤稿或撤回线索")
    elif row.identity_status == "publication_update" or (notices and typed_notices(notices)):
        flags.append("有出版变动线索")
    if row.identity_status == "verified_updates_unknown" or (notices and incomplete_notices(notices)):
        flags.append("缺少完整的更新信息")
    if row.identity_status == "metadata_conflict" or (row.processing_warnings and row.input_conflicts):
        flags.append("有题录冲突")
    if SOURCE_QUARANTINE in row.processing_warnings:
        flags.append("有来源隔离记录")
    if row.relevance_status == "document_type_check" or (
            row.relevance_status == "excluded_document" and row.relevance_score > 0):
        flags.append("需核对文献类型")
    if row.pdf_identity_status == "mismatch_or_unconfirmed":
        flags.append("需核对 PDF 身份")
    return "，".join(flags)


def _alert_note(before: str, after: str) -> str:
    if not before and not after:
        return ""
    if before == after:
        return f"两轮均{before}。"
    parts = [label + flags for label, flags in (("第一轮", before), ("第二轮", after)) if flags]
    return "。".join(parts) + "。"


def _page_identifiers(record: Record) -> dict[str, str]:
    # This fallback is only for two screenings of the same public snapshots.
    keys = _identifiers(record)
    for value in record.source_ids:
        if _EUROPE_PMC_ID.fullmatch(value):
            _, provider, number = value.split(":")
            key = "epmc:" + provider
            keys[key] = number if keys.get(key, number) == number else ""
    return keys


def _missing_reason(keys: dict[str, str], withheld: set[str], screened: set[tuple[str, str]]) -> str:
    source = {"DOI": "doi", "PMID": "epmc:MED", "PMCID": "epmc:PMC"}
    if any(f"{source.get(k, k)}:{v}" in withheld for k, v in keys.items()):
        return "该编号涉及书目信息冲突。请对照 import_issues.csv 中的各来源记录。"
    if screened.intersection(keys.items()):
        return "该编号仍在本次筛选记录中。请核对 screening_decisions.csv 中的筛选理由和更新通知。"
    return "本次候选中未找到该编号。请检查未导入记录和各来源的检索状态。"


def write_comparison(path: Path, first: list[Record], second: list[Record], *,
                     withheld: set[str] | None = None, screened: set[tuple[str, str]] | None = None,
                     first_alerts: dict[int, str] | None = None, second_alerts: dict[int, str] | None = None) -> Counter:
    def warning(rows: list[Record], pos: int | None, saved: dict[int, str] | None) -> str:
        if pos is None:
            return ""
        return saved.get(pos, "") if saved is not None else _alerts(rows[pos])

    identifiers = _page_identifiers if withheld is not None else _identifiers
    a, b = ([identifiers(r) for r in run] for run in (first, second))
    groups = defaultdict(list)
    for i, j, ambiguous in _paired_indices(a, b):
        if ambiguous:
            groups["需核对编号"].append((i, j, ""))
        elif j is None:
            groups["仅第一轮"].append((i, None, ""))
        elif i is None:
            groups["仅第二轮"].append((None, j, ""))
        else:
            old, new = first[i], second[j]
            changes = [k for k in ("DOI", "PMID", "PMCID") if a[i].get(k) != b[j].get(k)]
            changes.extend(label for k, label in _COMPARE.items() if getattr(old, k) != getattr(new, k))
            if (old.publication_types != new.publication_types
                    and sorted(old.publication_types) != sorted(new.publication_types)):
                changes.append("文献类型")
            if (old.source_notices != new.source_notices
                    and distinct_links(old.source_notices) != distinct_links(new.source_notices)):
                if incomplete_notices(old.source_notices) or incomplete_notices(new.source_notices):
                    changes.append("来源更新信息（有一轮未读全）")
                elif not old.source_notices:
                    changes.append("来源通知（仅第二轮有）")
                elif not new.source_notices:
                    changes.append("来源通知（仅第一轮有）")
                else:
                    changes.append("来源通知（内容不同）")
            if publication_group(old) != publication_group(new):
                changes.append("资料分组")
            groups["同编号有变化" if changes else "两轮相同"].append((i, j, "、".join(changes)))

    with path.open("x", encoding="utf-8-sig", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(["变化", "变化字段", "核对原因", *(s + k for s in ("第一轮", "第二轮") for k in _COLUMNS)])
        for label in _ORDER:
            for i, j, changed in groups[label]:
                fields = (*_fields(first, i), *_fields(second, j))
                reason = _check_reason(a[i] if i is not None else b[j]) if label == "需核对编号" else ""
                if label == "仅第一轮" and withheld is not None:
                    reason = _missing_reason(a[i], withheld, screened or set())
                if "来源通知" in changed:
                    reason = "对照两轮复核清单的“版本提示”。本轮未列通知不能说明旧通知已撤销。"
                reason += _alert_note(warning(first, i, first_alerts), warning(second, j, second_alerts))
                writer.writerow([label, changed, reason, *(excel_safe(v) if v else v for v in fields)])
    return Counter({label: len(groups[label]) for label in _ORDER})


def write_page_changes(out: Path, page: int | None, previous: list[Record], merged: list[Record],
                       retained: list[Record], withheld: set[str]) -> dict:
    path = out / ("source_changes.csv" if page is None else "page_changes.csv")
    screened = {key for record in merged for key in _page_identifiers(record).items()}
    counts = write_comparison(path, previous, retained, withheld=withheld, screened=screened)
    delta = {"previous": len(previous), "current": len(retained), "file": path.name, "counts": dict(counts)}
    if page is not None:
        delta["page"] = page
    return delta
