"""Explicit, small registry checks on a fresh replay of a public search."""
from __future__ import annotations

import csv
import io
import unicodedata
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from threading import Event
from typing import TYPE_CHECKING

from . import cli, discovery, public_search
from .article_ids import valid_pmid
from .core import (VERSION_TYPES, classify_and_score, keyword_hits, merge_records, norm_doi, norm_title,
                   record_fingerprint, title_notice)
from .discovery_bridge import _redirected, load_discovery_run
from .jsonio import loads, read_bounded
from .library_actions import _destination, _output_parent
from .models import SOURCE_QUARANTINE, Record
from .outputs import _write_csv
from .review_queue import CONFLICT_FIELDS, _STEPS, _check_issues, _notice_columns, _step, _version_note
from .selected_report import conflict_advice, write_detail
from .topics import KeywordTopic
from .verification import SnapshotScope, crossref_urls, epmc_lookups

if TYPE_CHECKING:
    from .selected_pdf import LocalPDF

MAX_SELECTED = 5
_DETAILS = ["编号", "DOI", "PMID", "核对字段", "来源", "初筛值", "来源值", "来源在线日期", "来源纸刊日期"]
_CHANGED = "原始查询或所选记录有变化。请重新打开检索结果并核对编号。"
_LABELS = {
    "verified": "书目已核对", "verified_updates_unknown": "书目匹配，更新待查",
    "metadata_conflict": "书目信息冲突", "retracted": "数据库标记为撤稿",
    "publication_update": "有更新通知", "not_indexed": "未找到匹配书目",
    "unverified": "核验未完成", "invalid_identifier": "标识符无效",
}


@dataclass(frozen=True)
class Choice:
    number: int
    title: str
    year: str
    doi: str
    pmid: str
    fingerprint: str
    retained: bool
    abstract_gap: bool = False

    @property
    def identifiers(self) -> str:
        return "  ·  ".join(x for x in (f"DOI {self.doi}" if self.doi else "",
                                        f"PMID {self.pmid}" if self.pmid else "") if x)


def _needs_review(rec: Record) -> bool:
    return bool(rec.input_conflicts or rec.source_notices or rec.review_status != "pending"
                or SOURCE_QUARANTINE in rec.processing_warnings or title_notice(rec.title)
                or any(t.strip().casefold() in VERSION_TYPES for t in rec.publication_types))


def _abstract_note(rec: Record, kept: bool) -> str:
    if kept:
        return "核验摘要命中原词，已补回为待审候选"
    if rec.identity_status != "verified" or _needs_review(rec):
        return "核验或版本有待查项，未补回"
    if not rec.verified_abstract.strip():
        return "来源未提供可核验的摘要"
    if rec.relevance_status == "out_of_scope":
        return "核验摘要未命中原词"
    return "核验摘要有命中，未通过初筛条件"


def _choices(merged: list[Record], candidates: list[Record], notices: list[Record]) -> tuple[Choice, ...]:
    retained = {id(r) for r in candidates}
    eligible = retained | {id(r) for r in notices}
    choices = []
    for number, rec in enumerate(merged, 1):
        if not (rec.doi or rec.pmid):
            continue
        gap = id(rec) not in eligible
        if gap and (rec.relevance_status != "out_of_scope" or rec.identity_status != "unverified"
                    or norm_title(rec.abstract).strip() or _needs_review(rec)):
            continue
        doi = norm_doi(rec.doi)
        if ((rec.doi and not doi) or (rec.pmid and not valid_pmid(rec.pmid))
                or any(unicodedata.category(c)[0] == "C" for c in doi)):
            continue
        choices.append(Choice(number, rec.title, rec.year, doi, rec.pmid,
                              record_fingerprint(rec), id(rec) in retained, gap))
    return tuple(choices)


@dataclass(frozen=True)
class Catalog:
    search: public_search.Search
    source_sha256: str
    choices: tuple[Choice, ...]

    def select(self, numbers) -> Selection:
        ids = tuple(numbers)
        if not (1 <= len(ids) <= MAX_SELECTED and all(type(i) is int for i in ids)
                and len(ids) == len(set(ids))):
            raise ValueError(f"请选择 1 至 {MAX_SELECTED} 条不同记录。")
        chosen = tuple(c for c in self.choices if c.number in ids)
        if len(chosen) != len(ids):
            raise ValueError(_CHANGED)
        return Selection(self.search, self.source_sha256, chosen)


