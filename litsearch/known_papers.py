"""Offline view of known DOI coverage. Only rows, identifiers and aggregate counts are shown."""
from __future__ import annotations

import json
from collections import defaultdict
from html import escape
from pathlib import Path

from .outputs import _atomic_write_text, _write_csv
from .review_overview import _STYLES


_STATES = {
    "not_in_input": ("输入未见", "在原数据库用 DOI 查找，核对来源、关键词和取回范围。"),
    "not_screened": ("未进入筛选", "核对原始记录、编号冲突和去重情况。"),
    "not_retained": ("筛选后未保留", "检查初筛理由、文献类型和题名或摘要中的用词。"),
    "retained": ("已保留", "仍需核对论文身份、撤稿或更正记录和原文。"),
}


def input_check_note(run: dict) -> str:
    """Treat a batch conflict as a reason to look locally before repeating a search."""
    files = run.get("input_check_files", [])
    if "batch_changes.csv" in files:
        return (f"本批冲突不一定涉及未见的 {len(run['not_in_input']):,} 个 DOI。"
                "按 DOI 查 batch_changes.csv 的“合并后未入选”和 import_issues.csv。")
    changes = [name for name in ("page_changes.csv", "source_changes.csv") if name in files]
    hint = f"先在{'、'.join(changes)} 查看“仅第一轮”的核对原因，再" if changes else "先"
    return (f"有 {len(run['not_in_input']):,} 个 DOI 在输入中未见。本批书目冲突不一定涉及这些 DOI。"
            f"请{hint}按 DOI 查 import_issues.csv，核对各来源后再决定是否补检索。")


def _version_sources(report, names):
    """Keep warnings across exports, without changing DOI counts or inferring a retraction."""
    sources = defaultdict(list)
    if ref := report.get("reference"):
        marked = set(ref["version_check_rows"])
        for doi, positions in ref["doi_rows"].items():
            if not marked.isdisjoint(positions):
                sources[doi].append("书目")
    for name, run in zip(names, report["runs"]):
        for doi in run["version_check_dois"]:
            sources[doi].append(name)
    return {doi: "、".join(labels) for doi, labels in sources.items()}


def _rows(report, states, names, sources):
    def results(doi):
        return {"DOI": doi, "版本线索来自": sources.get(doi, ""),
                **{name: state[doi] for name, state in zip(names, states)}}

    ref = report.get("reference")
    if not ref:
        for doi in sorted(states[0]):
            yield results(doi)
        return
    by_row = {pos: doi for doi, numbers in ref["doi_rows"].items() for pos in numbers}
    skipped, links = set(ref["skipped_rows"]), set(ref["doi_url_only_rows"])
    marked = set(ref["version_check_rows"])
    for pos in range(1, ref["entries"] + 1):
        doi = by_row.get(pos, "")
        if not doi:
            yield {"书目序号": pos, "书目提示": "未读入" if pos in skipped else "缺 DOI",
                   "版本线索来自": "书目" if pos in marked else ""}
            continue
        notes = []
        if pos != ref["doi_rows"][doi][0]:
            notes.append("重复，已合并计数")
        if pos in links:
            notes.append("DOI 仅见于网址")
        yield {"书目序号": pos, "书目提示": "，".join(notes), **results(doi)}


def _preview(ids):
    shown = "、".join(escape(key[:150]) + ("…" if len(key) > 150 else "") for key in ids[:8])
    return shown + (" 等，完整列表见 CSV" if len(ids) > 8 else "")


