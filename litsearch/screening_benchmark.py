"""Offline screening evaluation and independent known-DOI coverage checks.

Blind labels test the default screening rule after acquisition and deduplication.
Known identifiers trace actual run outputs, including any threshold or human overrides.
Neither measures coverage of all relevant literature.
"""
from __future__ import annotations

import argparse
import copy
import csv
import hashlib
import io
import json
import sys
import unicodedata
from collections import Counter, defaultdict
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator, Sequence

from .cli import _load_records
from .core import (VERSION_TYPES, classify_and_score, keyword_hits, norm_doi, passes_final_scope,
                   record_fingerprint, title_notice)
from .jsonio import loads, read_bounded
from .keyword_gaps import trial_cautions
from .models import SOURCE_QUARANTINE, BibliographyRow, Record
from .outputs import excel_safe
from .topics import KeywordTopic, Topic, keyword_topic, load_topic


_FIELDS = ("人工判断", "课题", "研究问题", "题名", "摘要", "文献类型", "DOI", "PMID", "年份", "样本ID")
_STAGES = {"raw": "raw_records.json", "deduplicated": "all_screened_records.json",
           "retained": "literature_records.json"}


@dataclass(frozen=True)
class _TrialRow:
    retained: bool
    matches: tuple[str, ...]
    record_hash: str
    cautions: tuple[str, ...]


@dataclass(frozen=True)
class _Case:
    topic: str
    fields: tuple[str, ...]
    retained: bool
    trial: _TrialRow | None = None


def _run_info(folder: Path) -> tuple[Topic, dict]:
    topic = load_topic(str(folder / "topic_snapshot.json"))
    manifest = loads((folder / "run_manifest.json").read_bytes())
    if (not isinstance(manifest, dict) or manifest.get("topic_hash") != topic.fingerprint
            or manifest.get("status") not in ("completed", "completed_with_warnings")
            or not isinstance(manifest.get("counts"), dict)):
        raise ValueError("只接受运行已结束、课题指纹一致的结果目录")
    return topic, manifest


def _records(folder: Path, manifest: dict, stage: str, *,
             comparison_alerts: dict[int, str] | None = None) -> list[Record]:
    name = _STAGES[stage]
    source = {}
    rows = _load_records(folder / name, manifest=source, comparison_alerts=comparison_alerts)
    count = manifest["counts"].get(stage)
    if type(count) is not int or count != len(rows):
        raise ValueError(f"{name} 行数与运行清单不一致")
    if "record_files_sha256" in manifest:
        hashes = manifest["record_files_sha256"]
        if not isinstance(hashes, dict) or hashes.get(name) != source["input"]["sha256"]:
            raise ValueError(f"{name} 内容与运行清单不一致")
    if stage != "raw" and any(SOURCE_QUARANTINE in row.processing_warnings for row in rows):
        raise ValueError(f"{name} 包含已隔离的来源记录")
    return rows


def _input_summary(topic: Topic, manifest: dict) -> dict:
    source = manifest.get("input")
    status = source.get("status") if isinstance(source, dict) else None
    return {
        "topic_hash": topic.fingerprint, "status": manifest["status"],
        "input_status": status if status in ("partial", "bounded_retrieval_finished") else None,
        "review_input_supplied": "review_input" in manifest,
        "integrity": "sha256_and_counts" if "record_files_sha256" in manifest else "counts_only",
        "screened_sha256": manifest.get("record_files_sha256", {}).get(_STAGES["deduplicated"]),
    }


def _sample_rank(key: str, seed: int) -> bytes:
    return hashlib.sha256(f"screen-sample/1|{seed}|{key}".encode()).digest()