def snapshot_scope(folder: Path) -> SnapshotScope:
    """Restrict local rechecks by selected IDs and time. Never consume prior decisions or URLs."""
    return _snapshot_inputs(folder)[0]


def _snapshot_inputs(folder: Path) -> tuple[SnapshotScope, dict]:
    root = folder.absolute()
    cache, screen = root / "cache", root / "screen"
    manifest = screen / "run_manifest.json"
    try:
        if (any(_redirected(p) for p in (*reversed(root.parents), root, cache, screen, manifest))
                or not cache.is_dir()):
            raise ValueError
        saved = loads(read_bounded(manifest, 2 * 1024 * 1024, "oversize verification manifest"))
        args = saved["arguments"]
        selected = saved["selected_checks"]["records"]
        if (type(saved["schema_version"]) is not int or saved["schema_version"] != 3
                or saved["status"] not in ("completed", "completed_with_warnings")
                or args["verify_online"] is not True or args["refresh_verification"] is not True
                or not isinstance(selected, list) or not 1 <= len(selected) <= MAX_SELECTED):
            raise ValueError
        start = datetime.fromisoformat(saved["started_at_utc"])
        end = datetime.fromisoformat(saved["completed_at_utc"])
        if not start <= end <= datetime.now(timezone.utc):
            raise ValueError
        urls = set()
        for item in selected:
            doi, pmid = item["doi"], item["pmid"]
            if (not isinstance(doi, str) or not isinstance(pmid, str) or not (doi or pmid)
                    or norm_doi(doi) != doi or (pmid and not valid_pmid(pmid))):
                raise ValueError
            if doi:
                urls.update(crossref_urls(doi))
            urls.update(url for _, url in epmc_lookups(doi, pmid))
        return SnapshotScope(cache, frozenset(urls), start, end), saved
    except (OSError, ValueError, TypeError, KeyError, OverflowError) as exc:
        raise ValueError("请选择由本人保存的完整选篇核验目录，包含 screen 和 cache。") from exc


def catalog(folder: Path) -> Catalog:
    """Load untrusted discovery inputs locally. Never take IDs from an editable spreadsheet."""
    inspected = public_search.inspect_capture(folder)
    search, screen_digest = inspected.search, inspected.screen_digest
    del inspected
    capture = search.capture
    if capture is None or _redirected(capture / "discovery.json"):
        raise ValueError(_CHANGED)
    try:
        discovery._response_index(capture, search.plan(), expected_index_hash=search.index_hash)
        topic, raw, provenance = load_discovery_run(capture)
    except (OSError, ValueError, KeyError, TypeError, RecursionError) as exc:
        raise ValueError("原始检索文件缺失或已改变，请重新选择完整的结果文件夹。") from exc
    # Check for a stale report before selection. Confirmed targets still undergo a fresh replay.
    if screen_digest is not None and screen_digest != provenance["source_sha256"]:
        raise ValueError("检索报告和初筛记录不一致。请在本机从原始响应重新初筛，再核对编号。")
    if search.local_terms:
        from .local_spellings import expand
        topic = expand(topic, search.local_terms)
    merged = merge_records((r for r in raw if SOURCE_QUARANTINE not in r.processing_warnings),
                           topic, shared_titles={})
    choices = _choices(merged, *cli.screening_lists(merged))
    if not choices:
        raise ValueError("没有可按 DOI 或 PMID 核验的记录，请查看初筛结果和未导入清单。")
    return Catalog(search, provenance["source_sha256"], choices)


