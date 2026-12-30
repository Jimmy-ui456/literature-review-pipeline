"""Offline report, paper-to-question ledger and condition-preserving comparison table."""
from __future__ import annotations

import json
from collections import defaultdict
from html import escape as h
from pathlib import Path

from .outputs import _write_csv
from .synthesis_coverage import write_coverage
from .synthesis_draft import Block
from .synthesis_editor import editor
from .synthesis_plan import LEAD_GROUPS, ROLES, recovery_budgets
from .synthesis_repeats import comparison_rows
from .synthesis_sources import Catalog, Claim

_STYLE = """
*{box-sizing:border-box}body{margin:0 auto;background:#f4f6f4;color:#193932;font:16px/1.65 system-ui,"Microsoft YaHei",sans-serif;
max-width:1200px;padding:36px 5% 64px;overflow-wrap:anywhere}h1,h2,h3,p{margin:0 0 .6em}
h1{line-height:1.28;font-size:clamp(26px,4vw,39px);letter-spacing:-.02em}h2{font-size:21px}h3{font-size:16px}
a{color:#086958;text-underline-offset:3px}a:hover{color:#273d9c}
small,.hint{display:block;font-size:14px;color:#50665e}header{margin:12px 0 18px}header small{letter-spacing:.1em;font-weight:650}
.spread,.actions,nav{display:flex;align-items:center;gap:8px 14px;flex-wrap:wrap}.spread{justify-content:space-between}
nav{margin:12px 0 24px;font-size:14px}.wide{flex:1;min-width:160px}
.stats{display:grid;grid-template-columns:repeat(4,1fr);margin:18px 0 12px;border-block:1px solid #cfdbd4}
.stats>div{padding:16px 0}.stats b{font-size:28px;display:block;line-height:1.3}
label{font-size:14px;font-weight:600;display:block}input,select,textarea,button{font:inherit;color:inherit;max-width:100%;
border:1px solid #adc4ba;border-radius:6px;padding:7px 10px;background:#fff}
input:not([type=checkbox]):not([type=search]),select,textarea{width:100%;display:block;margin:3px 0 9px}
textarea{resize:vertical}input[type=checkbox]{accent-color:#006752;min-width:16px;height:16px}
button{cursor:pointer;font-weight:600;font-size:14px}button:hover{background:#e7f5f0}
button:disabled{opacity:.5;cursor:default}.solid{color:white;background:#096355;border-color:#096355}.solid:hover{background:#134a40}
article,.box{background:white;border:1px solid #d8e2dd;padding:20px 24px;border-radius:12px;margin:16px 0}
article h2{margin:0}.number{font:600 14px ui-monospace,monospace;color:#546c61;letter-spacing:.02em}
.badge{font-size:13px;background:#e0f1e7;padding:3px 9px;border-radius:4px;color:#065b42}.warn,.warning{color:#904311}
.lead-list{list-style:none;padding:0}.lead-list li{padding:10px 0;border-top:1px solid #dae5df}
.lead-list li:first-child{border-top:0}.lead-list small{margin-top:3px}.lead-list a{margin-right:8px}
.lead-group{padding:8px 0;border-top:1px solid #dae5df}.lead-group summary{margin:0}
.warn{background:#fff0d7}summary{cursor:pointer;color:#095e52;font-weight:600;margin:6px 0}
ul,ol{margin:6px 0;padding-left:22px}li{margin:4px 0}blockquote{border-left:3px solid #97bbae;padding-left:14px;margin:8px 0}
.lead{margin-top:14px;font-weight:600}.wip{color:#91420d}.bar{background:#e0e7e3;border-radius:4px;overflow:hidden;height:9px}
.bar span{display:block;background:#217965;height:100%}.row{display:grid;align-items:center;grid-template-columns:minmax(100px,1fr) 2fr 70px;gap:16px;padding:5px 0}
code{font-family:Consolas,monospace;font-size:.9em;white-space:pre-wrap;overflow-wrap:anywhere}
article code:target{scroll-margin-top:7rem;background:#def2e6;outline:2px solid #217965}
dialog{color:inherit;border:none;border-radius:16px;padding:24px;width:min(870px,95vw);max-height:95vh}
dialog::backdrop{background:#0a2420a6}fieldset{border:0;margin:0 0 10px;padding:0;min-width:0}
.pair{display:grid;gap:0 18px;grid-template-columns:1fr 1fr}#candidates{margin:9px 0;max-height:29vh;overflow:auto;border-block:1px solid #d8e2dd}
#candidates label{display:flex;gap:10px;padding:10px 0;border-bottom:1px solid #edf1ef}
#candidates label.with-quotes{padding-bottom:0;border-bottom:0}
#candidates details{padding:0 0 5px 32px;border-bottom:1px solid #d8e2dd}
#candidates blockquote{margin:8px 0}#candidates blockquote small::before{content:"证据编号　"}
#candidates small{font-weight:400}#min_papers{width:88px}
#coverage svg{display:block;width:100%;height:auto}#coverage-view{scroll-margin-top:84px}
.coverage-rows{display:none}.coverage-rows li{padding:6px 0;border-bottom:1px solid #e2ebe5}
.coverage-rows .badge{display:inline-block;white-space:nowrap}
@media(max-width:930px){#coverage svg{display:none}.coverage-rows{display:block}}
@media(max-width:620px){body{padding:16px 4%}.stats{grid-template-columns:1fr 1fr}.stats>div{padding:9px 0}.pair{display:block}
article,.box,dialog{padding:14px}h2{font-size:18px}.row{grid-template-columns:1fr 1fr 55px;gap:8px}}
@media print{body{background:white;padding:0}nav,button,dialog{display:none}article{break-inside:avoid}details>*{display:block}}
"""