def _case_inputs(rows: list[Record], topic: Topic, limit: int | None, seed: int,
                 cases: dict[str, _Case | None]) -> Iterator[tuple[str, str, Record]]:
    """A key outside a batch's lowest K distinct ranks cannot enter the topic's lowest K."""
    pending = {}
    # Avoid the extra ranking pass when sampling most or all of a batch.
    preselect = limit is not None and 0 < limit <= len(rows) // 2
    # Consume this private import in file order, releasing rows as they are scored.
    rows.reverse()
    while rows:
        row = rows.pop()
        fingerprint = record_fingerprint(row)
        identity = [topic.fingerprint, fingerprint, row.pmcid, sorted(row.publication_types)]
        key = "case-" + hashlib.sha256(json.dumps(identity, ensure_ascii=False).encode()).hexdigest()
        # Score possible HTML entities eagerly so decoding errors still surface
        # outside the sample. A normalized title may undergo another markup pass.
        if preselect and "&" not in row.abstract and "&" not in unicodedata.normalize("NFKC", row.title):
            cases.setdefault(key, None)  # Count every distinct key in its original order.
            pending[key] = fingerprint, row
        else:
            yield key, fingerprint, row
    if pending and limit is not None:
        # Include ties so the final sort can still break them by first appearance across runs.
        cutoff = sorted(_sample_rank(k, seed) for k in pending)[limit - 1] if len(pending) > limit else None
        while pending:
            key, (fingerprint, row) = pending.popitem()
            if cutoff is None or _sample_rank(key, seed) <= cutoff:
                yield key, fingerprint, row


def prepare_sample(runs: list[Path], limit: int | None, seed: int = 0, *, trial: KeywordTopic | None = None):
    """Apply the same offline screening and blind selection in the window and on the command line."""
    result: dict[str, _Case] = {}
    groups: dict[str, dict[str, _Case | None]] = defaultdict(dict)
    summaries = []
    for folder in runs:
        topic, manifest = _run_info(folder)
        if trial is not None and (not isinstance(topic, KeywordTopic)
                                  or trial.products[:len(topic.products)] != topic.products):
            raise ValueError("试词必须保留原独立关键词课题和全部原词")
        # Use all screened records, including rule negatives. This loader
        # removes previous judgments, verified text and other derived fields.
        rows = _records(folder, manifest, "deduplicated")
        summaries.append(_input_summary(topic, manifest))
        name = " | ".join(topic.products) if isinstance(topic, KeywordTopic) else topic.name
        cases = result if limit is None else groups[topic.fingerprint]
        for key, fingerprint, row in _case_inputs(rows, topic, limit, seed, cases):
            fields = (name, topic.question, row.title, row.abstract, " | ".join(sorted(row.publication_types)),
                      row.doi, row.pmid, row.year, key)
            other = copy.copy(row) if trial is not None else None
            classify_and_score(row, topic)
            retained = passes_final_scope(row)
            alternative = None
            if trial is not None:
                # Classify two independent copies of the same imported text.
                # Repeating title normalization on an already classified row
                # could decode a nested HTML entity twice.
                classify_and_score(other, trial)
                matches = tuple(keyword_hits(trial.products[len(topic.products):], other.title, other.abstract))
                kept = passes_final_scope(other)
                cautions = trial_cautions(topic, matches, other) if kept and not retained else ()
                alternative = _TrialRow(kept, matches, fingerprint, cautions)
            cases[key] = _Case(topic.fingerprint, tuple(map(excel_safe, fields)), retained, alternative)
    if not result and not any(groups.values()):
        raise ValueError("筛选总表没有可评测记录")
    context = {"runs": summaries}
    if limit is None:
        return result, context
    selected, sizes = {}, {}
    for topic_key, cases in sorted(groups.items()):
        if not cases:
            continue
        chosen = sorted(cases, key=lambda k: _sample_rank(k, seed))[:limit]
        for key in chosen:
            case = cases[key]
            assert case is not None
            selected[key] = case
        sizes[topic_key] = {"available": len(cases), "selected": len(chosen)}
    context["sampling"] = {
        "method": "seeded_hash_per_topic/1", "seed": seed, "per_topic": limit,
        "available": sum(map(len, groups.values())), "selected": len(selected), "topics": sizes,
        "scope": "unweighted sample only, not population estimates",
    }
    return selected, context


def _version_hint(row: Record | BibliographyRow) -> bool:
    links = row.source_notices if isinstance(row, Record) else row.notice_labels
    return bool(links or any(t.strip().casefold() in VERSION_TYPES for t in row.publication_types)
                or title_notice(row.title))


