"""Standalone author-version searches. These results never enter publication screening."""
from __future__ import annotations

import hashlib
import json
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from threading import Event
from typing import Callable

from . import arxiv_feed as feed
from . import arxiv_files, public_search
from .access_checks import MAX_ARTICLE_BYTES, AccessIssue
from .access_transport import ReadingClient
from .discovery_bridge import _redirected
from .jsonio import loads, read_bounded
from .library_actions import _destination, _output_parent
from .net import NetworkError, Response
from .outputs import _atomic_write_text

MAX_CHECKS = 5
_CAPTURE = "arxiv-search.json"
_BY_ID = "按指定编号查当前版本"
_ISSUES = {"cancelled": "已停止", "paused": "已暂停后续请求", "response": "响应不完整或检索词不符",
           "network": "未取得响应", "access": "平台受限或要求稍后重试"}


@dataclass(frozen=True)
class Query:
    terms: tuple[str, ...]
    size: int

    def preview(self) -> str:
        return (f"仅向 arXiv 查询题名，每词前 {self.size} 条，最多 {len(self.terms)} 次请求。\n"
                "不会发送给其他来源。只查作者稿题录，不下载文件，也不计入正式论文初筛。\n\n"
                + "\n".join(self.terms))


def _reference_title(text: object) -> bool:
    return (isinstance(text, str) and 1 <= len(text) <= 2000 and text == text.strip()
            and any(c.isalnum() for c in text)
            and not any(unicodedata.category(c).startswith("C") or c in "\u2028\u2029" for c in text))


@dataclass(frozen=True)
class IdQuery:
    identifiers: tuple[str, ...]
    titles: tuple[str, ...] = ()

    def __post_init__(self):
        feed.ids_url(self.identifiers)
        if (not isinstance(self.titles, tuple) or self.titles and len(self.titles) != len(self.identifiers)
                or not all(_reference_title(t) for t in self.titles)):
            raise ValueError("请每行填写一个编号，或每行都带上对应题名。题名最多 2000 字，请去掉隐藏字符。")

    def preview(self) -> str:
        note = "所附题名仅在本机保存和比对，题名有差异的条目暂缓。\n" if self.titles else ""
        return (f"仅向 arXiv 发送 {len(self.identifiers)} 个公开编号，共 1 次请求，查询当前版本。\n"
                f"{note}不发送题名、检索词或期刊 DOI，不获取 PDF，也不确认与出版版的关系。\n\n"
                + "\n".join("arXiv:" + key for key in self.identifiers))


def _compare_title(text: str) -> str:
    # Keep signs, superscripts and formula markup distinct pending manual inspection.
    return " ".join(unicodedata.normalize("NFC", text).lower().split()).removesuffix(".")


def prepare(text: str, size: int = 20) -> Query | IdQuery:
    if not isinstance(text, str):
        raise ValueError("请填写公开的题名关键词或 arXiv 编号。")
    lines = [t.strip(" ") for t in text.replace("\r\n", "\n").split("\n") if t.strip()]
    if any(t.lower().startswith("arxiv:") for t in lines):
        ids, titles = [], []
        for line in lines:
            if not line.lower().startswith("arxiv:"):
                raise ValueError("题名和 arXiv 编号请分开查询。每行一个编号，如 arXiv:2305.12345。")
            number, sep, title = line[6:].partition("\t" if "\t" in line else " | ")
            ids.append(number)
            if sep:
                titles.append(title)
        return IdQuery(tuple(ids), tuple(titles))
    terms = public_search.prepare(text, page_size=size).terms
    for term in terms:
        feed.url(term, size)
    return Query(terms, size)


@dataclass(frozen=True)
class Selection:
    source: Path
    digest: str
    selected: tuple[tuple[int, feed.Paper], ...]
    pdf: bool
    check_doi: bool = False

    def preview(self) -> str:
        action = "仅当版本、署名一致，且原稿明确标注 CC BY 4.0 或 CC0 1.0，才取 PDF。" if self.pdf else "仅核对版本页，不取 PDF。"
        count = len(self.selected) * (2 if self.pdf else 1)
        if self.check_doi:
            action += (f"\n另允许最多 {len(self.selected)} 次 Crossref 查询。若官方题录未列 DOI，而 PDF 首页"
                       "重复印有唯一的出版 DOI，只向 Crossref 发送该 DOI，不发送文件或个人信息。")
        items = "\n".join(f"{n}. {p.identifier}  {p.title}" for n, p in self.selected)
        return (f"向 arXiv 发送以下版本号，最多 {count} 次请求，间隔至少 16 秒。\n{action}\n"
                "作者稿单独保存，不作为正式发表或核验通过的依据。\n\n" + items)


