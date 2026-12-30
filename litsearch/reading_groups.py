"""Offline reading order for a completed keyword screen. Never changes candidate membership."""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
from collections import Counter, defaultdict, deque
from html import escape
from pathlib import Path

from .core import keyword_hits, keyword_phrase, screening_abstract
from .models import SOURCE_QUARANTINE, Record
from .outputs import _atomic_write_text, _write_csv, checked_screen_rows, recheck_retained_copy
from .review_overview import _STYLES
from .screening_benchmark import _input_summary, _run_info, _version_hint
from .topics import KeywordTopic, validate_aliases


_GROUPS = {
    "both": "候选中两组词都出现",
    "other": "其他候选",
    "extra": "未保留但有重点词",
    "check": "单独核对",
    "rest": "其余未保留",
}
_COLUMNS = ["分组", "总表序号", "候选序号", "原来保留", "题名", "年份", "DOI", "PMID", "命中的原词",
            "题名中的重点词", "摘要中的重点词", "摘要来源", "提示"]
_HTML_GROUP_LIMIT = 500


def _signature(item: dict) -> bytes:
    # The same DOI can occur in different screened rows and is not a membership test.
    return hashlib.sha256(json.dumps(item, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()).digest()


class _RowSignatures:
    """Keep only immutable signatures of byte-identical files during one catalog load."""

    def __init__(self) -> None:
        self._files: dict[str, tuple[bytes, ...]] = {}
        self._remaining = 32_768

    def for_file(self, checksum: str, rows: list[dict]) -> tuple[bytes, ...]:
        if checksum in self._files:
            return self._files[checksum]
        keys = tuple(map(_signature, rows))
        if keys and len(keys) <= self._remaining and len(self._files) < 128:
            self._files[checksum] = keys
            self._remaining -= len(keys)
        return keys

    def retained_copy(self, folder: Path, manifest: dict) -> tuple[bytes, ...] | None:
        """A matching manifest alone is insufficient. Re-read this copy before reusing keys."""
        hashes = manifest.get("record_files_sha256")
        key = hashes.get("literature_records.json") if isinstance(hashes, dict) else None
        if not isinstance(key, str) or key not in self._files:
            return None
        known = self._files[key]
        recheck_retained_copy(folder, manifest, key, len(known))
        return known


def _signed_rows(folder: Path, manifest: dict, *, reuse: _RowSignatures | None = None):
    """Return the complete saved-row signature already used for the membership check."""
    def keys(rows: list[dict], name: str):
        # Only use the file hash after checked_screen_rows has read and verified this copy.
        if reuse is None:
            return map(_signature, rows)
        return reuse.for_file(manifest["record_files_sha256"][name], rows)

    positions = defaultdict(deque)
    retained = reuse.retained_copy(folder, manifest) if reuse is not None else None
    if retained is None:
        retained = keys(checked_screen_rows(folder, manifest, retained=True), "literature_records.json")
    for i, key in enumerate(retained, 1):
        positions[key].append(i)
    del retained
    total = checked_screen_rows(folder, manifest)
    signatures = tuple(keys(total, "all_screened_records.json"))
    available = Counter(signatures)
    if any(available[key] != len(nums) for key, nums in positions.items()):
        raise ValueError("候选清单与筛选总表无法逐条对应，请使用同一份原始运行结果。")
    for i, (item, key) in enumerate(zip(total, signatures, strict=True), 1):
        record = Record.from_dict(item)
        if record.topic_hash != manifest["topic_hash"] or SOURCE_QUARANTINE in record.processing_warnings:
            raise ValueError(f"总表第 {i} 条的课题不同或来源已隔离，不能分组。")
        yield i, positions[key].popleft() if key in positions else None, record, key


def _saved_rows(folder: Path, manifest: dict):
    for number, candidate, record, _ in _signed_rows(folder, manifest):
        yield number, candidate, record


def _check(record: Record) -> str:
    if _version_hint(record):
        return "有版本或通知线索，请先核对原记录"
    if record.input_conflicts:
        return "合并前书目信息有冲突"
    if record.identity_status not in ("unverified", "verified"):
        return "身份或更新核验有待查项"
    if record.review_status != "pending":
        return "已有审阅结果或阻止原因，请看原复核清单"
    if record.relevance_status not in ("manual_review", "background_review", "out_of_scope"):
        return "文献类型或筛选状态需核对"
    if record.pdf_identity_status not in ("unverified", "matched"):
        return "原 PDF 身份待核对"
    return ""


def prepare(folder: Path, words: list[str]) -> tuple[dict, dict[str, list[dict]]]:
    topic, manifest = _run_info(folder)
    if not isinstance(topic, KeywordTopic):
        raise ValueError("请选择独立关键词检索或本地初筛的结果目录。")
    try:
        focus = validate_aliases(words)
    except ValueError as exc:
        raise ValueError("请填写最多 100 个重点词，每个不超过 120 个字符，不要加检索语法。") from exc
    phrases = {}
    for word in focus:
        phrases.setdefault(keyword_phrase(word), word)
    if not phrases or any(keyword_phrase(word) in phrases for word in topic.products):
        raise ValueError("请填写与原检索词不同的重点词，例如研究对象以外的方法或用途。")
    focus = list(phrases.values())
    buckets = {key: [] for key in _GROUPS}
    by_term = {word: Counter() for word in focus}
    abstract_only = Counter()
    missing = check_retained = 0
    for number, candidate, rec in _saved_rows(folder, manifest):
        abstract = screening_abstract(rec)
        missing += not abstract.strip()
        title_hits, abstract_hits = keyword_hits(focus, rec.title), keyword_hits(focus, abstract)
        hits = set(title_hits + abstract_hits)
        original = keyword_hits(topic.products, rec.title, abstract)
        note = _check(rec)
        if note:
            group = "check"
            check_retained += candidate is not None
        elif candidate is not None:
            group = "both" if original and hits else "other"
            if not original:
                note = "当前题名和摘要未见原词，请核对原初筛原因"
        else:
            group = "extra" if hits else "rest"
        for term in hits:
            by_term[term][group] += 1
        if group == "both":
            abstract_only.update(hits.difference(title_hits))
        source = ("核验摘要" if rec.identity_status == "verified" else "原摘要") if abstract.strip() else "无可用摘要"
        buckets[group].append(dict(zip(_COLUMNS, (
            _GROUPS[group], number, candidate or "", "是" if candidate else "否", rec.title, rec.year, rec.doi, rec.pmid,
            "、".join(original), "、".join(title_hits), "、".join(abstract_hits), source, note,
        ), strict=True)))
    summary = {
        "schema_version": 1, "scope": "offline_reading_order", "run": _input_summary(topic, manifest),
        "retained_sha256": manifest["record_files_sha256"]["literature_records.json"],
        "terms": list(topic.products), "focus": focus, "missing_abstracts": missing,
        "total": manifest["counts"]["deduplicated"], "retained": manifest["counts"]["retained"],
        "check_retained": check_retained,
        "groups": {k: len(v) for k, v in buckets.items()},
        "by_term": {word: {g: counts[g] for g in _GROUPS} for word, counts in by_term.items()},
        "both_abstract_only": {word: abstract_only[word] for word in focus},
    }
    return summary, buckets


def _short_text(value: object, limit: int = 300) -> str:
    text = str(value)
    return escape(text[:limit]) + ("…" if len(text) > limit else "")


def _entry(row: dict) -> str:
    candidate = f'候选第 {row["候选序号"]} 条' if row["候选序号"] else "未保留"
    lines = [f'<li><small>总表第 {row["总表序号"]} 条　{candidate}</small>',
             _short_text(row["题名"] or "题名缺失", 480)]
    ids = [f'{key} {_short_text(row[key], 160)}' for key in ("年份", "DOI", "PMID") if row[key]]
    if ids:
        lines.append("<small>" + "　".join(ids) + "</small>")
    if terms := row["题名中的重点词"]:
        lines.append(f'<small>题名命中　{_short_text(terms)}</small>')
    if terms := row["摘要中的重点词"]:
        lines.append(f'<small>{escape(row["摘要来源"])}命中　{_short_text(terms)}</small>')
    elif row["摘要来源"] == "无可用摘要":
        lines.append("<small>无可用摘要</small>")
    if row["提示"]:
        lines.append(f'<small class="notice">{escape(row["提示"])}</small>')
    return "".join(lines) + "</li>"


def _group_section(key: str, rows: list[dict]) -> str:
    # Bound HTML size for large libraries. CSV always contains the full set in the same order.
    shown = rows[:_HTML_GROUP_LIMIT]
    preview = min(5, len(shown)) if key in ("both", "extra") else 0
    lines = [f'<section id="group-{key}"><h2>{_GROUPS[key]} · {len(rows):,} 条</h2>']
    if key == "both":
        only = sum(not r["题名中的重点词"] and bool(r["摘要中的重点词"]) for r in rows)
        lines.append(f'<p>本组中，重点词只在摘要出现的有 {only:,} 条。</p>')
    if len(shown) < len(rows):
        lines.append(f'<p>本组网页仅列前 {len(shown):,} 条。'
                     '<a href="reading_groups.csv">查看完整 CSV</a></p>')
    if preview:
        lines.append("<ul>")
        lines.extend(_entry(row) for row in shown[:preview])
        lines.append("</ul>")
    if len(shown) > preview:
        action = "展开其余" if preview else "展开"
        lines.append(f'<details><summary>{action} {len(shown) - preview:,} 条</summary><ul>')
        lines.extend(_entry(row) for row in shown[preview:])
        lines.append("</ul></details>")
    lines.append('<small><a href="#groups">返回分组目录</a></small></section>')
    return "".join(lines)


def write_groups(out: Path, report: dict, buckets: dict[str, list[dict]]) -> Path:
    counts = report["groups"]
    _write_csv(out / "reading_groups.csv", (row for key in _GROUPS for row in buckets[key]), _COLUMNS)
    _atomic_write_text(out / "reading_groups.json", json.dumps(report, ensure_ascii=False, indent=2) + "\n")
    lines = ['<!doctype html><html lang="zh-CN"><meta charset="utf-8">',
             '<meta name="viewport" content="width=device-width, initial-scale=1">',
             '<meta http-equiv="Content-Security-Policy" content="default-src \'none\'; style-src \'unsafe-inline\'">',
             '<title>按词分组</title><style>', _STYLES, 'section,header{overflow-wrap:anywhere}'
             '.terms th:first-child{width:30%}.terms tbody td:nth-child(3){font-weight:inherit;color:inherit}'
             'summary{padding:5px 0 12px;color:#006d62}.notice{color:#923f11;font-weight:600}'
             'header a{color:#e3f8f4}header a:hover,header a:focus-visible{color:#103d3b}'
             'section[id^=group-]>small{display:block;margin-top:14px}'
             '</style><main><header><small>文献库助手　/　本机分组</small>',
             f'<h1>可先读这 {counts["both"]:,} 条候选</h1>' if counts["both"] else '<h1>请查看其他候选和待核对线索</h1>',
             f'<p>去重后 {report["total"]:,} 条，原先保留 {report["retained"]:,} 条。本次只安排阅读顺序。</p>',
             '<div class="metrics">']
    for key in ("both", "other", "extra", "check"):
        lines.append(f'<div><b>{counts[key]:,}</b>{_GROUPS[key]}</div>')
    lines.append('</div>')
    active = [key for key in ("both", "check", "extra", "other", "rest") if counts[key]]
    if active:
        lines.append('<nav aria-label="快速定位">')
        if counts["both"]:
            lines.append('<a href="#group-both">查看优先阅读清单</a>')
        lines.append('<a href="#groups">跳到分组目录</a></nav>')
    lines.append('</header>')
    warnings = []
    if report["run"]["input_status"] == "partial":
        warnings.append("原检索只取回部分结果，请核对页数上限和来源提示。")
    elif report["run"]["status"] == "completed_with_warnings":
        warnings.append("原运行有提醒，请查看原报告。")
    if counts["check"]:
        warnings.append(f'“单独核对”含 {report["check_retained"]:,} 条原候选和 '
                        f'{counts["check"] - report["check_retained"]:,} 条未保留记录。'
                        '请先查看版本、书目或审阅提示，这些条目未计入前面三组。')
    if report["missing_abstracts"]:
        warnings.append(f'有 {report["missing_abstracts"]:,} 条只能根据题名分组，没提到重点词的也可能有用。')
    if warnings:
        lines.append('<aside><strong>阅读前请留意</strong>' + ''.join(f'<p>{w}</p>' for w in warnings) + '</aside>')
    lines.extend([
        '<section><h2>先定位，再读原文</h2>',
        '<p>原检索词　' + escape("、".join(report["terms"])) + '</p>',
        '<p>重点词　' + escape("、".join(report["focus"])) + '</p>',
        '<p>两组词在一篇文章的题名或摘要出现就计入，可能分在两处。不能由此判断它们有研究上的关联。'
        '建议先读两组都出现的候选，再检查其他候选和未保留的线索。</p>',
        f'<p>完整清单还列出其余未保留的 {counts["rest"]:,} 条。'
        '“总表序号”和“候选序号”按原 JSON 顺序从 1 开始。</p>',
        f'<nav><a href="reading_groups.csv">查看全部 {report["total"]:,} 条</a>'
        '<a href="reading_groups.json">查看分组统计</a></nav></section>',
        '<section><h2>逐词核对</h2><table class="terms"><thead><tr><th scope="col">重点词</th>'
        '<th scope="col">两组都有</th><th scope="col">其中仅在摘要</th>'
        '<th scope="col">未保留线索</th><th scope="col">单独核对</th></tr></thead><tbody>',
    ])
    for word, row in report["by_term"].items():
        lines.append(f'<tr><th scope="row">{escape(word)}</th><td>{row["both"]:,}</td>'
                     f'<td>{report["both_abstract_only"][word]:,}</td>'
                     f'<td>{row["extra"]:,}</td><td>{row["check"]:,}</td></tr>')
    lines.append('</tbody></table><small>“其中仅在摘要”指这个重点词只在摘要里出现，已计入“两组都有”。'
                 '同一篇可命中多个重点词，请勿把各行相加。</small></section>')
    if active:
        lines.append('<section id="groups"><h2>分组目录</h2>'
                     '<p>每组按原总表顺序排列。较长的字段以省略号结尾，完整内容见 CSV。</p>'
                     '<nav aria-label="分组目录">')
        lines.extend(f'<a href="#group-{k}">{_GROUPS[k]} {counts[k]:,}</a>' for k in active)
        lines.append('</nav></section>')
        lines.extend(_group_section(key, buckets[key]) for key in active)
    lines.append('<footer>未联网、未改动原候选和审批状态。引用前仍需核验和人工审阅。</footer></main></html>\n')
    page = out / "reading_groups.html"
    _atomic_write_text(page, "\n".join(lines))
    return page


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="在本机按重点词给一次初筛的结果分组，不改变候选。")
    parser.add_argument("--run", required=True, type=Path, help="含运行清单的初筛结果目录")
    parser.add_argument("--word", action="append", required=True, help="重点词，可重复")
    parser.add_argument("--out-dir", type=Path, required=True, help="新结果目录")
    args = parser.parse_args(argv)
    try:
        data, buckets = prepare(args.run, args.word)
        args.out_dir.mkdir(parents=True, exist_ok=False)
        print(write_groups(args.out_dir, data, buckets))
    except (ValueError, OSError) as exc:
        print(f"未完成。{exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