@dataclass(frozen=True)
class Selection:
    search: public_search.Search
    source_sha256: str
    choices: tuple[Choice, ...]

    def outgoing(self) -> dict[str, tuple[str, str]]:
        routes = {}
        for c in self.choices:
            if c.doi:
                direct, reverse = crossref_urls(c.doi)
                routes[direct] = ("crossref", "书目信息")
                routes[reverse] = ("crossref", "撤稿和更正")
            for kind, url in epmc_lookups(c.doi, c.pmid):
                routes[url] = ("europepmc", kind.upper() + " 书目和更新")
        return routes

    def preview(self) -> str:
        dois = list(dict.fromkeys(c.doi for c in self.choices if c.doi))
        pmids = list(dict.fromkeys(c.pmid for c in self.choices if c.pmid))
        sections = [f"核验 {len(self.choices)} 条记录，最多发送 {len(self.outgoing())} 次请求。"]
        if missing := sum(c.abstract_gap for c in self.choices):
            sections.append(f"其中 {missing} 条初筛时只有题名，未保留。用相同请求补查摘要。"
                            "核验通过且新摘要命中时，只在新结果中补回为待审候选。")
        if dois:
            sections.append("Crossref  ·  api.crossref.org\n书目、撤稿和更正\n"
                            + "\n".join("  DOI " + d for d in dois))
        sections.append("Europe PMC  ·  www.ebi.ac.uk\n书目和更新\n"
                        + "\n".join(["  DOI " + d for d in dois] + ["  PMID " + p for p in pmids]))
        if pmids:
            sections.append("能通过 DOI 确认 PMID 时，省去该 PMID 请求。新发现的 DOI 不会转发。")
        sections.append("只发送上面列出的编号。不发送题名、检索词、文献库或 PDF。"
                        "本次按现有规则重放初筛，序号可能变化。新结果单独保存，不合并上次核验或审核决定。")
        return "\n\n".join(sections)


def _comparison(choice: Choice, rec: Record, rows: list[dict]) -> list[str]:
    """Show the reported fields side by side without choosing a winning provider."""
    fields = set()
    for check in rec.identity_checks:
        fields.update(check.get("conflict_fields", []))
        fields.update(check.get("citation_conflicts", {}))
    fields.intersection_update(CONFLICT_FIELDS)
    if not fields:
        return []

    def display(value) -> str:
        return " | ".join(value) if isinstance(value, list) else value

    hints = []
    if "year" in fields and rec.year:
        hints.append("初筛年份 " + rec.year)
    if "journal" in fields and rec.journal:
        hints.append("初筛刊名 " + rec.journal[:160])
    if "authors" in fields:
        position = next((c["author_position"] for c in rec.identity_checks if c.get("author_position")), 1)
        hints.append(f"请核对第 {position} 位署名及作者顺序")
        if rec.authors:
            hints.append(f"初筛署名 {len(rec.authors)} 条")
    for check in rec.identity_checks:
        source = {"crossref": "Crossref", "europepmc": "Europe PMC"}.get(check["source"])
        if not source or "remote_title" not in check:
            continue
        dates = check.get("publication_dates", {})
        online, printed = dates.get("online", ""), dates.get("print", "")
        if "year" in fields:
            parts = [text + date for text, date in (("在线 ", online), ("纸刊 ", printed)) if date]
            if not parts and check["remote_year"]:
                parts.append("年份 " + check["remote_year"][:10])
            if parts:
                hints.append(source + " " + "，".join(parts))
        if "journal" in fields and check["remote_journal"]:
            hints.append(source + " " + check["remote_journal"][:160])
        if "authors" in fields and check.get("remote_authors"):
            hints.append(f"{source} 署名 {len(check['remote_authors'])} 条")
        for key, label in CONFLICT_FIELDS.items():
            if key not in fields:
                continue
            name = "standard_numbers" if key == "ISSN" else key
            rows.append(dict(zip(_DETAILS, (
                choice.number, choice.doi, choice.pmid, label, source, display(getattr(rec, name)),
                display(check.get("remote_" + name, "")), online, printed,
            ), strict=True)))
    return list(dict.fromkeys(hints))[:8]


def network_path(path: Path) -> bool:
    return path.drive.startswith("\\\\") or str(path).startswith("//")


def _check_pick_list(path: Path, choices: tuple[Choice, ...]) -> None:
    """The original comparison sheet can veto a changed list, never supply IDs or decisions."""
    try:
        if _redirected(path) or not path.is_file():
            raise ValueError
        raw = read_bounded(path, 2 * 1024 * 1024, "oversize selection sheet")
        rows = csv.reader(io.StringIO(raw.decode("utf-8-sig"), newline=""), strict=True)
        if next(rows, [])[:4] != ["编号", "题名", "DOI", "PMID"]:
            raise ValueError
        for row, choice in zip(rows, choices, strict=True):
            if len(row) < 4 or (row[0], row[2], row[3]) != (str(choice.number), choice.doi, choice.pmid):
                raise ValueError
    except (OSError, ValueError, csv.Error) as exc:
        raise ValueError("原选篇核验表缺失或与清单不符，请选择完整的原核验目录。") from exc