@dataclass(frozen=True)
class Catalog:
    source: Path
    digest: str
    query: Query | IdQuery
    pages: dict[str, feed.Page]
    failures: dict[str, str]
    rows: list[tuple[feed.Paper, tuple[str, ...]]]
    held: dict[str, str]

    def select(self, numbers, *, pdf: bool, check_doi: bool = False) -> Selection:
        if type(check_doi) is not bool or (check_doi and not pdf):
            raise ValueError("核对首页 DOI 需要同时选择获取作者稿 PDF。")
        chosen = tuple(numbers)
        if (type(pdf) is not bool or not 1 <= len(chosen) <= MAX_CHECKS
                or any(type(n) is not int or not 1 <= n <= len(self.rows) for n in chosen)
                or len(set(chosen)) != len(chosen)):
            raise ValueError(f"请选择 1 至 {MAX_CHECKS} 篇不同的作者稿。")
        return Selection(self.source, self.digest, tuple((n, self.rows[n - 1][0]) for n in chosen), pdf, check_doi)


@dataclass(frozen=True)
class Result:
    directory: Path
    report: Path
    message: str
    checked: int
    total: int
    network: int


def _sha(body: bytes) -> str:
    return hashlib.sha256(body).hexdigest()


def _get(path: Path, limit: int) -> bytes:
    if _redirected(path) or not path.is_file():
        raise ValueError("缺少 arXiv 原始检索，或文件已被替换。")
    return read_bounded(path, limit, "arXiv 响应过大。")


def catalog(folder: Path) -> Catalog:
    """Rebuild every selectable field from checked Atom bytes, ignoring CSV and prior approvals."""
    folder = Path(folder).absolute()
    if any(_redirected(p) for p in (folder, *folder.parents)):
        raise ValueError("请直接选择 arXiv 检索原目录。")
    capture = _get(folder / _CAPTURE, 64 * 1024)
    saved = loads(capture)
    error = "arXiv 检索记录不完整或已变化，请重新核对。"
    if not isinstance(saved, dict) or not isinstance(saved.get("responses"), list):
        raise ValueError(error)
    paired = saved.get("format") == "arxiv-compare-v1"
    by_id = paired or saved.get("format") == "arxiv-ids-v1"
    if by_id:
        expected = {"format", "identifiers", "responses"}
        if paired:
            expected.add("titles")
            if not isinstance(saved.get("titles"), list) or not saved["titles"]:
                raise ValueError(error)
        if saved.keys() != expected or not isinstance(saved["identifiers"], list):
            raise ValueError(error)
        query = IdQuery(tuple(saved["identifiers"]), tuple(saved.get("titles", ())))
    else:
        if (saved.keys() != {"format", "terms", "size", "responses"} or saved["format"] != "arxiv-titles-v1"
                or not isinstance(saved["terms"], list) or not all(isinstance(t, str) for t in saved["terms"])):
            raise ValueError(error)
        query = prepare("\n".join(saved["terms"]), saved["size"])
        if not isinstance(query, Query) or list(query.terms) != saved["terms"]:
            raise ValueError(error)
    keys = (_BY_ID,) if by_id else query.terms
    if len(saved["responses"]) != len(keys):
        raise ValueError(error)
    pages, failures, held = {}, {}, {}
    for n, (term, row) in enumerate(zip(keys, saved["responses"], strict=True), 1):
        if not isinstance(row, dict):
            raise ValueError(error)
        if row.keys() == {"error"} and isinstance(row["error"], str) and row["error"] in _ISSUES:
            failures[term] = _ISSUES[row["error"]]
            continue
        raw = _get(folder / f"response-{n}.xml", feed.LIMIT)
        url = feed.ids_url(query.identifiers) if by_id else feed.url(term, query.size)
        if row != {"url": url, "sha256": _sha(raw)}:
            raise ValueError(error)
        try:
            if by_id:
                pages[term], held = feed.parse_ids(raw, query.identifiers)
            else:
                pages[term] = feed.parse(raw, term, query.size)
        except ValueError as exc:
            raise ValueError(error) from exc
    if by_id:
        references = dict(zip(query.identifiers, query.titles, strict=True)) if paired else {}
        rows = []
        for page in pages.values():
            for paper in page.entries:
                key = paper.identifier.split("v")[0]
                if key in references and _compare_title(references[key]) != _compare_title(paper.title):
                    held[key] = (f"题名不一致，需人工核对。检索平台「{references[key]}」"
                                 f"　arXiv {paper.identifier}「{paper.title}」")
                    continue
                rows.append((paper, ("arXiv:" + key,)))
    else:
        rows, held = feed.combine(pages)
    return Catalog(folder, _sha(capture), query, pages, failures, rows, held)


