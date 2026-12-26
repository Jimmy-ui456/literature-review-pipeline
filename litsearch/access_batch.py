"""Preview a small reading list and save each confirmed file outside the search results."""
from __future__ import annotations

import hashlib
import json
import re
from collections import Counter
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path
from threading import Event

from . import access_elife, access_frontiers, access_openaire, access_paper_sites, access_scielo
from .access_checks import eligible
from .access_history import History
from .access_report import platform_results, readable_files, write_report
from .access_sources import plos_file
from .access_transport import MAX_REQUESTS, ReadingClient
from .core import norm_doi
from .discovery_bridge import _redirected
from .jsonio import MAX_INPUT_JSON_BYTES, loads, read_bounded
from .library_actions import _destination, _output_parent
from .models import Record
from .open_access import PROVIDERS, retrieve
from .outputs import _atomic_write_text, checked_screen_rows
from .public_search import _PROVIDERS, Result

MAX_SELECTED = 10
_CHANGED = "初筛文件或所选书目已改变。请重新打开完整的初筛结果并选择。"


@dataclass(frozen=True)
class ReadingHint:
    rank: int
    label: str

    @property
    def platform(self) -> str:
        """Direct reading hints only. Two different PMC hints still describe one platform."""
        if self.rank > 1:
            return ""
        return "PMC" if self.label.startswith("PMC ") else self.label.removesuffix(" PDF")


@dataclass(frozen=True)
class Choice:
    number: int
    title: str
    year: str
    doi: str
    pmid: str
    pmcid: str
    retained: bool = True
    abstract_gap: bool = False
    open_index: bool = False
    manual: bool = False
    origins: tuple[str, ...] = ()
    confirm_serial: bool = False
    confirm_byline: bool = False

    @property
    def origin_note(self) -> str:
        return "题录来源  " + "、".join(self.origins) if self.origins else ""

    def reading_hint(self, include_pdf: bool = False) -> ReadingHint:
        """Only rank paths applicable to this selection. A hint never grants access."""
        if self.open_index and self.pmcid:
            return ReadingHint(0, "PMC 开放索引")
        if plos_file(self.doi, "manuscript"):
            return ReadingHint(0, "PLOS")
        if access_elife.api_url(self.doi):
            return ReadingHint(0, "eLife")
        if self.pmcid:
            return ReadingHint(1, "PMC 编号")
        if access_frontiers.registry_url(self.doi):
            return ReadingHint(1, "Frontiers")
        if access_scielo.registry_url(self.doi):
            return ReadingHint(1, "SciELO Brasil PDF" if include_pdf else "SciELO Brasil")
        if include_pdf and not self.pmid and (source := access_paper_sites.site(self.doi)):
            return ReadingHint(1, source.name + " PDF")
        return ReadingHint(2, "开放索引") if self.open_index else ReadingHint(3, "")

    @property
    def priority(self) -> int:
        return self.reading_hint().rank

    @property
    def identifiers(self) -> str:
        return "  ·  ".join(x for x in (f"DOI {self.doi}", f"PMID {self.pmid}" if self.pmid else "",
                                        self.pmcid) if x)


def _spread(routes, ranks: dict[int, int], platforms: dict[int, str], picked: dict, limit: int) -> None:
    """Balance direct platforms within this keyword's share, counting existing picks."""
    counts = Counter(platforms.get(n, "") for n in picked)
    candidates = {}
    for route, numbers in enumerate(routes):
        for pos, number in enumerate(numbers):
            if number in ranks and platforms[number] and number not in picked:
                candidates.setdefault(number, (route, pos))
    by_source = Counter()

    def order(number):
        route, pos = candidates[number]
        return counts[platforms[number]], ranks[number], by_source[route], pos, route

    while candidates and len(picked) < limit:
        number = min(candidates, key=order)
        route, _ = candidates.pop(number)
        picked[number] = None
        counts[platforms[number]] += 1
        by_source[route] += 1