def _input_check_files(manifest: dict) -> list[str]:
    """Suggest existing batch reports only. No per-DOI inference or manifest path access."""
    source = manifest.get("input")
    counts = source.get("counts") if isinstance(source, dict) else None
    held = counts.get("withheld_conflicting_candidates") if isinstance(counts, dict) else None
    issues = manifest.get("import_issues")
    if (type(held) is not int or held <= 0 or not isinstance(issues, dict)
            or issues.get("file") != "import_issues.csv"
            or type(issues.get("rows")) is not int or issues["rows"] < held):
        return []
    batch = manifest.get("batch_changes")
    if (source.get("kind") == "combined_captures" and isinstance(batch, dict)
            and batch.get("file") == "batch_changes.csv"):
        removed, withheld = batch.get("removed"), batch.get("withheld")
        if type(removed) is int and type(withheld) is int and 0 < withheld <= removed:
            return ["batch_changes.csv", "import_issues.csv"]
    files = []
    for key in ("page_changes", "source_changes"):
        change = manifest.get(key)
        if not isinstance(change, dict) or change.get("file") != key + ".csv":
            continue
        counts = change.get("counts")
        lost = counts.get("仅第一轮") if isinstance(counts, dict) else None
        if type(lost) is int and lost > 0:
            files.append(key + ".csv")
    return [*files, "import_issues.csv"]


def _doi_trace(folder: Path, known: set[str]) -> dict:
    topic, manifest = _run_info(folder)
    hits = {}
    versions = set()
    for stage in _STAGES:
        hits[stage] = set()
        for row in _records(folder, manifest, stage):
            doi = norm_doi(row.doi)
            if doi in known:
                hits[stage].add(doi)
                if doi not in versions and _version_hint(row):
                    versions.add(doi)
    raw, screened, kept = hits["raw"], hits["deduplicated"], hits["retained"]
    if not kept <= screened <= raw:
        raise ValueError("后续阶段出现了前一阶段没有的已知 DOI，请检查是否混用了不同批次的文件")
    missing = sorted(known - raw)
    checks = _input_check_files(manifest) if missing else []
    return {
        **_input_summary(topic, manifest), "topic": topic.name,
        "input_records_sha256": manifest.get("record_files_sha256", {}).get(_STAGES["raw"]),
        "retained_candidates": manifest["counts"]["retained"],
        "version_check_dois": sorted(versions),
        "hits": {k: len(v) for k, v in hits.items()},
        "coverage": {k: len(v) / len(known) for k, v in hits.items()},
        "not_in_input": missing, "not_screened": sorted(raw - screened),
        **({"input_check_files": checks} if checks else {}),
        "not_retained": sorted(screened - kept), "retained": sorted(kept),
    }


def _read_known_csv(path: Path) -> tuple[str, set[str], int]:
    data = read_bounded(path, 10 * 1024 * 1024, "已知文献 CSV 超过 10 MiB",
                        changed="已知文献 CSV 在读取期间大小发生变化，请重新导入")
    reader = csv.reader(io.StringIO(data.decode("utf-8-sig"), newline=""), strict=True)
    if next(reader, None) != ["DOI"]:
        raise ValueError("已知文献 CSV 必须只有一列，表头为 DOI")
    known = set()
    duplicates = 0
    for line, fields in enumerate(reader, 2):
        doi = norm_doi(fields[0]) if len(fields) == 1 else ""
        if not doi:
            raise ValueError(f"已知文献 CSV 第 {line} 行未提供有效的单个 DOI")
        duplicates += doi in known
        known.add(doi)
    if not known:
        raise ValueError("已知文献清单不能为空")
    return hashlib.sha256(data).hexdigest(), known, duplicates


def known_coverage(path: Path, runs: list[Path], *, library: bool = False) -> dict:
    """Trace distinct DOI names in the saved inputs. Keep every uncounted export row visible."""
    reference = None
    if library:
        from .library_import import read_for_check

        rows, info, issues = read_for_check(path)
        positions = defaultdict(list)
        missing = []
        for record in rows:
            if record.doi:
                positions[record.doi].append(record.position)
            else:
                missing.append(record.position)
        known = set(positions)
        if not known:
            raise ValueError("书目中没有可核对的 DOI，请先检查导出字段。")
        duplicates = len(rows) - len(missing) - len(known)
        digest = info["sha256"]
        reference = {
            "format": info["format"], "entries": info["entries"], "doi_rows": dict(positions),
            "no_doi_rows": missing, "skipped_rows": [item["文件内序号"] for item in issues],
            "doi_url_only_rows": info["doi_url_only_rows"],
            "version_check_rows": [row.position for row in rows if _version_hint(row)],
        }
        del rows
    else:
        digest, known, duplicates = _read_known_csv(path)
    return {
        "scope": "known_doi_coverage", "schema_version": 1,
        "policy": "Unique DOI matches in actual pipeline inputs, screened records and retained candidates only.",
        "reference_sha256": digest, **({"reference": reference} if reference else {}),
        "known_dois": len(known), "duplicate_rows": duplicates,
        "runs": [_doi_trace(folder, known) for folder in runs],
    }