def _response(r: Response, url: str) -> bytes:
    if r.status != 200 or r.final_url != url:
        raise ValueError("arXiv 返回了非预期页面。")
    return r.body


def _write(path: Path, data: dict) -> None:
    _atomic_write_text(path, json.dumps(data, ensure_ascii=False, indent=2, allow_nan=False) + "\n")


def _save(path: Path, raw: bytes) -> None:
    with path.open("xb") as stream:
        stream.write(raw)


def _search(query: Query | IdQuery, target: Path, client: ReadingClient, progress: Callable[[str], None]) -> Result:
    from .arxiv_report import write_search

    receipts = []
    by_id = isinstance(query, IdQuery)
    keys = (_BY_ID,) if by_id else query.terms
    for n, term in enumerate(keys, 1):
        if client.cancelled.is_set() or "export.arxiv.org" in client.paused:
            receipts.append({"error": "cancelled" if client.cancelled.is_set() else "paused"})
            continue
        try:
            if by_id:
                progress(f"核对 arXiv 返回的 {len(query.identifiers)} 个编号")
                url = feed.ids_url(query.identifiers)
                raw = _response(client.arxiv_ids(query.identifiers), url)
                feed.parse_ids(raw, query.identifiers)
            else:
                progress(f"查询 arXiv 题名 {n}/{len(keys)}  ·  {term}")
                url = feed.url(term, query.size)
                raw = _response(client.arxiv_titles(term, query.size), url)
                feed.parse(raw, term, query.size)
        except NetworkError as exc:
            reason = ("cancelled" if exc.category == "cancelled" else
                      "access" if "export.arxiv.org" in client.paused else "network")
            receipts.append({"error": reason})
        except ValueError:
            receipts.append({"error": "response"})
        else:
            _save(target / f"response-{n}.xml", raw)
            receipts.append({"url": url, "sha256": _sha(raw)})
    spec = ({"format": "arxiv-ids-v1", "identifiers": query.identifiers} if by_id else
            {"format": "arxiv-titles-v1", "terms": query.terms, "size": query.size})
    if by_id and query.titles:
        spec.update(format="arxiv-compare-v1", titles=query.titles)
    _write(target / _CAPTURE, {**spec, "responses": receipts})
    checked = catalog(target)
    html = write_search(target, checked)
    unit = "次编号查询" if by_id else "个检索词"
    message = (f"arXiv 完成 {len(checked.pages)}/{len(keys)} {unit}，"
               f"得到 {len(checked.rows)} 篇作者稿题录。未取 PDF。")
    return Result(target, html, message, len(checked.pages), len(keys), client.request_count)