def _fill(routes, ranks: dict[int, int], picked: dict, limit: int,
          platforms: dict[int, str] | None = None) -> None:
    if platforms and len(picked) < limit:
        _spread(routes, ranks, platforms, picked, limit)
    for priority in sorted(set(ranks.values())):
        if len(picked) >= limit:
            return
        groups = [[n for n in row if n not in picked and ranks.get(n) == priority] for row in routes]
        groups = [row for row in groups if row]
        if not groups:
            continue
        base, extra = divmod(limit - len(picked), len(groups))
        for index, row in enumerate(groups):
            slots = base + (index < extra)
            for n in row:
                if not slots:
                    break
                if n not in picked:
                    picked[n] = None
                    slots -= 1
        for row in groups:
            for n in row:
                if len(picked) >= limit:
                    return
                picked[n] = None


@dataclass(frozen=True)
class Catalog:
    screen: Path
    source_sha256: str
    choices: tuple[Choice, ...]
    excluded: int
    routes: tuple[tuple[int, ...], ...] = ()
    route_terms: tuple[str, ...] = ()

    def suggest(self, limit: int = MAX_SELECTED, *, keep: Iterable[int] = (),
                visible: Iterable[int] | None = None, prefer_open: bool = False,
                history: History = History(), missing_pdf: bool = False, include_pdf: bool = False,
                spread_platforms: bool = False) -> tuple[int, ...]:
        """Share slots across terms, then sources. Suggestions never bypass the DOI check."""
        if type(limit) is not int or not 1 <= limit <= MAX_SELECTED:
            raise ValueError(f"建议篇数应在 1 至 {MAX_SELECTED} 之间。")
        if any(type(flag) is not bool for flag in (prefer_open, missing_pdf, include_pdf, spread_platforms)):
            raise ValueError("请重新确认选篇方式。")
        picked = dict.fromkeys(keep)
        available = {c.number for c in self.choices}
        if len(picked) > limit or not picked.keys() <= available or any(type(k) is not int for k in picked):
            raise ValueError("请重新核对已选序号。")
        if visible is not None:
            available.intersection_update(n for n in visible if type(n) is int)
        available.difference_update(picked)
        if missing_pdf:
            available.intersection_update(history.missing_pdf - history.other_pdf)
        else:
            available.difference_update(history.skip)
        if len(picked) == limit or not available:
            return tuple(picked)
        prefer_open = prefer_open or spread_platforms
        platforms: dict[int, str] | None = {} if spread_platforms else None
        ranks: dict[int, int] = {}
        for c in self.choices:
            eligible = c.number in available and not (prefer_open and c.manual)
            # Platform balance counts even hidden manual picks, without ranking them again.
            if not eligible and not (spread_platforms and c.number in picked):
                continue
            if not prefer_open:
                ranks[c.number] = 0
                continue
            hint = c.reading_hint(include_pdf or missing_pdf)
            if eligible:
                ranks[c.number] = hint.rank
            if platforms is not None:
                platforms[c.number] = hint.platform
        by_term: dict[str, list[tuple[int, ...]]] = {}
        for i, row in enumerate(self.routes):
            if any(n in ranks for n in row):
                term = self.route_terms[i] if len(self.route_terms) == len(self.routes) else ""
                by_term.setdefault(term, []).append(row)
        if by_term:
            base, extra = divmod(limit - len(picked), len(by_term))
            for index, group in enumerate(by_term.values()):
                _fill(group, ranks, picked, len(picked) + base + (index < extra), platforms)
            # An overlapping term or a small result set may not fill its quota.
            _fill(self.routes, ranks, picked, limit, platforms)
        if platforms and len(picked) < limit:
            _spread((tuple(ranks),), ranks, platforms, picked, limit)
        if len(picked) < limit:
            for c in sorted((c for c in self.choices if c.number in ranks),
                            key=lambda c: (ranks[c.number], not c.pmcid)):
                if len(picked) == limit:
                    break
                picked[c.number] = None
        return tuple(picked)

    def select(self, numbers: Iterable[int], *, include_pdf: bool = False, provider: str = "auto",
               check_arxiv: bool = False, check_archives: bool = False) -> Selection:
        ids = tuple(numbers)
        if (not 1 <= len(ids) <= MAX_SELECTED or any(type(i) is not int or i < 1 for i in ids)
                or len(ids) != len(set(ids))):
            raise ValueError(f"请选择 1 至 {MAX_SELECTED} 个不同的候选编号。")
        if (type(include_pdf) is not bool or provider not in PROVIDERS or type(check_arxiv) is not bool
                or type(check_archives) is not bool or ((check_arxiv or check_archives) and provider != "auto")):
            raise ValueError("请重新确认全文来源及 PDF 选项。")
        if provider in ("publisher", "scielo", "joss", "acl") and not include_pdf:
            raise ValueError("该途径只提供 PDF，请同时选择获取 PDF。")
        picked = tuple(c for c in self.choices if c.number in ids)
        if len(picked) != len(ids):
            raise ValueError("该编号不在可选列表中。请查看原始候选序号、版本及 DOI。")
        return Selection(self.screen, self.source_sha256, picked, include_pdf, provider, check_arxiv, check_archives)