def _compare_evidence(runs: list[Path], path: Path) -> None:
    from .evidence_diff import write_evidence_comparison
    if path.suffix.lower() != ".csv":
        raise ValueError("证据对照请使用新的 .csv 文件名")
    inputs = [(folder, _run_info(folder)[1]) for folder in runs]
    counts = write_evidence_comparison(path, inputs)
    print("，".join(f"{label} {count}" for label, count in counts.items()) + "。")
    print("只列出至少一轮有证据卡的条目。两轮相同指核对项一致，不能代替人工审核。")
    print("请按序号回看当轮 all_screened_records.json 和证据卡。原审核决定不会自动沿用。")


def _compare(runs: list[Path], path: Path) -> None:
    from .candidate_diff import write_comparison
    if path.suffix.lower() != ".csv":
        raise ValueError("候选对照请使用新的 .csv 文件名")
    records, info, alerts = [], [], []
    for folder in runs:
        topic, manifest = _run_info(folder)
        # Legacy snapshots without checksums supply bibliographic signals only.
        labels = {} if "record_files_sha256" in manifest else None
        records.append(_records(folder, manifest, "retained", comparison_alerts=labels))
        alerts.append(labels)
        info.append(_input_summary(topic, manifest))
    counts = write_comparison(path, *records, first_alerts=alerts[0], second_alerts=alerts[1])
    print(f"第一轮保留 {len(records[0])} 条，第二轮保留 {len(records[1])} 条。")
    print("，".join(f"{label} {count}" for label, count in counts.items()) + "。")
    if info[0]["topic_hash"] != info[1]["topic_hash"]:
        print("两轮课题配置不同。请对照检索词和筛选条件。")
    if any(run["integrity"] == "counts_only" for run in info):
        print("有旧结果缺少内容校验值，只能核对条数。")
    if any(run["input_status"] == "partial" for run in info):
        print("有检索未完成。请检查来源错误和预算截断。")
    if any(run["review_input_supplied"] for run in info):
        print("有运行使用过人工审核文件。对照不会继承审核决定。")
    print("仅按唯一且一致的编号配对。只在一轮出现的编号不一定代表新增或遗漏论文。")


def _template(path: Path, cases: dict[str, _Case]) -> None:
    # Hash order hides relevance sorting. Include neither predictions nor
    # previous decisions. Never replace someone's partially completed sheet.
    if path.suffix.lower() == ".xlsx":
        from .screening_sheet import write_template
        write_template(path, _FIELDS, [cases[k].fields for k in sorted(cases)])
        return
    with path.open("x", encoding="utf-8-sig", newline="") as stream:
        writer = csv.writer(stream)
        writer.writerow(_FIELDS)
        for key in sorted(cases):
            writer.writerow(("", *cases[key].fields))


@contextmanager
def _label_rows(path: Path, cases: dict[str, _Case]):
    if path.suffix.lower() == ".xlsx":
        from .screening_sheet import read_labels
        with read_labels(path, len(cases), len(_FIELDS)) as rows:
            yield rows
        return
    # CSV is also the escape hatch for abstracts too large for an Excel cell.
    # Only extend the parser limit as far as our original input requires.
    previous = csv.field_size_limit()
    longest = max(len(field) for case in cases.values() for field in case.fields)
    with path.open(encoding="utf-8-sig", newline="") as stream:
        if longest > previous:
            csv.field_size_limit(longest)
        try:
            yield csv.reader(stream, strict=True)
        finally:
            if longest > previous:
                csv.field_size_limit(previous)


def _labels(path: Path, cases: dict[str, _Case]) -> dict[str, str]:
    labels = {}
    with _label_rows(path, cases) as reader:
        if tuple(next(reader, ())) != _FIELDS:
            raise ValueError("请保留标注模板表头及列顺序")
        for number, row in enumerate(reader, 2):
            if len(row) != len(_FIELDS):
                raise ValueError(f"第 {number} 行列数与标注模板不一致")
            key = row[-1]
            if key in labels or key not in cases or tuple(row[1:]) != cases[key].fields:
                raise ValueError(f"第 {number} 行重复、内容已变或来自其他样本，请核对原模板")
            label = row[0].strip()
            if label not in ("纳入", "排除", "待定", ""):
                raise ValueError(f"第 {number} 行只能填纳入、排除、待定或留空")
            labels[key] = label
    if len(labels) != len(cases):
        raise ValueError("模板包含缺失行，请保留全部样本，不确定的可留空")
    return labels