def write_coverage(out: Path, report: dict) -> tuple[Path, bool]:
    """Write the assistant's one- or two-run report into a new, private results folder."""
    runs = report["runs"]
    names = ["第一次", "第二次"] if len(runs) == 2 else ["本次"]
    states = [{doi: label for field, (label, _) in _STATES.items() for doi in run[field]} for run in runs]
    ref = report.get("reference")
    sources = _version_sources(report, names)
    columns = (["书目序号", "书目提示"] if ref else []) + ["DOI", *names, "版本线索来自"]
    _write_csv(out / "known_coverage.csv", _rows(report, states, names, sources), columns)
    _atomic_write_text(out / "known_coverage.json", json.dumps(report, ensure_ascii=False, indent=2) + "\n")
    last = runs[-1]
    total = report["known_dois"]
    kept = last["hits"]["retained"]
    lines = ['<!doctype html><html lang="zh-CN"><meta charset="utf-8">',
             '<meta name="viewport" content="width=device-width, initial-scale=1">',
             '<meta http-equiv="Content-Security-Policy" content="default-src \'none\'; style-src \'unsafe-inline\'">',
             '<title>已知文献查漏</title><style>', _STYLES,
             'section,header{overflow-wrap:anywhere} .terms th:first-child{width:34%}</style>',
             '<main><header><small>文献库助手　/　本机查漏</small>',
             f'<h1>{names[-1]}保留了清单中 {kept:,} / {total:,} 个 DOI</h1>',
             '<p>按 DOI 核对已保存的记录。清单之外还有多少相关论文，需要另行评估。</p>',
             '<div class="metrics">']
    for key, (label, _) in _STATES.items():
        lines.append(f'<div><b>{len(last[key]):,}</b>{label}</div>')
    lines.append('</div></header>')
    warnings = []
    if flagged := sorted(set(last["retained"]).intersection(sources)):
        warnings.append(f"{names[-1]}已保留的 {len(flagged):,} 个 DOI 需先核对版本。{_preview(flagged)}")
    if sources or (ref and ref["version_check_rows"]):
        warnings.append("书目或结果中有撤稿、更正、预印本等版本线索。请看 CSV 的“版本线索来自”列，"
                        "回查原始来源。导出时可能丢失标记，空白也需要核验。")
    partial = [name for name, run in zip(names, runs) if run["input_status"] == "partial"]
    if partial:
        warnings.append("、".join(partial) + "输入不完整，只统计已取回的记录。")
    for name, run in zip(names, runs):
        if run["input_status"] != "partial" and run["status"] == "completed_with_warnings":
            warnings.append(f"{name}运行有提醒，请先看原结果。")
        if run["integrity"] != "sha256_and_counts":
            warnings.append(f"{name}缺少文件校验值，只核对了记录条数。")
        if run["review_input_supplied"]:
            warnings.append(f"{name}使用了人工判断文件，保留情况可能受其影响。")
    if len(runs) == 2 and runs[0]["topic_hash"] != last["topic_hash"]:
        warnings.append("两次课题或检索词不同，请先确认比较范围。")
    if len(runs) == 2 and all(run["input_records_sha256"] for run in runs):
        if runs[0]["input_records_sha256"] != last["input_records_sha256"]:
            warnings.append("两次原始记录文件不同。来源、取回范围或导出字段的变化都可能影响保留数量。")
    if ref and (ref["no_doi_rows"] or ref["skipped_rows"]):
        warnings.append(f'有 {len(ref["no_doi_rows"]):,} 条缺 DOI，{len(ref["skipped_rows"]):,} 条未读入。'
                        '两类均未计入分母，请按 CSV 中的书目序号核对。')
    if warnings:
        lines.append('<aside><h2>先看范围</h2>' + ''.join(f'<p>{w}</p>' for w in warnings) + '</aside>')
    lines.append('<section><h2>逐步核对</h2><table class="terms"><thead><tr>'
                 '<th scope="col">运行</th><th scope="col">输入命中</th><th scope="col">进入筛选</th>'
                 '<th scope="col">清单中保留</th><th scope="col">全部候选</th></tr></thead><tbody>')
    for name, run in zip(names, runs):
        stats = run["hits"]
        lines.append(f'<tr><th scope="row">{name}<small>{escape(run["topic"][:160])}</small></th>'
                     f'<td>{stats["raw"]:,}</td><td>{stats["deduplicated"]:,}</td><td>{stats["retained"]:,}</td>'
                     f'<td>{run["retained_candidates"]:,}</td></tr>')
    lines.append('</tbody></table><small>前三项只数已知清单的不同 DOI。全部候选包含清单外和没有 DOI 的记录，'
                 '便于估算阅读量。</small>')
    if len(runs) == 2:
        before, after = (set(r["retained"]) for r in runs)
        for heading, keys in (("新增保留", after - before), ("不再保留", before - after)):
            lines.append(f'<p><strong>{heading} {len(keys):,}</strong>　{_preview(sorted(keys))}</p>')
    for name, run in zip(names, runs):
        if run.get("input_check_files"):
            lines.append(f'<p><strong>{name}</strong>　{escape(input_check_note(run))}</p>')
    if ref:
        lines.append(f'<p>书目共 {ref["entries"]:,} 条，其中 {len(ref["doi_url_only_rows"]):,} 条仅在网址中找到 DOI。</p>')
    lines.append(f'<p>重复 {report["duplicate_rows"]:,} 行，同一 DOI 只计一次。编号相同也需核对题名和原文。</p>'
                 '<nav><a href="known_coverage.csv">打开完整查漏清单</a>'
                 '<a href="known_coverage.json">查看核对数据</a></nav></section>')
    lines.append(f'<section><h2>接下来查什么</h2><p>按{names[-1]}结果分组，点击展开查看 DOI 和核对建议。</p>')
    for key, (label, action) in _STATES.items():
        if ids := last[key]:
            if key == "not_in_input" and last.get("input_check_files"):
                action = "先按上方提示核对，再决定是否补检索。"
            lines.append(f'<details><summary>{label}　{len(ids):,}</summary><p>{action}</p>'
                         f'<small>{_preview(ids)}</small></details>')
    lines.append('</section><footer>查漏只比较清单中的 DOI，不代表全部文献的召回率，也不改变审核状态。'
                 '报告含 DOI 和课题信息，请保存在可信位置。</footer></main></html>')
    page = out / "known_coverage.html"
    _atomic_write_text(page, "\n".join(lines))
    return page, bool(warnings or kept < total)