@dataclass(frozen=True)
class Selection:
    screen: Path
    source_sha256: str
    choices: tuple[Choice, ...]
    include_pdf: bool
    provider: str
    check_arxiv: bool = False
    check_archives: bool = False

    def preview(self) -> str:
        return preview(self.choices, self.provider, self.include_pdf, self.check_arxiv, self.check_archives)


def preview(choices: tuple[Choice, ...], provider: str, include_pdf: bool, check_arxiv: bool = False,
            check_archives: bool = False) -> str:
    ids = [(f"{c.number}. " if c.number else "") + f"DOI {c.doi}" + (f"   {c.pmcid}" if c.pmcid else "")
           for c in choices]
    needs_id = any(not c.pmcid for c in choices)
    sources = []
    if provider == "openaire":
        sources.append("PMC 开放数据  ·  pmc-oa-opendata.s3.amazonaws.com")
    elif provider not in ("joss", "acl", "scielo-xml") and (provider != "frontiers" or any(c.pmcid for c in choices)):
        sources.append("NCBI 编号与 PMC 开放数据  ·  pmc.ncbi.nlm.nih.gov、pmc-oa-opendata.s3.amazonaws.com")
    if provider == "openaire" or (provider == "auto" and needs_id):
        sources.append("OpenAIRE Graph  ·  api.openaire.eu。仅用公开 DOI 补查编号，原文另由 PMC 核对。")
        if any(c.confirm_byline for c in choices):
            sources.append("Crossref  ·  api.crossref.org。仅用 DOI 补核署名与正式版许可，不发送姓名或 ORCID。")
        if any(c.confirm_serial for c in choices):
            sources.append("Crossref  ·  api.crossref.org。用公开 DOI 核对 dblp 缺少的刊号和正式版许可。")
    if provider == "frontiers" or (provider == "auto" and any(
            access_frontiers.registry_url(c.doi) and (not c.pmcid or include_pdf) for c in choices)):
        sources.append("Crossref 正式版许可与 Frontiers 期刊页和原文  ·  api.crossref.org、www.frontiersin.org")
    if ((provider in {"scielo-xml", "auto"} or (include_pdf and provider in {"publisher", "scielo"}))
            and any(access_scielo.registry_url(c.doi) and (not c.pmcid or provider == "scielo") for c in choices)):
        kind = "PDF" if provider in {"publisher", "scielo"} else ("正文或 PDF" if include_pdf else "正文")
        sources.append(f"Crossref 正式版许可与 SciELO 巴西站 {kind}  ·  api.crossref.org、www.scielo.br")
    if include_pdf:
        for key, name, host in (("joss", "JOSS", "joss.theoj.org"), ("acl", "ACL Anthology", "aclanthology.org")):
            if provider == key or (provider in ("auto", "publisher") and any(
                    not c.pmcid and (paper := access_paper_sites.site(c.doi)) and paper.name == name for c in choices)):
                sources.append(f"Crossref 出版登记、{name} 出版页和 PDF  ·  api.crossref.org、{host}")
    if provider in {"auto", "oai", "europepmc"} or (
            needs_id and provider not in {"publisher", "scielo", "scielo-xml", "frontiers", "openaire", "joss", "acl"}):
        sources.append("Europe PMC  ·  www.ebi.ac.uk")
    if provider in {"auto", "oai"}:
        sources.append("PMC OAI-PMH  ·  pmc.ncbi.nlm.nih.gov")
    if provider in {"auto", "plos"} and any(plos_file(c.doi, "manuscript") for c in choices):
        sources.append("PLOS  ·  journals.plos.org、plos-corpus-prod.storage.googleapis.com")
    if provider in {"auto", "elife"} and any(access_elife.api_url(c.doi) for c in choices):
        sources.append("eLife  ·  api.elifesciences.org、cdn.elifesciences.org")
    if provider == "publisher" or (provider == "auto" and needs_id):
        sources.append("OpenAlex  ·  api.openalex.org")
        if include_pdf:
            sources.append("开放期刊  ·  rrpharmacology.ru、innovareacademics.in、journals.innovareacademics.in、"
                           "www.mdpi.com、mdpi-res.com、link.springer.com、www.matec-conferences.org、"
                           "theamericanjournals.com")
        if check_arxiv:
            sources.append("另查 arXiv 作者稿版本  ·  export.arxiv.org"
                           + ("、arxiv.org。仅在确认 CC BY 4.0 及期刊 DOI 后另存作者稿 PDF。" if include_pdf else ""))
        if check_archives:
            sources.append("另查 HAL 和 Zenodo 公开存档  ·  api.archives-ouvertes.fr、zenodo.org。"
                           "可用初筛保留的 OpenAIRE 存档编号核对，符合条件的副本会单独保存。")
    kind = "开放全文及 PDF" if include_pdf else "开放正文，不取 PDF"
    return (f"选取 {len(ids)} 篇，尝试获取{kind}。含文件跳转，最多 {MAX_REQUESTS * len(ids)} 次请求。\n\n"
            + "\n".join(ids) + "\n\n可能访问的服务\n" + "\n".join(sources)
            + "\n\n仅使用以上公开编号和由此核对出的文章编号、文件地址。不上传题名、检索词、论文或文献库。"
            "不登录、不付费。另存阅读副本，仍需人工复核。")


