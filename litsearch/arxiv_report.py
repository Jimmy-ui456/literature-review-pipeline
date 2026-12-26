"""Offline arXiv reading lists. All external links are fixed official version pages."""
from __future__ import annotations

from html import escape
from pathlib import Path

from .arxiv_files import ARTICLE_LICENSES
from .arxiv_search import _BY_ID, _ISSUES, Catalog, IdQuery, Selection
from .outputs import _atomic_write_text, _write_csv

_STATUS = {**_ISSUES, "page_only": "已核对版本页", "license_unconfirmed": "版本页已核对，未确认 CC BY 4.0 或 CC0 1.0",
           "notice": "可能有撤回或出版通知", "version_conflict": "版本、日期或 DOI 不符",
           "title_conflict": "题名不符", "author_conflict": "署名或次序不符",
           "placeholder_doi": "首页含模板占位 DOI，未向 Crossref 查询该编号，也未保存 PDF。请在版本页核对。",
           "registry_required": "首页有额外 DOI，请选“向 Crossref 核对首页 DOI”后复查",
           "identifier_conflict": "出版登记的 DOI 不符", "invalid_response": "出版登记未确认",
           "pdf_identity": "文件身份待核对", "body_missing": "正文不足", "invalid_pdf": "PDF 不完整",
           "invalid_metadata": "网页信息不完整", "manuscript_pending_review": "作者稿 PDF 待复核"}
_STYLE = """
*{box-sizing:border-box}body{background:#f5f7f6;color:#132e35;font:16px/1.65 system-ui,sans-serif;
max-width:960px;margin:auto;padding:3rem 5%}a{color:#076567;text-underline-offset:.2em}
a:focus-visible{outline:3px solid #b26a10}h1,h2,p{margin:0 0 .5rem}h1{font-size:clamp(1.6rem,5vw,2.3rem)}
article{margin:.9rem 0;padding:1.2rem 1.4rem;background:white;border:1px solid #d7e0df;
border-radius:.8rem;overflow-wrap:anywhere}h2{font-size:1.12rem;line-height:1.4}
header,footer{margin:1.6rem 0}small,footer{color:#426067;font-size:.9rem}
strong{color:#065758}summary{cursor:pointer}details{margin:.7rem 0}li{overflow-wrap:anywhere}
@media print{body{padding:0;background:white}article{break-inside:avoid}}
"""


def _report(target: Path, title: str, summary: str, content: str) -> Path:
    doc = f"""<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="referrer" content="no-referrer"><meta http-equiv="Content-Security-Policy"
content="default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'">
<title>{title}</title><style>{_STYLE}</style></head>
<body><small>arXiv　/　作者版本</small><header><h1>{title}</h1>{summary}</header>
<main>{content or '<p>本次没有可列出的条目。请先核对上方状态。</p>'}</main>
<footer>来源为 <a href="https://arxiv.org/">arXiv</a>。作者稿可能与期刊或会议版本不同。
DOI 仅为作者稿中的关联线索。正式发表、同行评审和撤稿状态均需另行核实。
请保留作者署名、版本与原许可，未确认授权请勿再分发。</footer></body></html>"""
    path = target / "index.html"
    _atomic_write_text(path, doc)
    return path


def _card(n, paper, info: str, *, link: bool = True) -> str:
    source = f"arXiv:{paper.identifier}"
    if link:
        source = f'<a href="{paper.version.page}">{source} ↗</a>'
    byline = escape(" · ".join(paper.authors))
    if len(paper.authors) > 8:
        byline = f'<details><summary>展开 {len(paper.authors)} 位作者</summary>{byline}</details>'
    doi = "　关联 DOI " + escape(paper.doi) if paper.doi else ""
    return (f'<article><small>#{n}　{source}　版本日期 {paper.updated[:10]}{doi}</small>'
            f'<h2>{escape(paper.title)}</h2><div>{byline}</div>{info}</article>')


def write_search(target: Path, catalog: Catalog) -> Path:
    by_id = isinstance(catalog.query, IdQuery)
    column = "查询编号" if by_id else "命中词"

    def rows():
        for n, (p, terms) in enumerate(catalog.rows, 1):
            yield {"序号": n, "题名": p.title, "作者": " | ".join(p.authors), "版本号": p.identifier,
                   "首发": p.submitted[:10], "版本日期": p.updated[:10], "关联 DOI（待核对）": p.doi,
                   column: " | ".join(terms), "作者稿入口": p.version.page}

    _write_csv(target / "authors.csv", rows(), ["序号", "题名", "作者", "版本号", "首发", "版本日期",
                                               "关联 DOI（待核对）", column, "作者稿入口"])
    lines = []
    for term in ((_BY_ID,) if by_id else catalog.query.terms):
        page = catalog.pages.get(term)
        label = f"已查 {len(page.entries)} / 平台报告 {page.total} 条" if page else catalog.failures[term]
        if by_id and page:
            label = f"收到 {page.total} 条，保留 {len(catalog.rows)} 条。未核对与期刊出版版的关系。"
        lines.append(f"<li>{escape(term)}　{escape(label)}</li>")
    summary = (f'<p><strong>{len(catalog.rows)} 篇作者稿</strong>　暂缓 {len(catalog.held)} 篇　'
               f'<a href="authors.csv">导出题录表</a></p><ul>{"".join(lines)}</ul>'
               '<p>点击版本号去 arXiv 查看原稿。要核对网页或保存有授权的文件，回到检索窗口点“核对作者稿”。'
               '这里只列检索入口，尚未核对页面或下载 PDF。</p>')
    if by_id and catalog.query.titles and catalog.pages:
        summary += "<p>已在本机对照所附题名。请检查暂缓原因中的两种写法，尤其是符号与上下标。</p>"
    if catalog.held:
        details = "".join(f"<li>{escape(key)}　{escape(reason)}</li>" for key, reason in catalog.held.items())
        summary += f"<details><summary>查看暂缓原因</summary><ul>{details}</ul></details>"
    cards = "".join(_card(n, p, f'<small>{column}　{escape("、".join(terms))}</small>')
                    for n, (p, terms) in enumerate(catalog.rows, 1))
    return _report(target, "作者稿检索结果", summary, cards)


def write_checks(target: Path, selection: Selection, details: list[dict]) -> Path:
    pages = sum(e["page_verified"] for e in details)
    files = sum("file" in e for e in details)
    summary = (f'<p>已选 {len(details)} 篇　核对通过 {pages} 个版本页　<strong>已存 {files} 份作者稿 PDF</strong></p>'
               '<p>序号来自原检索。文件仅供个人复核，未计入正式版全文。</p>')
    cards = []
    for (number, paper), check in zip(selection.selected, details, strict=True):
        info = "<p>" + _STATUS.get(check["status"], "请核查来源") + "</p>"
        if "file" in check:
            name = check["license"]
            info += (f'<a href="{check["file"]}">打开本地 PDF · {check["pages"]} 页</a>　'
                     f'<a href="{ARTICLE_LICENSES[name]}">{name}</a>')
            for note in check.get("identity_notes", ()):
                info += f"<p>{escape(note)}</p>"
            if "printed_doi" in check:
                info += f'<p>首页 DOI 已比对 Crossref 题名与署名　{escape(check["printed_doi"])}。未查全更新通知。</p>'
        cards.append(_card(number, paper, info, link=check["page_verified"]))
    return _report(target, "作者稿核对结果", summary, "".join(cards))
