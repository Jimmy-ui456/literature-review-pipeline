"""Local, prediction-free assignment and post-label diagnostics for candidate screening."""
from __future__ import annotations

import json
from html import escape
from pathlib import Path

from .outputs import _atomic_write_text, _write_csv
from .review_overview import _STYLES
from .screening_benchmark import _Case, _FIELDS, _METRIC_NAMES, _score, _template
from .screening_sheet import SheetTooLarge


def _page(out: Path, name: str, title: str, body: list[str]) -> Path:
    page = out / name
    _atomic_write_text(page, "\n".join([
        '<!doctype html><html lang="zh-CN"><meta charset="utf-8">',
        '<meta name="viewport" content="width=device-width, initial-scale=1">',
        '<meta http-equiv="Content-Security-Policy" content="default-src \'none\'; style-src \'unsafe-inline\'">',
        '<title>抽样评测</title><style>', _STYLES,
        'section,header{overflow-wrap:anywhere}.terms th:first-child{width:32%}'
        '.terms td small{display:block}.terms tbody td:nth-child(3){font-weight:inherit;color:inherit}'
        '@media(max-width:520px){.terms th:first-child{width:27%}.terms small{font-size:12px}}',
        '</style><main><header><small>文献库助手　/　抽样评测</small>', f'<h1>{title}</h1>',
        *body, '<footer>只检查已取回文献的初筛效果。评测不会改变审核结果或批准引用。</footer></main></html>\n'
    ]))
    return page


def _warnings(context: dict) -> list[str]:
    flags = []
    runs = context["runs"]
    partial = sum(row["input_status"] == "partial" for row in runs)
    if partial:
        flags.append(f"有 {partial} 次检索未完整取回结果。请检查页数上限和来源提示。")
    if any(row["status"] == "completed_with_warnings" and row["input_status"] != "partial" for row in runs):
        flags.append("原运行有提醒，请查阅原报告。")
    if any(row["integrity"] != "sha256_and_counts" for row in runs):
        flags.append("部分运行缺少文件校验值，只核对了条数。")
    if any(row["review_input_supplied"] for row in runs):
        flags.append("原运行用过审核文件，本次不继承已有判断。")
    return ['<aside><strong>请留意</strong>　' + ''.join(flags) + '</aside>'] if flags else []


def write_assignment(out: Path, cases: dict[str, _Case], context: dict) -> tuple[Path, str, bool]:
    """Give a reader the original text without copying predictions, private paths or prior decisions."""
    sheet = out / "blind.xlsx"
    try:
        _template(sheet, cases)
    except SheetTooLarge:
        sheet = out / "blind.csv"
        _template(sheet, cases)
    csv = sheet.suffix == ".csv"
    names = {case.topic: case.fields[0] for case in cases.values()}
    sampling = context["sampling"]
    _atomic_write_text(out / "sampling.json", json.dumps(context, ensure_ascii=False, indent=2) + "\n")
    warnings = _warnings(context)
    body = [f'<p>{len(names)} 个课题，初筛判断已隐藏。</p></header>', *warnings]
    if csv:
        body.append('<aside>内容超过 Excel 上限，已改用 CSV 保存完整字段。'
                    '请用能保留原始换行和长文本的工具按 UTF-8 编辑，避免用 Excel 打开后另存。</aside>')
    body.append(f'<section><h2>填写 <a href="{sheet.name}">{sheet.name}</a></h2>')
    if not csv:
        body.append('<details><summary>用 CSV 保护易被改写的原文</summary>'
                    '如回车符、_x0041_。每个目录用一个 --run。保留换行，存为 UTF-8。'
                    '<p><code>python -m litsearch.screening_benchmark --run "结果目录" '
                    f'--per-topic {sampling["per_topic"]:d} --seed {sampling["seed"]:d} --template blind.csv</code></p></details>')
    body += [
        '<p>按研究问题定纳入条件，独立读题名和摘要。只填第一列，勿删行。</p>'
        '<ul><li><strong>纳入</strong>　值得读全文</li>'
        '<li><strong>排除</strong>　不符合研究问题</li>'
        '<li><strong>待定或留空</strong>　信息不足，暂不计入比例</li></ul></section>',
        '<section><h2>保存后回到“抽样评测”</h2>'
        f'<p>复测保留原目录、每题上限 {sampling["per_topic"]:,} 条和组号 {sampling["seed"]:d}。'
        '选“已填表格”，点“计算评测结果”。换组重抽可能重叠。</p>'
        '<table class="terms"><thead><tr><th scope="col">课题</th><th scope="col">可抽取</th>'
        '<th scope="col">本次抽到</th></tr></thead><tbody>']
    for key, row in sampling["topics"].items():
        body.append(f'<tr><th scope="row">{escape(names[key][:160])}</th>'
                    f'<td>{row["available"]:,}</td><td>{row["selected"]:,}</td></tr>')
    body.append('</tbody></table><small>同课题同编号只计一次。表含原题名与摘要，请妥善保管。</small></section>')
    return _page(out, "blind_guide.html", f'抽到 {len(cases):,} 条', body), sheet.name, bool(warnings) or csv


