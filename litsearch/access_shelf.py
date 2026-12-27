"""An offline index of local papers. Do not copy documents or trust paths from older reports."""
from __future__ import annotations

import json
from dataclasses import dataclass
from html import escape
from pathlib import Path
from urllib.parse import quote

from . import access_batch, access_history
from .access_report import _BASE_STYLE, _OVERRIDES, reason
from .discovery_bridge import _redirected
from .library_actions import _destination
from .outputs import _atomic_write_text, _write_csv
from .public_search import Result

_LABELS = {
    "article.pdf": "出版版 PDF", "reading.txt": "阅读正文", "article.xml": "原文 XML",
    "author-manuscript.pdf": "作者稿 PDF", "archive.pdf": "存档 PDF",
    "archive-reading.txt": "存档正文", "archive.xml": "存档 XML",
}
_GROUPS = {
    "pdf": "出版版含 PDF", "body": "出版版正文", "alternate": "仅有作者稿或存档",
    "hold": "需先核对", "empty": "未取得文件",
}
_FLAGS = (*access_history.PUBLICATION_ALERTS, "license_conflict")
_PARENT = "请把阅读清单和新的总清单放在同一个本地文件夹下，各用独立子目录。"
_COLUMNS = ["原序号", "题名", "年份", "DOI", "阅读状态", "文件类型", "说明"]


@dataclass(frozen=True)
class Request:
    catalog: access_batch.Catalog
    folders: tuple[Path, ...]


def _location(folder: Path) -> Path:
    """Check lexical components before resolving anything or testing a network path."""
    path = Path(folder).absolute()
    if (path.drive.startswith("\\\\") or str(path).startswith("//") or not path.name
            or ".." in path.parts or any(ch in path.name for ch in "\\/:")
            or path.name.endswith((" ", ".")) or any(ord(ch) < 32 for ch in path.name)
            or any(_redirected(p) for p in (*reversed(path.parents), path))):
        raise ValueError(_PARENT)
    return path


def _item(choice: access_batch.Choice, results: list[tuple[int, access_history.Checked]]) -> dict:
    """One original number per unique DOI. Identify each file by its role and its digest."""
    links = []
    seen = set()
    notes = []
    reasons = set()
    unchecked = attention = False
    caveats = {}
    for index, check in results:
        reasons.add(check.reason)
        reasons.add(check.pdf_reason)
        unchecked |= check.state == "unchecked"
        attention |= check.state == "attention"
        if check.caveat:
            caveats.setdefault(check.caveat, []).append(str(index))
    blocked = next((flag for flag in _FLAGS if flag in reasons), "")
    if blocked:
        # A successful earlier download does not override a later warning, in either import order.
        notes.append(reason(blocked) + " 本页暂不列出该文的文件。")
    else:
        for index, check in results:
            for name, digest in zip(check.files, check.digests, strict=True):
                if name in _LABELS and (name, digest) not in seen:
                    seen.add((name, digest))
                    links.append({"list": index, "name": name, "sha256": digest})
    if links and reasons.intersection({"identifier_conflict", "title_conflict", "author_conflict",
                                      "version_conflict", "pdf_identity", "checksum_mismatch"}):
        notes.append("另有记录未通过论文身份、版本或文件校验。请在使用现有文件前核对原清单。")
    names = {part["name"] for part in links}
    if len(names) != len(links):
        notes.append("同类文件的内容不同，已分开列出，请核对版本。")
    if unchecked:
        notes.append("有旧文件或核对记录未通过校验，已略过。")
    # A separate file cannot resolve a license question from another list.
    # This is a reminder, not a license conflict that withholds all links.
    if links and "license_unconfirmed" in reasons:
        caveats[reason("license_unconfirmed")] = [
            str(i) for i, x in results if "license_unconfirmed" in (x.reason, x.pdf_reason)]
    if "article.pdf" in names:
        group = "pdf"
    elif "article.xml" in names:
        group = "body"
        if attention:
            notes.append("配套 PDF 需手动核对。")
        elif not caveats:
            notes.append("可在原清单中补选 PDF。")
    elif names:
        group = "alternate"
        notes.append("未取得出版版，引用前请比对正式版本。")
    elif notes:
        group = "hold"
    else:
        group = "empty"
    for text, sources in caveats.items():
        notes.append(f"（清单 {'、'.join(sources)}）{text}" if len(results) > 1 else text)
    if group == "empty":
        notes.extend(dict.fromkeys(reason(x.reason) for _, x in results if x.reason))
        if not notes:
            notes.append("尚未开始，可在原清单中选取。")
    links.sort(key=lambda part: (part["list"], tuple(_LABELS).index(part["name"])))
    return dict(number=choice.number, title=choice.title, doi=choice.doi, year=choice.year,
                group=group, files=links, note=" ".join(notes))


