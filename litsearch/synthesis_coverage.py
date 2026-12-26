"""Count explicitly linked publications by question and display cross-question use."""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from html import escape
from math import ceil
from pathlib import Path

from .outputs import _write_csv
from .synthesis_plan import Assignment

_PAGE_SIZE = 12
_COLUMNS = ["文献编号", "题名", "涉及问题", "问题数", "不同论点数", "来源组"]
_INVALID_XML = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff\ufffe\uffff]")


@dataclass
class _Use:
    title: str
    questions: list[str] = field(default_factory=list)
    claims: set[str] = field(default_factory=set)
    sources: set[int] = field(default_factory=set)


def _index(items: list[Assignment]) -> dict[str, _Use]:
    # Reading leads, unassigned suggestions and rejected links never enter this index.
    papers: dict[str, _Use] = {}
    for item in items:
        for claim in item.linked:
            key = claim.key
            if key not in papers:
                papers[key] = _Use(claim.paper["title"])
            use = papers[key]
            if not use.questions or use.questions[-1] != item.uid:
                use.questions.append(item.uid)
            use.claims.add(claim.uid)
            use.sources.update(claim.runs)
    return papers


def _label(value: str, width: int) -> str:
    """Conservative half-em budget, including wide Latin glyphs and emoji fallback fonts."""
    used = 0
    for i, ch in enumerate(value):
        if ch in " ijltfr.,:;|!-/()[]":
            used += 1
        elif ch.isascii() and (ch.isdigit() or ch.islower()) and ch not in "mw":
            used += 1.35
        elif ord(ch) > 0xFFFF or ch in "@%":
            used += 3
        else:
            used += 2
        if used > width:
            return value[:i].rstrip() + "…"
    return value


def _xml(text: str) -> str:
    return escape(_INVALID_XML.sub(" ", text))


def _svg(title: str, items: list[Assignment], shared: set[str], total: int, page: int, scale: int) -> str:
    start = page * _PAGE_SIZE
    rows = items[start:start + _PAGE_SIZE]
    height = 244 + 64 * len(rows)
    left, step = 420, 232 / scale
    subtitle = f"{len(items)} 个问题　·　共 {total} 篇关联文献　·　其中 {len(shared)} 篇跨题共用"
    legend = "每题按文献编号去重。共用指同一篇文献也关联了其他问题。篇数不代表独立研究数或证据强度。"
    out = [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="1024" height="{height}" '
        f'viewBox="0 0 1024 {height}" role="img" aria-labelledby="cov-title cov-desc" '
        'font-family="Microsoft YaHei, Noto Sans CJK SC, sans-serif" fill="#143e37">',
        f'<title id="cov-title">文献覆盖与共用 · {_xml(title)}</title>',
        f'<desc id="cov-desc">{subtitle}。{legend}</desc>',
        '<rect width="100%" height="100%" fill="#ffffff"/>',
        '<text x="32" y="43" font-size="25" font-weight="700">文献覆盖与共用</text>',
        f'<text x="992" y="40" font-size="14" text-anchor="end">第 {page+1} / {ceil(len(items)/_PAGE_SIZE)} 页</text>',
        f'<text x="32" y="74" font-size="17">{_xml(_label(title, 87))}</text>',
        f'<text x="32" y="106" font-size="15" fill="#49675f">{subtitle}</text>',
        '<g font-size="14"><rect x="32" y="128" width="15" height="12" rx="2" fill="#117362"/>'
        '<text x="55" y="139">仅本题使用</text>'
        '<rect x="169" y="128" width="15" height="12" rx="2" fill="#5360ac"/>'
        '<text x="192" y="139">与其他问题共用</text>'
        '<path d="M350 125v18" stroke="#243d36" stroke-width="2"/><text x="362" y="139">最低篇数</text></g>',
        '<rect y="157" width="1024" height="36" fill="#edf3ef"/>',
        '<g font-size="14" font-weight="600"><text x="32" y="180">章节与问题</text>'
        f'<text x="{left}" y="180">关联文献  0 – {scale} 篇</text>'
        '<g text-anchor="middle"><text x="729" y="180">已有 / 最少</text>'
        '<text x="837" y="180">其中共用</text><text x="944" y="180">选文条件</text></g></g>',
    ]
    for n, item in enumerate(rows, start + 1):
        keys = {claim.key for claim in item.linked}
        count, reuse, minimum = len(keys), len(keys & shared), item.spec["min_papers"]
        section, question = item.spec["section"], item.spec["question"]
        status, color = ("待补或修正", "#92450d") if item.gaps else ("已配齐", "#09604e")
        detail = f'{n:02} · {item.uid} · {section} · {question}　已有 {count} 篇，最少 {minimum} 篇，其中共用 {reuse} 篇'
        if item.gaps:
            detail += "。" + "、".join(item.gaps)
        y = 193 + (n - start - 1) * 64
        out.append(f'<g transform="translate(0 {y})"><title>{_xml(detail)}</title>'
                   f'<text x="32" y="23" fill="#506760" font-size="13">{n:02}　{_xml(_label(section, 41))}</text>'
                   f'<text x="32" y="47" font-size="16">{_xml(_label(question, 37))}</text>'
                   '<rect x="420" y="25" width="232" height="14" rx="2" fill="#edf1f0"/>')
        solo = (count - reuse) * step
        if solo:
            out.append(f'<rect x="{left}" y="25" width="{solo:.2f}" height="14" fill="#117362"/>')
        if reuse:
            out.append(f'<rect x="{left+solo:.2f}" y="25" width="{step*reuse:.2f}" height="14" fill="#5360ac"/>')
        out.append(f'<path d="M{left+step*minimum:.2f} 20v24" stroke="#243d36" stroke-width="2"/>'
                   f'<g text-anchor="middle" font-size="16"><text x="729" y="38">{count} / {minimum}</text>'
                   f'<text x="837" y="38">{reuse}</text>'
                   f'<text x="944" y="38" font-size="15" fill="{color}">{status}</text></g>'
                   '<path d="M32 64H992" stroke="#d8e4df"/></g>')
    out.append(f'<text x="32" y="{height-21}" fill="#48645c" font-size="14">{legend}</text></svg>')
    return "".join(out)


