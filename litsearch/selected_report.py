"""Offline bibliographic comparison for the small, explicitly selected set."""
from __future__ import annotations

from html import escape
from pathlib import Path

from .models import Record
from .outputs import _atomic_write_text
from .review_queue import CONFLICT_FIELDS

_LABELS = {"crossref": "Crossref", "europepmc": "Europe PMC"}
_STATUS = {"matched": "书目匹配", "conflict": "需核对", "unavailable": "未完成", "not_indexed": "未找到"}
_STYLES = """
*{box-sizing:border-box}
body{margin:0;background:#f2f6f5;color:#18302f;font:16px/1.55 system-ui,"Microsoft YaHei",sans-serif}
main{max-width:1120px;margin:auto;padding:26px 4% 52px}
a{color:#00675e;text-underline-offset:4px}
a:focus-visible{outline:3px solid #178077}bdi,article{overflow-wrap:anywhere}
nav,article header,.links{display:flex;align-items:baseline;gap:8px 18px;flex-wrap:wrap}
nav{justify-content:space-between}nav,.eyebrow,small{font-size:14px;color:#42645f}
h1{font-size:clamp(24px,4vw,32px);margin:18px 0 4px;letter-spacing:.02em}
h2{font-size:clamp(17px,2.2vw,21px);margin:10px 0 6px;line-height:1.45}
p{margin:5px 0}.links{margin:14px 0;font-size:14px}
article{background:#fff;border-radius:14px;border:1px solid #d5e1df;padding:22px 24px;margin:20px 0}
article header{gap:6px 14px}article header a{font-size:14px;margin-left:auto}
.status{font-size:14px;font-weight:700;padding:3px 10px;border-radius:6px;color:#005a4e;background:#dcf1e9}
.hold .status{color:#844009;background:#fff1d8}
.action{padding:12px 16px;border-left:4px solid #308677;background:#eff9f6;margin:16px 0}
.hold .action{border-color:#bc6d1d;background:#fff9ed;color:#653400}
.action p{font-size:15px}.action p:last-child{margin-bottom:0}
.lookup{display:flex;gap:7px 18px;flex-wrap:wrap;margin:12px 0;font-size:14px;color:#3e5b58}
table{width:100%;border-collapse:collapse;table-layout:fixed;font-size:15px;font-variant-numeric:tabular-nums}
th,td{padding:10px 12px;text-align:left;border-top:1px solid #dce6e3;vertical-align:top}
th:first-child{width:17%}thead{background:#eaf1ee;color:#254944}
td small{display:none}.check{background:#fffaef}.check th{color:#844009}
.check th span{display:block;font-weight:400;font-size:13px}
.missing{font-size:14px;color:#61736f}
footer{font-size:14px;color:#42645f}
@media screen and (max-width:760px){
main{padding:16px 3%}article{padding:15px}article header a{display:none}
table,tbody,tr,th,td{display:block}thead{position:absolute;clip-path:inset(100%);width:1px;overflow:hidden}
tr{padding:8px;border-top:1px solid #dce6e3}th,td{border:0;padding:3px}
th:first-child{width:100%}.check th span{display:inline;margin-left:8px}
td{display:grid;grid-template-columns:min(7.5em,39%) minmax(0,1fr);gap:4px}
td small{display:block;padding-top:2px;font-size:13px}body{font-size:15px}.action{padding:10px 12px}}
@media print{body{background:white;font-size:11pt}nav,.links,article a{display:none}
main{padding:0}article{padding:14px;margin:12px 0}header,h2,.action{break-after:avoid}
tr{break-inside:avoid}th,td{padding:6px;font-size:10pt}}
"""


def _value(text: str, limit: int = 500) -> str:
    if not text:
        return '<span class="missing">未提供</span>'
    text = text if len(text) <= limit else text[:limit] + "…（见明细）"
    return f"<bdi>{escape(text)}</bdi>"