def _check(paper: feed.Paper, receipt: dict, selection: Selection, client: ReadingClient) -> bytes | None:
    version = paper.version
    page = _response(client.request(version.page, timeout=30, max_bytes=arxiv_files.MAX_PAGE,
                                    accept="text/html"), version.page)
    license_name = arxiv_files.page_license(page, paper)
    receipt.update(page_verified=True, page_sha256=_sha(page))
    if license_name:
        receipt["license"] = license_name
    if not selection.pdf or not license_name:
        receipt["status"] = "page_only" if not selection.pdf else "license_unconfirmed"
        return None
    raw = _response(client.request(version.pdf, timeout=45, max_bytes=MAX_ARTICLE_BYTES,
                                   accept="application/pdf"), version.pdf)
    def lookup(doi: str) -> bytes:
        from .access_openaire import registry_url

        url = registry_url(doi)
        if not url:
            raise AccessIssue("invalid_metadata", "不支持该 DOI 格式")
        receipt["printed_doi"] = doi
        body = _response(client.request(url, timeout=30, max_bytes=2 * 1024 * 1024,
                                        accept="application/json"), url)
        receipt["registration_sha256"] = _sha(body)
        return body

    notes = []
    pages = arxiv_files.check_pdf(raw, paper, lookup=lookup if selection.check_doi else None, notes=notes)
    if notes:
        receipt["identity_notes"] = notes
    receipt.update(status="manuscript_pending_review", pages=pages, sha256=_sha(raw), bytes=len(raw))
    return raw


def _check_versions(selection: Selection, target: Path, client: ReadingClient,
                    progress: Callable[[str], None]) -> Result:
    from .arxiv_report import write_checks

    details = []
    requests = 0
    for i, (n, paper) in enumerate(selection.selected, 1):
        receipt = {"number": n, "identifier": paper.identifier, "page_verified": False,
                   "ai_status": "pending", "science_approval": "none", "human_review": None}
        details.append(receipt)
        if client.cancelled.is_set() or "arxiv.org" in client.paused:
            receipt["status"] = "cancelled" if client.cancelled.is_set() else "paused"
            continue
        progress(f"核对作者稿 {i}/{len(selection.selected)}  ·  {paper.identifier}")
        client.begin_record()
        try:
            body = _check(paper, receipt, selection, client)
        except NetworkError as exc:
            receipt["status"] = ("cancelled" if exc.category == "cancelled" else
                                 "access" if exc.category == "provider_paused" or exc.status in (401, 403, 429)
                                 else "network")
        except AccessIssue as exc:
            receipt["status"] = exc.code
        except ValueError:
            receipt["status"] = "response"
        else:
            if body is not None:
                filename = "arxiv-" + paper.identifier + ".pdf"
                _save(target / filename, body)
                receipt["file"] = filename
        requests += client.request_count
    _write(target / "version-checks.json", {"format": "arxiv-checks-v1", "source_sha256": selection.digest,
                                           "requests": requests, "requested_pdf": selection.pdf,
                                           "check_printed_doi": selection.check_doi,
                                           "checks": details})
    html = write_checks(target, selection, details)
    pages = sum(e["page_verified"] for e in details)
    files = sum("file" in e for e in details)
    message = f"版本页已核对 {pages}/{len(details)} 篇，保存 {files} 份作者稿 PDF。"
    return Result(target, html, message, files if selection.pdf else pages, len(details), requests)


def run(query: Query | IdQuery | Selection, parent: Path, *, online: bool = False, cancelled: Event | None = None,
        progress: Callable[[str], None] = lambda _: None) -> Result:
    if online is not True:
        raise ValueError("请先核对发送范围并确认联网。")
    parent = _output_parent(str(parent)).resolve()
    if isinstance(query, IdQuery):
        feed.ids_url(query.identifiers)
        return _search(query, _destination(str(parent), "arxiv"), ReadingClient(cancelled), progress)
    if isinstance(query, Query):
        if query != prepare("\n".join(query.terms), query.size):
            raise ValueError("请重新核对 arXiv 检索词。")
        return _search(query, _destination(str(parent), "arxiv"), ReadingClient(cancelled), progress)
    if not isinstance(query, Selection) or parent.is_relative_to(query.source.resolve()):
        raise ValueError("请选择原检索目录以外的保存位置。")
    verified = catalog(query.source).select((n for n, _ in query.selected), pdf=query.pdf,
                                            check_doi=query.check_doi)
    if query != verified:
        raise ValueError("已选作者稿发生变化，请重新选择。")
    return _check_versions(verified, _destination(str(parent), "arxiv-check"), ReadingClient(cancelled), progress)