def write_coverage(folder: Path, title: str, items: list[Assignment]) -> str:
    """Return a local report section. The standalone files contain no scripts or external resources."""
    papers = _index(items)
    shared = {key for key, use in papers.items() if len(use.questions) > 1}
    records = (dict(zip(_COLUMNS, (key, use.title, " ".join(use.questions), len(use.questions),
                                  len(use.claims), " ".join(map(str, sorted(use.sources)))), strict=True))
               for key, use in papers.items())
    _write_csv(folder / "paper_usage.csv", records, _COLUMNS)
    scale = max(max(item.papers, item.spec["min_papers"]) for item in items)
    links, preview = [], ""
    for page in range(ceil(len(items) / _PAGE_SIZE)):
        svg = _svg(title, items, shared, len(papers), page, scale)
        name = "coverage.svg" if not page else f"coverage-{page+1:02}.svg"
        (folder / name).write_text(svg, encoding="utf-8")
        links.append(f'<a href="{name}">第 {page+1} 页</a>')
        if not page:
            preview = svg
    html = [
        '<details class="box" id="coverage"><summary>文献覆盖 · '
        f'关联 {len(papers)} 篇 · 跨题共用 {len(shared)} 篇</summary>',
        '<p class="hint" id="coverage-view">按文献编号计数。选文条件已配齐时，工作稿仍可能需要逐句核对。'
        '不同文章也可能报告同一项研究，请核对原始样本和数据来源。</p>',
        preview, '<ol class="coverage-rows">',
    ]
    for item in items[:_PAGE_SIZE]:
        keys = {claim.key for claim in item.linked}
        status = "待补或修正" if item.gaps else "已配齐"
        html.append(f'<li><a href="#q-{item.uid}">{escape(item.spec["question"])}</a>'
                    f'<small>已有 {len(keys)} 篇，最低 {item.spec["min_papers"]} 篇，'
                    f'其中共用 {len(keys & shared)} 篇　<span class="badge{"" if not item.gaps else " warn"}">'
                    f'{status}</span></small></li>')
    html.append('</ol>')
    if len(links) > 1:
        html.append('<small>预览前 12 个问题，后续问题见各页图。</small>')
    html.append('<div class="actions">查看 SVG 图　' + "　".join(links)
                + '<a href="paper_usage.csv">全部文献与问题对应表</a></div>')
    if shared:
        html.append('<h3 style="margin-top:16px">共用文献回查</h3><ul>')
        for key in sorted(shared, key=lambda k: (-len(papers[k].questions), k))[:12]:
            use = papers[key]
            refs = "　".join(f'<a href="#q-{uid}">{uid}</a>' for uid in use.questions[:8])
            html.append(f'<li>{escape(use.title)}<small>{escape(key)} · {len(use.questions)} 个问题　{refs}'
                        + (" …" if len(use.questions) > 8 else "") + "</small></li>")
        html.append('</ul><small>此处最多列 12 篇，每篇预览 8 个问题。全部对应关系见表格。</small>')
    return "".join(html) + "</details>"