def write_tables(folder: Path, blocks: list[Block], catalog: Catalog) -> None:
    mapping, checks = [], []
    owners = defaultdict(list)
    for block in blocks:
        item = block.item
        base = {"问题编号": item.uid, "章节": item.spec["section"], "问题": item.spec["question"]}
        for row in item.linked:
            owners[row.uid].append(item.uid)
            mapping.append({**base, "关联": "已关联", "论点编号": row.uid, "已审表述": row.data["text"],
                            "文献用途": ROLES[row.paper["role"]], "文献编号": row.key, "题名": row.paper["title"],
                            "位置": row.location, "证据编号": " ".join(row.data["evidence_ids"]),
                            "来源组": " ".join(map(str, row.runs))})
        for key, reason in item.rejected.items():
            mapping.append({**base, "关联": reason, "论点编号": key})
        if item.gaps:
            mapping.append({**base, "关联": "，".join(item.gaps)})
        for line, level, reason in block.findings():
            checks.append({**base, "本问题行号": line or "", "检查结果": level, "核对事项": reason,
                           "对应文字": block.sentences[line-1].text if line else "", "版本变化": block.changes,
                           "锁定": "是" if block.locked else "否"})
    _write_csv(folder / "evidence_map.csv", mapping,
               ["问题编号", "章节", "问题", "关联", "论点编号", "已审表述", "文献用途", "文献编号",
                "题名", "位置", "证据编号", "来源组"])
    _write_csv(folder / "audit.csv", checks, ["问题编号", "章节", "问题", "本问题行号", "检查结果", "核对事项",
                                            "对应文字", "版本变化", "锁定"])
    inventory, comparisons = [], []
    for key, row in catalog.claims.items():
        base = {"使用位置": " ".join(owners.get(key, [])), "论点编号": key, "已审表述": row.data["text"],
                "文献编号": row.key, "位置": row.location}
        inventory.append({**base, "题名": row.paper["title"], "文献用途": ROLES[row.paper["role"]],
                          "状态": row.caution or ("已关联" if key in owners else "尚未使用"),
                          "来源组": " ".join(map(str, row.runs))})
        if key in owners and row.data["kind"] == "quantitative":
            context = row.data["context"]
            comparisons.append({**base, "指标": context.get("metric_name") or context["metric"],
                                "数值": context["value"], "单位": context["unit"], "对照": context["comparator"],
                                "限制": context["limitations"], "全部条件": json.dumps(context, ensure_ascii=False)})
    base_fields = ["使用位置", "论点编号", "已审表述", "文献编号", "位置"]
    _write_csv(folder / "claims.csv", inventory, [*base_fields, "题名", "文献用途", "状态", "来源组"])
    _write_csv(folder / "comparison.csv", comparisons,
               [*base_fields, "指标", "数值", "单位", "对照", "限制", "全部条件"])