def _metrics(counts: Counter) -> dict:
    tp, predicted, relevant = counts["tp"], counts["tp"] + counts["fp"], counts["tp"] + counts["fn"]
    kept, filtered = counts["pending_retained"], counts["pending_filtered"]
    pending, total = kept + filtered, sum(counts.values())
    labeled, correct = total - pending, tp + counts["tn"]
    # These are exact endpoints over all ways of finishing this same sheet,
    # not confidence intervals. Don't invent a percentage with no denominator.
    bounds = {}
    if pending and predicted:
        bounds["precision"] = [tp / (predicted + kept), (tp + kept) / (predicted + kept)]
    if pending and relevant:
        bounds["recall"] = [tp / (relevant + filtered), (tp + kept) / (relevant + kept)]
    if pending and labeled:
        bounds["accuracy"] = [correct / total, (correct + pending) / total]
    return {
        "total": total, "labeled": labeled, "pending": pending,
        "pending_retained": kept, "pending_filtered": filtered, "completion_bounds": bounds,
        **{name: counts[name] for name in ("tp", "fp", "fn", "tn")},
        "precision": tp / predicted if predicted else None,
        "recall": tp / relevant if relevant else None,
        "accuracy": correct / labeled if labeled else None,
    }


_METRIC_NAMES = {"precision": "查准率", "recall": "候选池内召回率", "accuracy": "分类准确率"}


def _score(cases: dict[str, _Case], labels: dict[str, str]) -> dict:
    totals = Counter()
    groups: dict[str, Counter] = defaultdict(Counter)
    names = {}
    errors = {"fp": [], "fn": []}
    for key in sorted(cases):
        case, label = cases[key], labels[key]
        names[case.topic] = case.fields[0]
        if label == "纳入":
            outcome = "tp" if case.retained else "fn"
        elif label == "排除":
            outcome = "fp" if case.retained else "tn"
        else:
            outcome = "pending_retained" if case.retained else "pending_filtered"
        groups[case.topic][outcome] += 1
        totals[outcome] += 1
        if outcome in errors:
            errors[outcome].append(key)
    topics = {key: {"name": names[key], **_metrics(counts)} for key, counts in sorted(groups.items())}
    macro = {}
    for field in _METRIC_NAMES:
        defined = [x[field] for x in topics.values() if x[field] is not None]
        macro[field] = {"defined_topics": len(defined), "mean": sum(defined) / len(defined) if defined else None}
    return {
        "schema_version": 1, "scope": "offline_candidate_screening",
        "policy": "default screening without score threshold, core-only, identity enrichment or human overrides",
        "labels_sha256": hashlib.sha256(json.dumps(labels, sort_keys=True).encode()).hexdigest(),
        "pooled": _metrics(totals),
        "topics": topics, "macro": macro,
        "false_positives": errors["fp"], "false_negatives": errors["fn"],
    }