@dataclass(frozen=True)
class _Route:
    numbers: tuple[int, ...]
    term: str
    provider: str
    open_index: bool


def _routes(manifest: dict, count: int) -> tuple[_Route, ...]:
    coverage = manifest.get("query_coverage")
    rows = coverage.get("routes") if isinstance(coverage, dict) else None
    if not isinstance(rows, list) or len(rows) > 500:
        return ()
    result = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        if row.get("status") == "partial":
            if (type(row.get("validated_prefix")) is not int or row["validated_prefix"] not in (1, 2)
                    or type(row.get("checked")) is not int or type(row.get("retained")) is not int
                    or row["checked"] < row["retained"] or row.get("recovery") not in ("retry_failed", "new_search")):
                continue
        elif row.get("status") not in ("api_reported_end", "budget_truncated"):
            continue
        ns = row.get("candidate_numbers")
        if (isinstance(ns, list) and ns and type(row.get("retained")) is int
                and len(ns) == row["retained"] <= count
                and all(type(n) is int and 1 <= n <= count for n in ns) and len(set(ns)) == len(ns)):
            term, provider = row.get("term"), row.get("provider")
            if not isinstance(provider, str) or provider not in _PROVIDERS:
                provider = ""
            hint = (provider in ("openalex", "openaire", "doaj")
                    or (provider == "europepmc" and row.get("open_extra") is True))
            result.append(_Route(tuple(ns), term if isinstance(term, str) and len(term) <= 120 else "",
                                 provider, hint))
    return tuple(result)


_MANUAL_TYPES = frozenset({
    "letter", "comment", "editorial", "commentary", "peer-review", "news", "book-review",
    "book", "book-chapter", "book-section", "book section", "proceedings", "dissertation", "thesis",
})
_MANUAL_PREFIX = re.compile(
    r"^(?:editorial(?:\s+note)?|editor[’']s\s+note|comment(?:ary)?\s+on|commentary|letter\s+to\s+the\s+editor)\s*[:：]",
    re.IGNORECASE,
)


def _manual_choice(record: Record) -> bool:
    """Reserve automatic full-text slots for papers. Never reclassify or discard a record."""
    return (any(t.strip().casefold() in _MANUAL_TYPES for t in record.publication_types)
            or bool(_MANUAL_PREFIX.match(record.title.lstrip())))