def _claim(row: Claim, point_id: str = "") -> str:
    evidence = row.data["evidence"]
    places = row.locations
    multiple = len(evidence) > 1
    header = row.paper["title"] + " · " + row.key
    if len(places) == 1:
        header += " · " + places[0]
    cards = []
    for i, card in enumerate(evidence):
        label = places[i] + "　" + card["id"] if multiple else card["id"]
        cards.append(f'<blockquote>{h(card["quote"])}<small>{h(label)}</small></blockquote>')
    # The same claim can occur in many sections. Keep the target inside both
    # disclosures so navigating to it reveals this question's original quotes.
    target = f' id="ref-{point_id}-{row.uid}" tabindex="-1"' if point_id else ""
    return (f'<li>{h(row.text)}<small>{h(header)}</small><details{" open" if multiple else ""}>'
            f'<summary>原句与编号</summary><code{target}>{row.uid}</code>{"".join(cards)}</details></li>')


def _point(block: Block, n: int) -> str:
    item = block.item
    status = "已锁定" if block.locked else "已列入核对稿" if block.exportable else "待核对"
    html = [f'<article id="q-{item.uid}"><div class="spread"><span class="number">{n:02} / {item.uid}</span>',
            f'<span class="badge{"" if block.exportable else " warn"}">{status} · {block.changes}</span></div>',
            f'<div class="spread"><h2>{h(item.spec["section"])}</h2>',
            f'<button data-edit="{item.uid}">编辑与选证据</button></div>',
            f'<p class="lead">{h(item.spec["question"])}</p>']
    criteria = [ROLES[item.spec["role"]], f'{item.papers} / {item.spec["min_papers"]} 篇']
    if item.spec["pdf"]:
        criteria.append("需 PDF 证据")
    if item.spec["quantitative"]:
        criteria.append("需定量论点")
    if item.suggestions:
        criteria.append(f"{len(item.suggestions)} 项可能相关，点编辑查看")
    html.append('<p class="hint">' + " · ".join(criteria) + '</p>')
    for line, level, reason in block.findings():
        where = f"第 {line} 行 · " if line else ""
        label = "已锁定，曾提示" if level == "待确认" and block.locked else level
        html.append(f'<div class="{"hint" if level == "提示" else "wip"}">{label}　{where}{h(reason)}</div>')
    for key, reason in item.rejected.items():
        html.append(f'<div class="wip">{key}　{h(reason)}</div>')
    if block.sentences:
        html.append('<h3 class="lead">工作稿</h3><ol>')
        for sentence in block.sentences:
            links = " · ".join(f'<a href="#ref-{item.uid}-{r.uid}" title="核对原句与编号">{r.uid}</a>'
                               for r in sentence.refs)
            html.append(f'<li>{h(sentence.text)}<small>{links}</small></li>')
        html.append('</ol>')
    if item.linked:
        html.append(f'<details><summary>核对 {len(item.linked)} 个已审论点和原句</summary><ul>')
        html.extend(_claim(row, item.uid) for row in item.linked)
        html.append('</ul></details>')
    if item.gaps:
        if item.next_steps:
            steps = " · ".join(f"{label} {count} 条" for label, count in item.next_steps.most_common())
            html.append('<p>已有相关线索　' + h(steps) + '。<a href="reading_leads.csv">查原表序号</a></p>')
        terms = "、".join(map(h, item.spec["terms"]))
        html.append(f'<p class="hint">补检索词　{terms or "尚未填写，可在编辑中补充"}</p>')
        if item.deferred_dois:
            how = "单批最多 100 个标识符，请拆分或增加相关检索词" if terms else "请为本问题补充相关检索词"
            html.append(f'<p class="wip">未列入补查计划的 DOI　{h("、".join(item.deferred_dois))}。{how}。</p>')
    return "".join(html) + "</article>"