def _card(item: dict, folders: tuple[Path, ...]) -> str:
    number = item["number"]
    lines = []
    for i in dict.fromkeys(f["list"] for f in item["files"]):
        prefix = f"../{quote(folders[i - 1].name, safe='')}/paper-{number:04d}/"
        links = []
        for part in item["files"]:
            if part["list"] != i:
                continue
            name = part["name"]
            attr = ' class="primary"' if name == "article.pdf" else " download" if name.endswith(".xml") else ""
            links.append(f'<a{attr} href="{prefix}{name}">{_LABELS[name]}</a>')
        lines.append(f'<div class="tools"><small>清单 {i}</small>{"".join(links)}'
                     f'<a href="{prefix}access.json">核对记录</a></div>')
    note = f'<p class="note">{escape(item["note"])}</p>' if item["note"] else ""
    return (f'<article id="paper-{number}"><div class="meta"><strong>原序号 {number}</strong>'
            f'<span>{escape(str(item["year"]))}</span><bdi>{escape(item["doi"])}</bdi></div>'
            f'<h3><bdi>{escape(item["title"])}</bdi></h3>{"".join(lines)}{note}</article>')


def _page(rows: list[dict], folders: tuple[Path, ...], message: str) -> str:
    nav, sections = [], []
    for key, label in _GROUPS.items():
        group = [item for item in rows if item["group"] == key]
        if group:
            nav.append(f'<a href="#{key}">{label} {len(group)}</a>')
            cards = "".join(_card(item, folders) for item in group)
            sections.append(f'<section id="{key}"><h2>{label} · {len(group)}</h2>{cards}</section>')
    places = "".join(f"<li><bdi>{escape(p.name)}</bdi></li>" for p in folders)
    return f"""<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="referrer" content="no-referrer"><meta http-equiv="Content-Security-Policy"
content="default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'">
<title>本地阅读总清单</title><style>{_BASE_STYLE}{_OVERRIDES}</style></head>
<body><main><header><strong>公开文献检索　/　本地阅读</strong><a href="shelf.csv">表格清单 CSV</a></header>
<h1>阅读总清单</h1><p>{escape(message)}</p>
<p><small>按原序号去重。只核对生成时的本地文件，未联网更新撤稿、更正或许可。引用前仍需人工复核。</small></p>
<details class="sources"><summary>查看 {len(folders)} 份清单的位置</summary>
<p>文件仍在原处。移动时请保持相对位置，文件改动后请重新生成。</p><ol>{places}</ol></details>
<nav>{"".join(nav)}</nav>{"".join(sections)}
<footer><a href="shelf.json">查看本地核对汇总</a></footer></main></body></html>"""


def _csv_row(row: dict) -> dict:
    labels = dict.fromkeys(_LABELS[f["name"]] for f in row["files"])
    values = [row["number"], row["title"], row["year"], row["doi"], _GROUPS[row["group"]],
              "、".join(labels), row["note"]]
    return dict(zip(_COLUMNS, values, strict=True))


def build(request: Request, out_dir: Path | None = None) -> Result:
    """Only link to rechecked siblings. Re-read all the inputs before making any output."""
    folders = tuple(dict.fromkeys(_location(p) for p in request.folders))
    if not folders or len({p.parent for p in folders}) != 1:
        raise ValueError(_PARENT)
    parent = folders[0].parent
    target = _location(out_dir) if out_dir is not None else None
    if target is not None and (target.parent != parent or target.exists()):
        raise ValueError(_PARENT + "请指定尚不存在的新目录。")
    catalog = access_batch.catalog(request.catalog.screen)
    if catalog != request.catalog:
        raise ValueError("原初筛已更改，请重新选择。")
    access_batch._outside_search(parent, catalog.screen)
    by_number = {}
    for index, folder in enumerate(folders, 1):
        for entry in access_history.checked_items(catalog, folder):
            by_number.setdefault(entry.number, []).append((index, entry))
    rows = [_item(c, by_number[c.number]) for c in catalog.choices if c.number in by_number]
    counts = {key: sum(r["group"] == key for r in rows) for key in _GROUPS}
    published = counts["pdf"] + counts["body"]
    readable = published + counts["alternate"]
    counts.update(selected=len(rows), published=published, readable=readable, lists=len(folders))
    message = (f"共 {len(rows)} 篇，{readable} 篇有本地全文。出版版 {published} 篇，"
               f"其中 {counts['pdf']} 篇有 PDF。另有 {counts['alternate']} 篇仅有作者稿或存档。")
    summary = dict(schema_version=1, source_sha256=catalog.source_sha256, lists=[f.name for f in folders],
                   counts=counts, items=rows, ai_status="pending", science_approval="none", human_review=None)
    page = _page(rows, folders, message)
    if target is None:
        target = _destination(str(parent), "shelf")
    else:
        target.mkdir(exist_ok=False)
    _atomic_write_text(target / "shelf.json", json.dumps(summary, ensure_ascii=False, indent=2) + "\n")
    _write_csv(target / "shelf.csv", (_csv_row(r) for r in rows), _COLUMNS)
    _atomic_write_text(target / "index.html", page)
    return Result(target, target / "index.html", message, readable, len(rows), 0, 0, published)