@dataclass(frozen=True)
class SavedSelection:
    """Rebuild the original picks. The old result labels and abstracts are never inputs."""
    folder: Path

    def restore(self) -> tuple[Selection, SnapshotScope]:
        if network_path(self.folder):
            raise ValueError("请选择保存在本机的原选篇核验目录。")
        scope, saved = _snapshot_inputs(self.folder)
        original = saved["selected_checks"]
        digest = original.get("discovery_sha256")
        if not isinstance(saved.get("input"), dict) or saved["input"].get("sha256") != digest:
            raise ValueError(_CHANGED)
        picks = tuple((r.get("number"), r["doi"], r["pmid"]) for r in original["records"])
        del saved, original
        book = catalog(self.folder)
        if book.search.capture != scope.directory.parent / "capture" or digest != book.source_sha256:
            raise ValueError(_CHANGED)
        selected = book.select(number for number, _, _ in picks)
        if tuple((c.number, c.doi, c.pmid) for c in selected.choices) != picks:
            raise ValueError(_CHANGED)
        _check_pick_list(self.folder / "screen" / "selected_checks.csv", selected.choices)
        return selected, scope


@dataclass
class SelectedChecks:
    selection: Selection
    client: public_search.ConfirmedClient | None
    local_pdf: LocalPDF | None = None

    def targets(self, merged: list[Record], candidates: list[Record], notices: list[Record]) -> list[Record]:
        # Compare the complete chosen set on a fresh replay before the very first request.
        numbers = {c.number for c in self.selection.choices}
        current = tuple(c for c in _choices(merged, candidates, notices) if c.number in numbers)
        if current != self.selection.choices:
            raise ValueError(_CHANGED)
        return [merged[c.number - 1] for c in current]

    def recover(self, records: list[Record], topic: KeywordTopic, threshold: int) -> list[Record]:
        """Only re-screen explicitly selected, verified title-only misses. Never expand the request set."""
        additions = []
        for choice, rec in zip(self.selection.choices, records, strict=True):
            if (not choice.abstract_gap or rec.identity_status != "verified" or _needs_review(rec)
                    or not keyword_hits(topic.products, rec.verified_abstract)):
                continue
            classify_and_score(rec, topic)
            if (rec.relevance_status in ("manual_review", "background_review")
                    and rec.relevance_score >= threshold):
                additions.append(rec)
        return additions

    def report(self, out: Path, records: list[Record], candidates: list[Record]) -> dict:
        headers = ["编号", "题名", "DOI", "PMID", "核验结果", "建议操作", "下一步", "核验待查项", "版本提示",
                   "核查DOI", "更新通知DOI", "更新类型", "新发现未转发的DOI", "保留为候选", "身份核验", "record_hash", "摘要补查"]
        rows, summary, comparisons = [], [], []
        pdf_cards = {}
        retained = {id(r) for r in candidates}
        recovered = 0
        for choice, rec in zip(self.selection.choices, records, strict=True):
            cards = Counter(c.get("source_kind") for c in rec.evidence
                            if c.get("eligible") is True and rec.identity_status == "verified")
            if self.local_pdf is not None and choice.number == self.local_pdf.number:
                if rec.pdf_identity_status != "matched" or rec.pdf_sha256 != self.local_pdf.sha256:
                    raise ValueError("指定 PDF 与本次核验记录不符。")
                pdf_cards[choice.number] = cards["pdf_results"]
            kept = id(rec) in retained
            step = _step(rec, kept, cards)
            gap_note = _abstract_note(rec, kept) if choice.abstract_gap else ""
            recovered += choice.abstract_gap and kept
            if choice.abstract_gap and step == "screened_out":
                if rec.identity_status != "verified":
                    step = "not_indexed" if rec.identity_status == "not_indexed" else "verify"
                elif _needs_review(rec):
                    step = "document_type"
            action, advice = _STEPS[step]
            if step == "metadata_conflict":
                advice = conflict_advice(rec, advice)
            label = _LABELS[rec.identity_status]
            new_doi = next((c["discovered_doi"] for c in rec.identity_checks if c.get("discovered_doi")), "")
            issues = _check_issues(rec)
            rows.append(dict(zip(headers, (
                choice.number, rec.title, rec.doi, rec.pmid, label, action, advice, issues, _version_note(rec),
                *_notice_columns(rec), new_doi, "是" if kept else "否", rec.identity_status,
                record_fingerprint(rec), gap_note,
            ), strict=True)))
            summary.append({"number": choice.number, "doi": choice.doi, "pmid": choice.pmid,
                            "status": rec.identity_status, "label": label, "action": action, "issues": issues,
                            "comparison": _comparison(choice, rec, comparisons), "abstract_check": gap_note})
        _write_csv(out / "selected_checks.csv", rows, headers)
        if comparisons:
            _write_csv(out / "selected_comparison.csv", comparisons, _DETAILS)
        detail = write_detail(out, records, rows, bool(comparisons), offline=self.client is None, pdf_cards=pdf_cards)
        return {"records": summary, "file": "selected_checks.csv",
                "requests": self.client.attempts if self.client is not None else 0,
                "maximum_requests": self.client.total if self.client is not None else 0,
                "detail": detail, "recovered": recovered, "initial_retained": len(candidates) - recovered,
                "comparison_rows": len(comparisons), "index_sha256": self.selection.search.index_hash,
                "discovery_sha256": self.selection.source_sha256}