def _read(folder: Path) -> tuple[Catalog, list[Record]]:
    directory = Path(folder).absolute()
    screen = directory / "screen" if (directory / "screen").is_dir() else directory
    index, rows = screen / "run_manifest.json", screen / "literature_records.json"
    try:
        if (any(_redirected(p) for p in (*directory.parents, directory, screen, index, rows))
                or not index.is_file() or not rows.is_file()):
            raise ValueError(_CHANGED)
        raw = read_bounded(index, MAX_INPUT_JSON_BYTES, _CHANGED)
        manifest = loads(raw)
        if not isinstance(manifest, dict) or not isinstance(manifest.get("counts"), dict):
            raise ValueError(_CHANGED)
        records = [Record.from_dict(row) for row in checked_screen_rows(screen, manifest, retained=True)]
    except (OSError, ValueError, TypeError, KeyError, RecursionError) as exc:
        raise ValueError(_CHANGED) from exc
    occurrences = Counter(norm_doi(r.doi) for r in records)
    routes = _routes(manifest, len(records))
    hints = {n for route in routes if route.open_index for n in route.numbers}
    sources = {key: set() for key in _PROVIDERS}
    for route in routes:
        if route.provider:
            sources[route.provider].update(route.numbers)
    items = tuple(Choice(i, r.title, r.year, norm_doi(r.doi), r.pmid, r.pmcid.upper(), open_index=i in hints,
                         confirm_serial=bool(access_openaire.supplementary_registry(r)),
                         confirm_byline=bool(access_openaire.byline_registry(r)),
                         manual=_manual_choice(r),
                         origins=tuple(name for key, name in _PROVIDERS.items() if i in sources[key]))
                  for i, r in enumerate(records, 1) if eligible(r) and occurrences[norm_doi(r.doi)] == 1)
    if not items:
        raise ValueError("没有可选的开放全文候选。请先核对 DOI、重复记录、版本和出版通知。")
    return Catalog(screen.resolve(), hashlib.sha256(raw).hexdigest(), items, len(records) - len(items),
                   tuple(r.numbers for r in routes), tuple(r.term for r in routes)), records


def catalog(folder: Path) -> Catalog:
    return _read(folder)[0]


def selected_record(folder: Path, number: int, target: Path | None = None) -> Record:
    current, records = _read(folder)
    current.select((number,))
    if target is not None:
        _outside_search(target, current.screen)
    return records[number - 1]


def _outside_search(target: Path, screen: Path) -> None:
    source = screen.parent if screen.name.casefold() == "screen" else screen
    if target.resolve().is_relative_to(source):
        raise ValueError("请在原检索目录外另选保存位置。")


def parse_numbers(value: str) -> tuple[int, ...]:
    parts = re.split(r"[,，]", value.strip())
    if len(parts) > MAX_SELECTED or any(not re.fullmatch(r"[1-9][0-9]{0,8}", p.strip()) for p in parts):
        raise ValueError(f"请用逗号分隔 1 至 {MAX_SELECTED} 个候选序号。")
    return tuple(int(p) for p in parts)


def _item(choice: Choice, directory: Path, result: dict, leaf: str) -> dict:
    receipt = directory / leaf / "access.json"
    return {"number": choice.number, "doi": choice.doi, "title": choice.title, "year": choice.year,
            "pmid": result.get("pmid") or choice.pmid, "pmcid": result.get("pmcid") or choice.pmcid,
            "receipt": f"{leaf}/access.json", "receipt_sha256": hashlib.sha256(receipt.read_bytes()).hexdigest(),
            "status": result["status"], "reason": result.get("reason", ""),
            "platform": result.get("platform", ""), "article_type": result.get("article_type", ""),
            "license_code": result.get("license_code", ""), "pdf": result["pdf"],
            "author_version": result.get("author_version", {}), "archive": result.get("archive", {}),
            **{key: result[key] for key in ("publisher_version", "license_url", "license_evidence", "identifier_evidence")
               if key in result},
            "requests": result.get("request_count", len(result["attempts"])),
            "files": list(result["files"]), "attempts": result["attempts"]}