def _trial_report(cases: dict[str, _Case], topic: KeywordTopic, trial: KeywordTopic,
                  labels: dict[str, str] | None) -> dict:
    terms = {t: dict.fromkeys(("matched", "already_retained", "blocked", "gained", "exclusive"), 0)
             for t in trial.products[len(topic.products):]}
    counts = {"screened": len(cases), "before": 0, "after": 0, "gained": 0, "lost": 0}
    changes = []
    for key, case in sorted(cases.items()):
        other = case.trial
        if other is None:
            raise ValueError("缺少对照筛选结果")
        counts["before"] += case.retained
        counts["after"] += other.retained
        for term in other.matches:
            data = terms[term]
            data["matched"] += 1
            if case.retained:
                data["already_retained"] += 1
            elif not other.retained:
                data["blocked"] += 1
            else:
                data["gained"] += 1
                data["exclusive"] += len(other.matches) == 1
        if case.retained != other.retained:
            change = "gained" if other.retained else "lost"
            counts[change] += 1
            changes.append({"case_id": key, "record_hash": other.record_hash, "cautions": other.cautions,
                            "change": change, "matched_terms": other.matches})

    report = {
        "schema_version": 1, "scope": "offline_keyword_trial",
        "policy": "same deduplicated text, default screening only, no retrieval, verification or review decisions",
        "original_topic_hash": topic.fingerprint, "trial_topic_hash": trial.fingerprint,
        "original_terms": topic.products, "terms": terms, "counts": counts, "changes": changes,
        "gained_cautions": dict(Counter(flag for r in changes for flag in r["cautions"])),
    }
    if labels is not None:
        variants = {key: _Case(case.topic, case.fields, case.trial.retained) for key, case in cases.items()}
        base = _score(cases, labels)
        comparison = {"labels_sha256": base["labels_sha256"], "before": base["pooled"],
                      "after": _score(variants, labels)["pooled"]}
        for action in ("gained", "lost"):
            outcomes = Counter(labels[r["case_id"]] for r in changes if r["change"] == action)
            comparison[action] = {"include": outcomes["纳入"], "exclude": outcomes["排除"],
                                  "pending": outcomes["待定"] + outcomes[""]}
        report["labeled_comparison"] = comparison
    return report


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="离线评测候选池内筛选效果，或检查已知 DOI 的覆盖情况。")
    parser.add_argument("--run", action="append", type=Path, required=True, help="主流程结果目录，可重复")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--template", type=Path, help="新建盲评 CSV 或 XLSX，不显示程序判断。含回车符或 _x0041_ 等原文时用 CSV")
    mode.add_argument("--labels", type=Path, help="已独立标注的 CSV 或 XLSX")
    mode.add_argument("--known-dois", type=Path, help="独立整理的已知论文 CSV，只有 DOI 一列。按各次运行分别跟踪。")
    mode.add_argument("--known-library", type=Path, help="从独立书目导出文件查漏。只比较 DOI，单列缺号和未读入的条目。")
    mode.add_argument("--compare-candidates", type=Path, help="对照两次运行实际保留的候选，写入新 CSV")
    mode.add_argument("--compare-evidence", type=Path, help="按论文对照两次运行的证据卡变化，写入新 CSV")
    parser.add_argument("--try-keyword", action="append", help="只在一份独立关键词结果中试加短语。可重复，可配合原标注。")
    parser.add_argument("--output", type=Path, help="新的评测 JSON，保留错分样本编号")
    parser.add_argument("--per-topic", type=int, help="每个课题最多盲抽多少条，默认评测全部")
    parser.add_argument("--seed", type=int, help="抽样种子，配合 --per-topic 使用，默认 0")
    args = parser.parse_args(argv)
    compare = args.compare_candidates or args.compare_evidence
    known = args.known_dois or args.known_library
    if compare and (len(args.run) != 2 or args.try_keyword or args.output
                    or args.per_topic is not None or args.seed is not None):
        parser.error("对照只需两个 --run 和 --compare-candidates 或 --compare-evidence 新文件.csv")
    if not any((args.template, args.labels, known, args.try_keyword, compare)):
        parser.error("请选择生成模板、标注评测、检查已知 DOI、两轮对照或试词")
    if args.try_keyword and (args.template or known or len(args.run) != 1):
        parser.error("试词只接受一个 --run，不能同时生成盲评模板或查已知 DOI")
    if bool(args.labels or known or args.try_keyword) != bool(args.output):
        parser.error("标注评测、查漏或试词需要配合 --output，生成模板时只传 --template")
    if args.per_topic is not None and (args.per_topic < 1 or known):
        parser.error("--per-topic 须为正整数，只能对待标注样本抽样")
    if args.seed is not None and args.per_topic is None:
        parser.error("--seed 需要配合 --per-topic")
    try:
        if args.compare_evidence:
            _compare_evidence(args.run, args.compare_evidence)
            return 0
        if args.compare_candidates:
            _compare(args.run, args.compare_candidates)
            return 0
        sheet = args.template or args.labels
        if sheet and sheet.suffix.lower() not in ("", ".csv", ".xlsx"):
            raise ValueError("盲评模板和标注文件请使用 .csv 或 .xlsx")
        if args.output and args.output.suffix.lower() not in ("", ".json"):
            raise ValueError("评测报告请使用 .json 文件名")
        if known:
            report = known_coverage(known, args.run, library=bool(args.known_library))
        else:
            trial = None
            if args.try_keyword:
                topic, _ = _run_info(args.run[0])
                if not isinstance(topic, KeywordTopic):
                    raise ValueError("试词只适用于独立关键词检索")
                trial = keyword_topic([*topic.products, *args.try_keyword])
                if len(trial.products) == len(topic.products):
                    raise ValueError("试词需要至少一个新的短语")
            cases, context = prepare_sample(args.run, args.per_topic, args.seed or 0, trial=trial)
            if sampling := context.get("sampling"):
                print(f"从 {sampling['available']} 条中按课题抽取 {len(cases)} 条。"
                      f"仅评估样本。复测参数 --per-topic {args.per_topic} --seed {sampling['seed']}")
            if args.template:
                _template(args.template, cases)
                print(f"已生成 {len(cases)} 条待标注记录。请只填写人工判断列。")
                return 0
            if trial is not None:
                report = _trial_report(cases, topic, trial, _labels(args.labels, cases) if args.labels else None)
            else:
                report = _score(cases, _labels(args.labels, cases))
            report.update(context)
        with args.output.open("x", encoding="utf-8") as stream:
            json.dump(report, stream, indent=2, ensure_ascii=False)
            stream.write("\n")
        partial = sum(run["input_status"] == "partial" for run in report["runs"])
        if partial:
            print(f"有 {partial} 次输入检索不完整。以下结果只涵盖已取回的记录。")
        if known:
            if source := report.get("reference"):
                print(f"共 {source['entries']} 条书目，{len(source['no_doi_rows'])} 条缺 DOI，"
                      f"{len(source['skipped_rows'])} 条未读入。两类均未计入覆盖情况。")
            print(f"清单中有 {report['known_dois']} 个不同 DOI，重复 {report['duplicate_rows']} 行。")
            for i, run in enumerate(report["runs"], 1):
                print(f"第 {i} 次运行，输入命中 {run['hits']['raw']}，进入筛选 {run['hits']['deduplicated']}，"
                      f"最终保留 {run['hits']['retained']}。运行状态 {run['status']}。")
                if run.get("input_check_files"):
                    from .known_papers import input_check_note
                    print(input_check_note(run))
            print("仅反映这份清单的覆盖情况，无法据此推算全部相关论文的召回率。")
        elif args.try_keyword:
            counts = report["counts"]
            print(f"同一批 {counts['screened']} 条，原保留 {counts['before']}，试词后 {counts['after']}，"
                  f"新增 {counts['gained']}，减少 {counts['lost']}。")
            for term, data in report["terms"].items():
                print(f"{term} 新增 {data['gained']}，其中仅这个新词命中 {data['exclusive']}，"
                      f"原已保留 {data['already_retained']}，仍被排除 {data['blocked']}。")
            if warnings := report["gained_cautions"]:
                print(f"新增记录中，缺少原限定词 {warnings.get('broader_name', 0)}，"
                      f"只见带前缀或连接符的写法 {warnings.get('attached_prefix', 0)}，"
                      f"文献类型待核 {warnings.get('document_type_check', 0)}。同一条可能有多种提示。")
            if result := report.get("labeled_comparison"):
                gained = result["gained"]
                print(f"新增记录中人工纳入 {gained['include']}，排除 {gained['exclude']}，"
                      f"待定 {gained['pending']}。")
            print("仅对同一批题名和摘要试筛，不联网、不改审核结果。多个新词可能命中同一篇。")
        else:
            counts = report["pooled"]
            print(f"共 {counts['total']} 条，已判断 {counts['labeled']} 条，"
                  f"误收 {counts['fp']} 条，漏收 {counts['fn']} 条。")
            if counts["pending"]:
                print(f"以下比例只统计已判断的样本。尚未判断的有 {counts['pending_retained']} 条保留记录、"
                      f"{counts['pending_filtered']} 条被筛掉的记录。")
            for field, name in _METRIC_NAMES.items():
                value = counts[field]
                line = f"{name} {value:.1%}" if value is not None else f"{name} 暂无可计算样本"
                if bounds := counts["completion_bounds"].get(field):
                    line += f"。这批全部判断后可能为 {bounds[0]:.1%} 至 {bounds[1]:.1%}"
                print(line)
            if len(report["topics"]) > 1:
                for field, name in _METRIC_NAMES.items():
                    result = report["macro"][field]
                    if result["defined_topics"]:
                        print(f"各课题等权平均{name} {result['mean']:.1%}"
                              f"（可计算的课题 {result['defined_topics']}/{len(report['topics'])}）")
        return 0
    except (OSError, ValueError, csv.Error) as exc:
        print(f"评测未完成，{exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