def run(selection: Selection | SavedSelection, parent: Path, *, online: bool = False, cancelled: Event | None = None,
        progress: Callable[[str], None] = lambda _: None, local_pdf: LocalPDF | None = None) -> public_search.Result:
    scope = None
    if local_pdf is not None and not isinstance(selection, SavedSelection):
        raise ValueError("单篇 PDF 只能在本机重放原选篇时指定。")
    if isinstance(selection, SavedSelection):
        if online is not False:
            raise ValueError("原选篇复核只能在本机使用。")
        if network_path(parent):
            raise ValueError("请在本机选择保存位置。")
        selection, scope = selection.restore()
        if local_pdf is not None:
            local_pdf.check_selection(selection)
    elif online is not True:
        raise ValueError("请先确认核验编号和联网范围。")
    target = _output_parent(str(parent)).resolve()
    original = selection.search.capture
    if original is None or target.is_relative_to(original.parent.resolve()):
        raise ValueError("请在原检索目录之外选择保存位置。")
    if scope is None and catalog(original).select(c.number for c in selection.choices) != selection:
        raise ValueError(_CHANGED)
    stop = cancelled or Event()
    directory = _destination(str(target), "recheck" if scope else "verify")
    progress("正在本机重放原始检索结果并核对选择…")
    discovery.execute(selection.search.plan(), directory / "capture", replay_dir=original,
                      online=False, preserve_failures=True, expected_index_hash=selection.search.index_hash)
    client = None if scope else public_search.ConfirmedClient(selection.outgoing(), stop, progress)
    counts = public_search._screen(directory, SelectedChecks(selection, client, local_pdf),
                                   local_terms=selection.search.local_terms, snapshot_scope=scope)
    rows = counts["selected_checks"]["records"]
    verified = sum(r["status"] == "verified" for r in rows)
    prefix = "已停止后续请求。" if stop.is_set() else ""
    if client is not None and client.paused:
        prefix += "服务限流、拒绝访问或连续失败，已暂停相应来源。"
    added = counts["selected_checks"]["recovered"]
    recovery = f"补回 {added} 条待审候选。" if any(c.abstract_gap for c in selection.choices) else ""
    attempts = counts["selected_checks"]["requests"]
    if scope:
        prefix = f"原选篇离线复核，读取 {counts['metadata_cache']['disk_hits']} 份有效快照。引用前请联网复查撤稿和更正。"
    message = (f"{prefix}已选 {len(rows)} 条，发起 {attempts} 次请求。"
               f"通过书目核验 {verified} 条。\n{recovery}请查看每条的更新情况，仍需人工复核。")
    return public_search.Result(directory, directory / "screen" / counts["overview_file"], message,
                                verified, len(rows), attempts, 0, counts["retained"])