def _lead_preview(row: dict) -> str:
    limit = 8
    ids = row["涉及问题"].split()
    required = row["指定 DOI 的问题"].split()
    advice = row["按问题核对"]
    if len(ids) > limit:
        # Only shorten a shared instruction. The original queue action can
        # predate a cross-batch hold or a question's full-text requirement.
        prefix = "、".join(ids) + " · "
        advice = (advice[len(prefix):] if advice.startswith(prefix)
                  else "各问题的核对要求不同，请查看线索表的“按问题核对”列")

    def links(keys: list[str]) -> str:
        return "".join(f'<a href="#q-{uid}">{uid}</a>' for uid in keys)

    if required:
        targets = set(required)
        other = [uid for uid in ids if uid not in targets]
        anchors = "指定 DOI 的问题　" + links(required[:limit])
        if other and len(required) < limit:
            anchors += "　其他命中　" + links(other[:limit - len(required)])
    else:
        anchors = links(ids[:limit])
    if len(ids) > limit:
        anchors += f"　共 {len(ids)} 个问题"
        if required and len(required) < len(ids):
            anchors += f"，其中 {len(required)} 个指定此 DOI"
        anchors += "，完整列表见线索表"
    return f'<small>{h(advice)}</small><small>{anchors}</small>'


def _comparisons(groups: list[tuple[int, ...]]) -> str:
    if not groups:
        return ""
    group_limit, row_limit = 32, 16
    html = [f'<details class="lead-group"><summary>跨批对照 · {len(groups):,} 组待核记录有差异</summary>',
            '<p>线索表中的题名、编号和核对要求相同，但保存的书目信息、摘要或 PMCID 有差异。'
            '格式差异也会触发提示。请按<a href="reading_leads.csv">完整线索表</a>的原始顺序找到两条记录，'
            '再按来源组和总表序号逐批核实。</p>']
    if len(groups) > group_limit:
        html.append(f'<small>这里只列出前 {group_limit} 组，其他记录请逐批查看原表。</small>')
    html.append('<ol>')
    for rows in groups[:group_limit]:
        line = f'L{rows[0]} 与 L{rows[1]}'
        if len(rows) > 2:
            line += '　同组另见 ' + '、'.join(f'L{i}' for i in rows[2:row_limit])
        if len(rows) > row_limit:
            line += f'，还有 {len(rows) - row_limit:,} 条未列出'
        html.append(f'<li>{line}</li>')
    return "".join(html) + '</ol></details>'