def _summary(selection: Selection, items: list[dict], stopped: bool) -> dict:
    count = len(selection.choices)
    pending = [{"number": c.number, "doi": c.doi, "title": c.title, "year": c.year, "files": [],
                "status": "not_started", "reason": "cancelled" if stopped else "pending"}
               for c in selection.choices[len(items):]]
    counts = {"selected": count, "not_started": len(pending), "processed": len(items),
              "matched": sum(r["status"] == "matched_pending_review" for r in items),
              "pdf": sum("article.pdf" in r["files"] for r in items),
              "xml": sum("article.xml" in r["files"] for r in items),
              "author_copies": sum("author-manuscript.pdf" in r["files"] for r in items),
              "author_links": sum(bool(r["author_version"].get("url")) for r in items),
              "archive_links": sum(bool(r["archive"].get("url")) for r in items),
              "archive_copies": sum("archive.xml" in r["files"] or "archive.pdf" in r["files"] for r in items),
              "readable": sum(readable_files(r["files"]) for r in items),
              "requests": sum(r["requests"] for r in items)}
    return {"schema_version": 1, "source_sha256": selection.source_sha256, "counts": counts,
            "platforms": platform_results(items),
            "with_pdf": selection.include_pdf, "check_arxiv": selection.check_arxiv,
            "check_archives": selection.check_archives,
            "provider": selection.provider, "stopped": stopped,
            "ai_status": "pending", "science_approval": "none", "human_review": None, "items": items + pending}


def run(selection: Selection, parent: Path, *, online: bool = False, exact: bool = False,
        cancelled: Event | None = None, progress: Callable[[str], None] | None = None) -> Result:
    if online is not True:
        raise ValueError("请先确认公开编号、接收平台和联网范围。")
    fresh, records = _read(selection.screen)
    current = fresh.select((c.number for c in selection.choices), include_pdf=selection.include_pdf,
                           provider=selection.provider, check_arxiv=selection.check_arxiv,
                           check_archives=selection.check_archives)
    if current != selection:
        raise ValueError(_CHANGED)
    target = Path(parent).absolute()
    _outside_search(target, fresh.screen)
    if any(_redirected(p) for p in (*target.parents, target)):
        raise ValueError("请使用不含符号链接或联接点的保存位置。")
    if exact:
        if target.exists():
            raise ValueError("请指定新的保存目录。")
        target.mkdir(parents=True, exist_ok=False)
        directory = target.resolve()
    else:
        directory = _destination(str(_output_parent(str(target))), "reading")
    stop = cancelled or Event()
    label = ""

    def on_transfer(message: str):
        if progress is not None:
            progress(f"{label} · {message}")

    client = ReadingClient(stop, progress=on_transfer if progress is not None else None)
    items = []
    for i, entry in enumerate(current.choices, 1):
        if stop.is_set():
            break
        label = f"第 {i} / {len(current.choices)} 篇，原候选 {entry.number}"
        if progress is not None:
            progress(f"正在查{label}。已核对的文件会单独保留。")
            if stop.is_set():
                break
        leaf = f"paper-{entry.number:04d}"
        result = retrieve(records[entry.number - 1], client, directory / leaf,
                          provider=current.provider, include_pdf=current.include_pdf, check_arxiv=current.check_arxiv,
                          check_archives=current.check_archives)
        items.append(_item(entry, directory, result, leaf))
        # Make a durable inventory even when a subsequent network or disk operation stops the batch.
        _atomic_write_text(directory / "summary.json", json.dumps(_summary(current, items, stop.is_set()),
                                                                    ensure_ascii=False, indent=2) + "\n")
    summary = _summary(current, items, stop.is_set())
    write_report(directory, summary)
    counts = summary["counts"]
    total, found, requests = counts["selected"], counts["matched"], counts["requests"]
    status = "已停止后续请求。" if summary["stopped"] else ""
    if counts["not_started"]:
        status += f"{counts['not_started']} 篇未开始，仍可从原清单选取。"
    status += f"已选 {total} 篇，取得出版版全文 {found} 篇。"
    if current.include_pdf:
        status += f"其中 {counts['pdf']} 篇有 PDF。"
    if counts["author_links"]:
        status += f"另有 {counts['author_links']} 条作者稿入口，其中 {counts['author_copies']} 份已另存。"
    if counts["archive_links"]:
        status += f"另有 {counts['archive_links']} 条存档入口，其中 {counts['archive_copies']} 篇有存档正文。"
    if counts["readable"] > found:
        status += f"合计 {counts['readable']} 篇可在本地阅读。"
    status += "请打开结果查看未取得的原因，全文仍需人工复核。"
    return Result(directory, directory / "index.html", status, found, total, requests, 0, found)