def _lookup(record: Record) -> str:
    """A successful reverse lookup says nothing about missing direct or index data."""
    states = []
    for source, label in _LABELS.items():
        values = [_STATUS.get(c["status"], "待查") for c in record.identity_checks if c["source"] == source]
        states.append(label + " " + ("、".join(dict.fromkeys(values)) or "未查询"))
    update = next((c for c in record.identity_checks if c["source"] == "crossref_updates"), {})
    count = update.get("notice_count")
    if update.get("status") == "checked" and type(count) is int and count >= 0:
        states.append(f"Crossref 反向查询返回 {count} 条")
    elif not update or update.get("status") == "not_requested":
        states.append("Crossref 反向查询未发起")
    else:
        states.append("Crossref 反向查询未完成")
    return '<div class="lookup">' + "".join(f"<span>{s}</span>" for s in states) + "</div>"


def _byline(names: list[str], position: int) -> str:
    if not names:
        return ""
    if position > len(names):
        return f"共 {len(names)} 位，未列出这一位"
    return f"{names[position - 1]}（共 {len(names)} 位）"


def _differences(record: Record) -> tuple[set[str], int]:
    fields = {k for c in record.identity_checks for k in (*c.get("conflict_fields", []), *c.get("citation_conflicts", {}))}
    position = next((c["author_position"] for c in record.identity_checks if c.get("author_position")), 1)
    return fields, position


def conflict_advice(record: Record, fallback: str) -> str:
    """Name the fields the reader can check, without resolving or changing a conflict."""
    fields, position = _differences(record)
    focus = [label for key, label in CONFLICT_FIELDS.items() if key in fields]
    if not focus:
        return fallback
    steps = ["对照论文首页，核对" + "、".join(focus) + "。"]
    if "year" in fields:
        steps.append("分别查在线发表和纸刊出版日期，确认引用版本。")
    if "authors" in fields:
        steps.append(f"从第 {position} 位开始对照姓名和署名顺序。")
    if "journal" in fields:
        steps.append("用 ISSN、卷期及页码或文章编号核实期刊。")
    return "".join(steps)


def _fields(record: Record) -> str:
    checks = record.identity_checks
    conflicts, position = _differences(record)
    providers = [c for c in checks if c["source"] in _LABELS and "remote_title" in c]
    if not providers:
        return '<p>没有可逐项对照的来源题录。请先查核验明细。</p>'
    # Preserve duplicate registry hits separately. Never substitute a
    # different version for the first one or combine missing fields.
    more = len(providers) > 3
    providers = providers[:3]
    labels = ["初筛"]
    for c in providers:
        label = _LABELS[c["source"]]
        if sum(v["source"] == c["source"] for v in providers) > 1:
            label += " · " + str(1 + sum(v.startswith(label) for v in labels))
        labels.append(label)

    def values(field):
        if field in ("online", "print"):
            return [""] + [c.get("publication_dates", {}).get(field, "") for c in providers]
        name = "standard_numbers" if field == "ISSN" else field
        default = [] if field in ("ISSN", "authors") else ""
        entries = [getattr(record, name)] + [c.get("remote_" + name, default) for c in providers]
        if field == "authors":
            return [_byline(entry, position) for entry in entries]
        return [" · ".join(v) if isinstance(v, list) else v for v in entries]

    blocks = []
    fields = {**CONFLICT_FIELDS, "authors": f"第 {position} 位署名", "online": "在线发表", "print": "纸刊出版"}
    for field in sorted(fields, key=lambda k: k not in conflicts):
        if field in ("title", "doi", "pmid", "pmcid") and field not in conflicts:
            continue
        entries = values(field)
        if not any(entries):
            continue
        changed = field in conflicts
        attrs = ' class="check"' if changed else ''
        heading = fields[field] + ("<span>待核对</span>" if changed else "")
        cells = "".join(f'<td><small aria-hidden="true">{label}</small>{_value(text)}</td>'
                        for label, text in zip(labels, entries, strict=True))
        blocks.append(f'<tr{attrs}><th scope="row">{heading}</th>{cells}</tr>')
    if not blocks:
        return '<p>没有可对照的补充字段。请回查来源题录。</p>'
    headings = "".join(f'<th scope="col">{label}</th>' for label in ["字段", *labels])
    table = (f'<table aria-label="书目字段对照"><thead><tr>{headings}</tr></thead>'
             f'<tbody>{"".join(blocks)}</tbody></table>')
    if more:
        return "<p>来源返回多份题录。这里只列前 3 份，请在核验明细中确认所有版本。</p>" + table
    return table