def _reading(leads: list[dict], summary: dict, catalog: Catalog | None = None) -> str:
    """Show a bounded set from each group. Frequent verification gaps mustn't bury readable cards."""
    if not leads:
        return ""
    preview_limit, reference_limit = 5, 8
    # An original review hold alone is not an additional source caution.
    cautions = set()
    if catalog is not None and summary["lead_groups"]["hold"] > preview_limit:
        cautions = {(row.run, row.number) for row in catalog.leads if row.caution}
    sample = defaultdict(list)
    hidden, references = 0, []
    for ordinal, row in enumerate(leads, 1):
        group = row["复核分组"]
        if len(sample[group]) < preview_limit:
            sample[group].append((ordinal, row))
        elif group == LEAD_GROUPS["hold"] and (row["来源组"], row["总表序号"]) in cautions:
            hidden += 1
            if len(references) < reference_limit:
                references.append(f"L{ordinal}")
    html = ['<section class="box" id="reading"><div class="spread"><h2>先看手头有哪些材料</h2>',
            '<a href="reading_leads.csv">下载完整线索表</a></div>',
            f'<p>{len(leads):,} 条原记录对应 {summary["lead_matches"]:,} 次问题匹配。'
            '同一来源的同一行只列一次。命中词或 DOI 只用于安排阅读，尚未计入证据。</p>',
            '<p class="hint">L1 是完整线索表的第一条数据，表头不计。请按原顺序查找。'
            f'每组最多预览 {preview_limit} 条，点击问题编号可跳转。</p>',
            '<p class="hint">来源 1 指本次输入的第一个结果目录。总表序号按该目录下的 '
            '<code>all_screened_records.json</code> 原顺序从 1 开始。<br>'
            '复核清单 <code>review_queue.csv</code> 按建议操作排序。请在对应列整格查找完整 DOI 或 PMID，'
            '再核对题名。缺号、重号、未找到或信息不一致时，回总表逐条核实。</p>']
    if summary.get("repeat_rows"):
        html.append(f'<p><a href="reading_checks.csv">跨批核对索引 · {summary["check_rows"]:,} 行</a>　'
                    f'有 {summary["repeat_groups"]:,} 组待核书目在不同批次完全相同，'
                    f'并排列出后少翻 {summary["repeat_rows"]:,} 行。'
                    '<small>索引只用于回查。请保留各批次的独立核验和审核记录。</small></p>')
    if hidden:
        html.append(f'<p class="wip">预览外有 {hidden:,} 条线索带额外风险提示。'
                    '<a href="reading_leads.csv">打开完整线索表</a>，'
                    f'按原顺序查看 {"、".join(references)} 的“按问题核对”列。')
        if hidden > reference_limit:
            html.append(f'这里只列出前 {reference_limit} 条，请在“先核对风险”分组查看其余提示。')
        html.append('</p>')
    if catalog is not None and summary["lead_groups"]["verify"] > 1:
        html.append(_comparisons(comparison_rows(catalog, leads)))
    for key, group in LEAD_GROUPS.items():
        count = summary["lead_groups"][key]
        if not count:
            continue
        opened = " open" if key == "read" or (key == "hold" and count <= 3) else ""
        html.append(f'<details class="lead-group"{opened}><summary>{group} · {count:,} 条</summary>'
                    '<ul class="lead-list">')
        for ordinal, row in sample[group]:
            ref = f'L{ordinal} · 来源 {row["来源组"]} · 总表第 {row["总表序号"]} 条'
            html.append(f'<li><small>{ref}</small>{h(row["题名"])}{_lead_preview(row)}</li>')
        html.append('</ul></details>')
    html.append('</section>')
    return "".join(html)


def _source_reminders(notes: dict[int, str]) -> str:
    limit = 8
    groups = defaultdict(list)
    for number, label in notes.items():
        groups[label].append(f'<a href="#source-{number}">来源 {number}</a>')
    html = ['<aside aria-label="原检索范围与提醒">']
    for label, links in groups.items():
        html.append(f'<p class="wip">{len(links)} 批{label}。　{"、".join(links[:limit])}</p>')
        if len(links) > limit:
            html.append(f'<details><summary>查看其余 {len(links)-limit} 批来源（{label}）</summary>'
                        f'{"、".join(links[limit:])}</details>')
    html.append('<small>按来源编号回到原结果目录，查看 review_overview.html 和 events.jsonl，'
                '核对检索范围与运行提示。</small></aside>')
    return "".join(html)


def _plan_owners(ids: list[str], *, links: bool) -> str:
    if not links:
        return h("、".join(ids))
    return "、".join(f'<a href="#q-{h(uid)}">{h(uid)}</a>' for uid in ids)


def _plan_directory(plans: list[dict], blocks: list[Block]) -> str:
    """Bound repeated anchors while keeping every term and DOI's owners visible."""
    def assignments():
        for batch in plans:
            yield from batch["terms"].values()
            yield from batch["dois"].values()

    # A shared search can repeat 500 question IDs on up to 200 lines.
    if sum(map(len, assignments())) <= 1500:
        return ""
    owners = {uid for ids in assignments() for uid in ids}
    ordered = [b.item.uid for b in blocks if b.item.uid in owners]
    return (f'<details class="plan-questions"><summary>按编号返回问题（{len(ordered)} 个）</summary>'
            f'<p>{_plan_owners(ordered, links=True)}</p></details>')