def _rate(value: float | None) -> str:
    return "—" if value is None else f"{value:.1%}"


def _scores(title: str, stats: dict) -> str:
    tp = stats["tp"]
    ratios = (("precision", tp, tp + stats["fp"]), ("recall", tp, tp + stats["fn"]),
              ("accuracy", tp + stats["tn"], stats["labeled"]))
    cells = ''.join(f'<td>{_rate(stats[key])}<small>{n:,}/{d:,}</small></td>' if d else '<td>—</td>'
                    for key, n, d in ratios)
    return (f'<tr><th scope="row">{escape(title[:160])}<small>已判 {stats["labeled"]:,} / {stats["total"]:,}</small></th>'
            + cells + '</tr>')


def _mistakes(report: dict, cases: dict[str, _Case], labels: dict[str, str]):
    positions = {key: number for number, key in enumerate(labels, 2)}
    for kind, code in (("漏收", "false_negatives"), ("误收", "false_positives")):
        for key in report[code]:
            fields = dict(zip(_FIELDS[1:], cases[key].fields, strict=True))
            yield {"类型": kind, "填表行号": positions[key], "人工判断": labels[key], **fields}


def write_scores(out: Path, cases: dict[str, _Case], labels: dict[str, str], context: dict) -> tuple[Path, dict, bool]:
    report = {**_score(cases, labels), **context}
    _atomic_write_text(out / "metrics.json", json.dumps(report, ensure_ascii=False, indent=2) + "\n")
    totals = report["pooled"]
    warnings = _warnings(context)
    mistakes = list(_mistakes(report, cases, labels))
    if mistakes:
        _write_csv(out / "screening_errors.csv", mistakes,
                   ["类型", "填表行号", "课题", "题名", "人工判断", "DOI", "PMID", "样本ID"])
    counts = (("值得读且已保留", "tp"), ("漏收", "fn"), ("误收", "fp"), ("正确排除", "tn"))
    body = ['<div class="metrics">', *(f'<div><b>{totals[key]:,}</b>{name}</div>' for name, key in counts),
            '</div><p>只按本次已判断的样本计算。检索时没有取回的论文不在评测范围内。</p></header>', *warnings]
    if totals["pending"]:
        body.append(f'<section><h2>还有 {totals["pending"]:,} 条未判断</h2>'
                    f'<p>其中程序保留 {totals["pending_retained"]:,} 条，筛掉 {totals["pending_filtered"]:,} 条。'
                    '补齐判断后，比例可能变化。</p><details><summary>全部判完后，比例可能怎样变？</summary>')
        for key, (low, high) in totals["completion_bounds"].items():
            if low != high:
                body.append(f'<p>{_METRIC_NAMES[key]}可能在 {_rate(low)} 到 {_rate(high)} 之间。</p>')
        body.append('</details></section>')
    body += ['<section><h2>按课题看初筛效果</h2>'
             '<p>查准率看保留的文章里多少值得读。召回率看取回且值得读的文章里留下多少。准确率把正确排除也算进去。</p>'
             '<table class="terms"><thead><tr><th scope="col">课题</th><th scope="col">查准率</th>'
             '<th scope="col">召回率</th><th scope="col">准确率</th></tr></thead><tbody>']
    for row in report["topics"].values():
        body.append(_scores(row["name"], row))
    if len(report["topics"]) > 1:
        body.append(_scores("合计", totals))
    body.append('</tbody></table><small>比例下方是本批实际条数。没有可计算的分母时显示“—”。合计直接合并样本。</small></section>')
    if mistakes:
        body.append('<section><h2>先回看这些文章</h2><p>漏收是你想读、程序没有保留的文章。误收是你排除、程序却保留的文章。'
                    '行号对应本次选中的表格，排序后请用样本 ID 查找。</p><ul>')
        for row in mistakes[:10]:
            body.append(f'<li><strong>{row["类型"]} · 第 {row["填表行号"]} 行</strong>　{escape(row["题名"][:220])}'
                        f'<small>{escape(row["课题"][:160])}</small></li>')
        body.append(f'</ul><nav><a href="screening_errors.csv">查看全部 {len(mistakes):,} 条差异</a></nav></section>')
    body.append('<section><h2>本次怎样算</h2><p>从去重后的题名、摘要和文献类型重新跑默认初筛。'
                '未沿用过去的审批、核验摘要、分数阈值或仅看核心文献的开关。要查没搜到的论文，请另用“检索查漏”。</p>'
                '<nav><a href="metrics.json">查看完整评测数据</a></nav></section>')
    title = f'已判断 {totals["labeled"]:,} / {totals["total"]:,} 条'
    return _page(out, "screening_score.html", title, body), totals, bool(warnings or mistakes or totals["pending"])