def _article(record: Record, row: dict, index: int, pdf_count: int | None = None) -> str:
    hold = row["身份核验"] != "verified" or bool(row["版本提示"]) or row["保留为候选"] != "是"
    ids = " · ".join(f"{key} {row[key]}" for key in ("DOI", "PMID") if row[key])
    notes = []
    for field in ("摘要补查", "核验待查项", "版本提示", "更新通知DOI", "新发现未转发的DOI"):
        if row.get(field):
            notes.append(f'<p>{field}　{_value(row[field], 1000)}</p>')
    if pdf_count is not None:
        status = (f"可送审的正文卡 {pdf_count} 张，仍需逐项复核。" if pdf_count
                  else "未生成可送审的正文卡，请查看原件和提取提示。")
        notes.append(f'<p>本次指定的 PDF 已通过身份和文件校验。{status}</p>'
                     f'<p>文件 SHA-256　<code>{escape(record.pdf_sha256)}</code></p>'
                     f'<p>在<a href="evidence_cards.json">证据卡</a>中查找本篇的 record_hash　'
                     f'<code>{escape(row["record_hash"])}</code></p>')
    return f"""<article id="item-{index}" class="{'hold' if hold else 'matched'}">
<header><span class="eyebrow">本次初筛编号 {row['编号']}</span>
<span class="status">{escape(row['核验结果'])}</span><a href="#top">回到顶部</a></header>
<h2>{_value(record.title, 800)}</h2><small>{_value(ids)}</small>
<div class="action"><strong>{escape(row['建议操作'])}</strong><p>{escape(row['下一步'])}</p>{"".join(notes)}</div>
{_lookup(record)}{_fields(record)}</article>"""


def write_detail(out: Path, records: list[Record], rows: list[dict], compare: bool, *, offline: bool = False,
                 pdf_cards: dict[int, int] | None = None) -> str:
    """The overview stays free of paper text. No abstracts, local paths or raw diagnostics here."""
    links = "".join(f'<a href="#item-{i}">编号 {r["编号"]}</a>' for i, r in enumerate(rows, 1)) if len(rows) > 1 else ""
    articles = "".join(_article(r, row, i, pdf_cards.get(row["编号"]) if pdf_cards else None)
                       for i, (r, row) in enumerate(zip(records, rows, strict=True), 1))
    extra = '<a href="selected_comparison.csv">差异明细</a>' if compare else ""
    reminder = ("<p>本次只用原选篇的本地快照复核，没有联网。引用前请联网复查撤稿和更正。</p>"
                if offline else "")
    page = f"""<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'">
<title>选篇核验对照单</title><style>{_STYLES}</style></head>
<body><main id="top"><nav><a href="review_overview.html">← 返回复核首页</a><span>本次选了 {len(rows)} 条</span></nav>
<h1>选篇核验对照单</h1>{reminder}
<p>先看“待核对”字段，再查原文和通知。书目匹配后仍需人工复核。</p>
<p><small>“未提供”表示本栏没有可展示的值。反向查询只查指向原文的更新通知，即使返回零条也要检查其他来源。</small></p>
<div class="links">{links}</div>{articles}
<footer>完整信息可在本次记录中查看。<div class="links"><a href="selected_checks.csv">选篇清单</a>{extra}
<a href="identity_audit.csv">核验明细</a><a href="review_overview.html">返回复核首页</a></div></footer>
</main></body></html>"""
    path = out / "selected_review.html"
    _atomic_write_text(path, page)
    return path.name