def _budget_warning(batch: dict, sources: int) -> str:
    """Count shared terms and DOI routes once. Further pages depend on the results."""
    seeds = len(batch["dois"])
    budget = recovery_budgets(has_dois=bool(seeds))
    limit = min(budget.requests, budget.pages)
    first = len(batch["terms"]) * sources + seeds
    if first > limit:
        extra = "、每个 DOI 解析一次" if seeds else ""
        reason = f"每个词在每个来源查一页{extra}，首轮需 {first} 页，已超出预算。"
    elif budget.depth and first + 2 * seeds > limit:
        reason = (f"若每个 DOI 再查一页参考文献和一页引用它的文献，连同首轮共需 {first + 2 * seeds} 页，"
                  "可能超出预算。")
    else:
        return ""
    fields = "coverage 和 seed_routes" if seeds else "coverage"
    return (f'<p class="wip">预算提示　本批最多 {budget.pages} 页、{budget.requests} 次请求。{reason}'
            f'执行后请在 discovery.json 中核对 {fields}，区分未查询和零命中。</p>')


def write_report(folder: Path, outline: dict, catalog: Catalog, blocks: list[Block], summary: dict,
                 plans: list[dict], leads: list[dict], changes: list[dict] | None = None) -> None:
    title = h(outline["title"])
    html = ['<!doctype html><html lang="zh-CN"><head><meta charset="UTF-8">',
            '<meta name="viewport" content="width=device-width,initial-scale=1">',
            '<meta http-equiv="Content-Security-Policy" content="default-src \'none\'; style-src \'unsafe-inline\'; '
            'script-src \'unsafe-inline\'; form-action \'none\'; base-uri \'none\'">',
            f'<title>综述编排 · {title}</title><style>{_STYLE}</style></head><body>',
            '<header><div class="spread"><small>综述编排　/　本地核对</small>',
            '<button class="solid" id="edit-open" data-edit="">编辑大纲与关联</button></div>',
            f'<h1>{title}</h1></header><div class="stats">']
    for label, value in [("问题已配齐所需文献", f'{len(blocks)-summary["gaps"]} / {len(blocks)}'),
                         ("待补或待修正", summary["gaps"]), ("尚未关联的已审论点", summary["unused"]),
                         ("列入核对稿的问题", summary["exported_points"])]:
        html.append(f'<div><b>{value}</b><small>{label}</small></div>')
    html.append('</div>')
    if not catalog.claims:
        html.append('<p>还没有可关联的已审论点。可先编辑每节要回答的问题和检索词，完成原文核查与人工审核后再关联。</p>')
    else:
        html.append('<p>先看缺口，点“编辑与选证据”分配论点。篇数按文献编号统计，同一篇可支持多个问题。'
                    '已配齐仅表示满足筛选条件，仍须判断证据能否回答问题。</p>')
    if summary["withheld"]:
        html.append(f'<p class="wip">{summary["withheld"]} 个论点因多轮结果冲突等原因暂停使用，详见全部已审论点。</p>')
    if summary["manual_citations"]:
        html.append(f'<p class="wip">{summary["manual_citations"]} 篇引用需手动核对标识符，无法直接按 DOI 转换。</p>')
    notes = {}
    for i, run in enumerate(catalog.runs, 1):
        if i in catalog.partial_runs:
            notes[i] = "原检索只返回部分结果"
        elif run["status"] == "completed_with_warnings":
            notes[i] = "运行有提醒"
    if notes:
        html.append(_source_reminders(notes))
    html.append('<nav>')
    html.append('<a href="#coverage-view">文献覆盖与共用</a>')
    if leads:
        html.append('<a href="#reading">已有阅读线索</a>')
    html.append('<a href="#search">补检索计划</a><a href="evidence_map.csv">章节证据表</a>'
                '<a href="claims.csv">全部已审论点</a><a href="comparison.csv">定量比较表</a>'
                '<a href="audit.csv">核查意见</a><a href="draft.txt">工作稿</a><a href="outline.json">大纲</a>')
    if summary["exported_points"]:
        if summary["word"]:
            html.append('<a href="manuscript.docx">Word 核对稿</a>')
        html.append('<a href="manuscript.md">Markdown</a><a href="manuscript.tex">LaTeX</a>'
                    '<a href="cited.bib">引用书目</a>')
    html.append('</nav>')
    if changes is not None:
        html.append(f'<details class="box"><summary>与上一版相比 · 新增 {summary["added_points"]} · '
                    f'修改 {summary["changed_points"]} · 移除 {summary["removed_points"]}</summary>')
        for row in changes[:12]:
            key, state = row["问题编号"], row["状态"]
            label = key if not row["现顺序"] else f'<a href="#q-{key}">{key}</a>'
            note = f'　{h(row["核对事项"])}' if row["核对事项"] else ''
            html.append(f'<p>{label} · {state}{note}</p>')
        html.append('<a href="changes.csv">查看全部变更与论点编号</a></details>')
    html.extend([_reading(leads, summary, catalog), '<section class="box"><h2>各节已配齐的问题</h2>'])
    groups = defaultdict(list)
    for block in blocks:
        groups[block.item.spec["section"]].append(block.item)
    for name, items in groups.items():
        count = sum(not item.gaps for item in items)
        html.append(f'<div class="row"><a href="#q-{items[0].uid}">{h(name)}</a><div class="bar">'
                    f'<span style="width:{100*count/len(items):.2f}%"></span></div><b>{count} / {len(items)}</b></div>')
    html.append('</section>')
    html.append(write_coverage(folder, outline["title"], [b.item for b in blocks]))
    html.extend(_point(b, i) for i, b in enumerate(blocks, 1))
    html.append('<section class="box" id="search"><h2>补检索计划</h2>')
    if summary["deferred_dois"]:
        html.append(f'<p class="wip">{summary["deferred_dois"]} 个指定 DOI 暂未列入计划，详见对应问题。</p>')
    if plans:
        html.append('<p>已合并相同检索词。当前只生成离线计划，尚未联网。新结果仍需单独筛选和人工审核。</p>')
        directory = _plan_directory(plans, blocks)
        if directory:
            html.append(directory)
        for i, plan in enumerate(plans, 1):
            warning = _budget_warning(plan, len(outline["sources"]))
            html.append(f'<a href="{plan["file"]}">第 {i} 批计划</a> · {h("、".join(outline["sources"]))}{warning}<ul>')
            for term, ids in plan["terms"].items():
                html.append(f'<li>{h(term)}　→　{_plan_owners(ids, links=not directory)}</li>')
            for doi, ids in plan["dois"].items():
                html.append(f'<li>指定 DOI　{h(doi)}　→　{_plan_owners(ids, links=not directory)}')
                review = plan["doi_review"].get(doi)
                if review and review["other_batch"]:
                    html.append(f'<small class="wip">{h("、".join(review["other_batch"]))} 的检索词在其他批次。'
                                '请在筛选总表回查这篇文献与相应问题的关系。</small>')
                if review and review["no_terms"]:
                    html.append(f'<small class="wip">{h("、".join(review["no_terms"]))} 未填写检索词。'
                                '本次共用 DOI 查找，请另行核对问题范围。</small>')
                html.append('</li>')
            html.append('</ul>')
        html.append('<p class="hint">指定 DOI 会用到 Europe PMC 和 Crossref。执行前请核对计划和预算。</p>')
    else:
        html.append('<p>本次没有可生成的补查任务。请检查待补问题是否已填写检索词。</p>')
    html.append('</section><details class="box"><summary>版本与数据来源</summary>')
    for i, run in enumerate(catalog.runs, 1):
        anchor = f' id="source-{i}"' if i in notes else ""
        reminder = f' · {notes[i]}' if i in notes else ""
        html.append(f'<p{anchor}>来源 {i} · {h(run["topic"])} · 通过 {run["approved"]} 篇 · '
                    f'{h(run["status"])}{reminder}<br>'
                    f'筛选总表 <code>{run["screened_sha256"]}</code><br>'
                    f'审核清单 <code>{run["review_sha256"]}</code></p>')
    html.append('<p>仅核对当前提供的本地快照。更新通知、原文语境和跨研究可比性仍需人工核实。'
                '请保留本目录，在副本上编辑工作稿。下一轮选中本版文件夹即可保留修改。</p></details>')
    html.extend([editor(outline, catalog, blocks), '</body></html>'])
    (folder / "index.html").write_text("\n".join(html), encoding="utf-8")
