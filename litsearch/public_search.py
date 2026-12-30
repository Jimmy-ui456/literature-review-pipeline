"""Explicit public keyword searches with local screening and bounded recovery."""
from __future__ import annotations

import hashlib
import time
import unicodedata
from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path
from threading import Event
from typing import TYPE_CHECKING
from urllib.parse import parse_qs, urlsplit

from . import cli, dblp_keyword, discovery, local_spellings
from .discovery_bridge import MAX_INPUT_BYTES, _redirected
from .jsonio import loads
from .keyword_gaps import broader_terms
from .library_actions import _destination, _output_parent
from .net import HttpClient, NetworkError, ServiceHealth
from .topics import keyword_topic

if TYPE_CHECKING:
    from .selected_checks import SelectedChecks
    from .verification import SnapshotScope

PAGE_SIZES = (20, 50)
MAX_PAGES = 3
MIN_INTERVAL = 1.0
_PROVIDERS = {"europepmc": "Europe PMC", "crossref": "Crossref", "openalex": "OpenAlex",
              "openaire": "OpenAIRE Graph", "doaj": "DOAJ", "dblp": "dblp"}


def _publisher_extra(source: str, url: str) -> bool:
    return source == "crossref" and parse_qs(urlsplit(url).query).get("filter", [""])[0].startswith("prefix:")


def _open_extra(source: str, url: str) -> bool:
    return (source == "europepmc" and
            discovery.epmc_open_query(parse_qs(urlsplit(url).query).get("query", [""])[0]))


@dataclass(frozen=True)
class _Page:
    url: str
    source: str
    term: str
    number: int

    @property
    def cursor(self) -> str:
        if self.source != "europepmc":
            return ""
        return parse_qs(urlsplit(self.url).query)["cursorMark"][0]


@dataclass(frozen=True)
class Search:
    terms: tuple[str, ...]
    sources: tuple[str, ...]
    journal_only: bool
    capture: Path | None = None
    failures: tuple[str, ...] = ()
    index_hash: str = ""
    page_size: int = PAGE_SIZES[0]
    history: tuple[_Page, ...] = ()
    more: tuple[_Page, ...] = ()
    crossref_window_from: int | None = None
    europepmc_open_extra: bool = False
    local_terms: tuple[str, ...] = ()
    failure_codes: tuple[str, ...] = ()
    paused_sources: tuple[tuple[str, int], ...] = ()
    crossref_publisher_extra: bool = False

    def __post_init__(self):
        if type(self.page_size) is not int or self.page_size not in PAGE_SIZES:
            raise ValueError("每个词在每个来源可取前 20 或 50 条。")
        if (type(self.europepmc_open_extra) is not bool or
                (self.europepmc_open_extra and "europepmc" not in self.sources)):
            raise ValueError("补查开放全文需要勾选 Europe PMC。")

        if (type(self.crossref_publisher_extra) is not bool or
                (self.crossref_publisher_extra and "crossref" not in self.sources)):
            raise ValueError("补查出版平台需要勾选 Crossref。")
        if "dblp" in self.sources and not all(dblp_keyword.supported(t) for t in self.terms):
            raise ValueError("dblp 仅支持文字和数字，词间用单个空格隔开。如需保留特殊符号，请取消勾选 dblp。")
        if "doaj" in self.sources and any(set(t.split("/")) & {".", ".."} for t in self.terms):
            raise ValueError("请从 DOAJ 检索词中去掉路径。")

    def plan(self) -> dict:
        per_term = len(self.sources) + int(self.europepmc_open_extra) + int(self.crossref_publisher_extra)
        return self._plan(len(self.terms) * per_term + len(self.history) + len(self.more))

    def previous_round(self) -> tuple[int, dict] | None:
        pages = self.history + self.more
        if not pages:
            return None
        latest = max(p.number for p in pages)
        previous = replace(self, history=tuple(p for p in pages if p.number < latest), more=(),
                           crossref_window_from=None if self.crossref_window_from == latest
                           else self.crossref_window_from)
        return latest, previous.plan()

    def _plan(self, n: int) -> dict:
        if n * self.page_size > 5000:
            raise ValueError("本次翻页会超过 5000 条的检索上限。请用较少的词、来源或每页 20 条重新检索。")
        bounds = discovery.Budgets(n, n, n * self.page_size, 0, self.page_size)
        return discovery.build_plan(keyword_topic(list(self.terms)), [], [], bounds,
                                    sources=list(self.sources), crossref_journal_only=self.journal_only,
                                    crossref_window_from=self.crossref_window_from,
                                    europepmc_open_extra=self.europepmc_open_extra,
                                    crossref_publisher_extra=self.crossref_publisher_extra,
                                    paused_sources=dict(self.paused_sources) or None)

    def routes(self) -> dict[str, tuple[str, str]]:
        routes = discovery.keyword_routes(self.terms, self.sources, self.page_size,
                                           journal_only=self.journal_only, open_extra=self.europepmc_open_extra,
                                           publisher_extra=self.crossref_publisher_extra)
        for page in self.history + self.more:
            routes[page.url] = (page.source, page.term)
        return routes

    def outgoing(self) -> dict[str, tuple[str, str]]:
        if self.more:
            return {p.url: (p.source, p.term) for p in self.more}
        return {url: pair for url, pair in self.routes().items()
                if self.capture is None or url in self.failures}

    def retry_options(self) -> tuple[RetryOption, ...]:
        if not self.capture or self.more:
            raise ValueError("请选择有失败项的检索结果。")
        calls = self.outgoing()
        codes = dict(zip(self.failures, self.failure_codes, strict=True))
        paused = {src: codes[url] for url, (src, _) in calls.items() if codes[url] in ("limited", "refused", "provider_paused")}
        pages = {p.url: p.number for p in self.history}
        options = []
        for n, (url, (source, term)) in enumerate(calls.items(), 1):
            label = _PROVIDERS[source] + (" 开放" if _open_extra(source, url) else "")
            if _publisher_extra(source, url):
                label += " 出版平台"
            code = paused.get(source, codes[url])
            options.append(RetryOption(n, label, term, pages.get(url, 1), _FAILURE_NAMES[code],
                                       source not in paused and code not in ("tls", "other", "provider_paused")))
        return tuple(options)

    def retry(self, numbers: tuple[int, ...]) -> RetrySelection:
        items = self.retry_options()
        if (not isinstance(numbers, tuple) or not numbers
                or any(type(n) is not int or not 1 <= n <= len(items) for n in numbers)
                or len(set(numbers)) != len(numbers)):
            raise ValueError("请从未完成项中选择补查内容。")
        return RetrySelection(self, tuple(sorted(numbers)))

    def preview(self) -> str:
        """Show exactly the normalized phrases each provider will receive."""
        return self._preview(self.outgoing())

    def _preview(self, calls: dict[str, tuple[str, str]]) -> str:
        groups = {}
        later = {p.url: p for p in self.history + self.more if p.url in calls}
        for url, (source, term) in calls.items():
            label = f"{_PROVIDERS[source]}  ·  {urlsplit(url).hostname}"
            if source == "crossref" and self.journal_only:
                label += "  ·  仅期刊文章"
            if _publisher_extra(source, url):
                label += "  ·  补查出版平台"
            if source == "openalex":
                label += "  ·  标为开放的文章与综述"
            if source == "openaire":
                label += "  ·  开放出版物"
            if source == "dblp":
                label += "  ·  计算机科学期刊与会议，按词前缀查询"
            if source == "doaj":
                label += "  ·  开放期刊题名和摘要"
            if _open_extra(source, url):
                label += "  ·  补查开放全文"
            if url in later and later[url].cursor:
                term += f"  ·  翻页码 {later[url].cursor}"
            groups.setdefault(label, []).append(term)
        action = "再查一页" if self.more else "仅补查失败项" if self.capture else "公开检索"
        unit = "每个词在每条检索途径" if self.europepmc_open_extra or self.crossref_publisher_extra else "每个词在每个来源"
        limits = f"{unit}最多取前 {self.page_size} 条。"
        if later:
            number = max(p.number for p in later.values())
            limits = f"仅查下列词的第 {number} 页，{unit}最多新增 {self.page_size} 条。"
            if any(p.cursor for p in later.values()):
                limits += "\nEurope PMC 会收到上次返回的翻页码。"
            if self.crossref_window_from and any(p.source == "crossref" for p in later.values()):
                limits += f"\nCrossref 从头取前 {number * self.page_size} 条，核对旧记录后只加入新增项。"
        parts = [f"{action}，最多发送 {len(calls)} 次请求。\n{limits}"]
        if self.more and self.paused_sources:
            names = "、".join(f"{_PROVIDERS[k]}（第 {n} 页）" for k, n in self.paused_sources)
            parts.append(f"暂停翻页的平台为 {names}。仅沿用已通过校验的页面，不向这些平台发请求。"
                         "传输失败可回原目录补查再续查。遇到总数变化、重页或旧记录变动，请单独重新检索该平台。")
        for label, terms in groups.items():
            parts.append(label + "\n" + "\n".join("  • " + term for term in terms))
        if any(_open_extra(source, url) for url, (source, _) in calls.items()):
            parts.append("补查按 Europe PMC 的开放全文标记筛选，结果会合并去重。是否能读到正文还需另行核对。")
        if any(_publisher_extra(source, url) for url, (source, _) in calls.items()):
            sites = "PLOS、Frontiers、eLife、SciELO Brasil、JOSS" + ("" if self.journal_only else "、ACL")
            parts.append(f"补查向 Crossref 查询 {sites} 等对应的 DOI 前缀。只取题录，阅读时另核对许可和文件。")
        if any(source == "openalex" for source, _ in calls.values()):
            parts.append("OpenAlex 按题名和摘要查带 DOI 的开放题录，使用共享的免费额度，不发送密钥。"
                         "开放标记可能来自其他版本，尚未核对全文。")
        if any(source == "openaire" for source, _ in calls.values()):
            parts.append("OpenAIRE Graph（CC BY）使用共享免费额度。只保留有明确 DOI 和开放同行评议期刊版本的题录，"
                         "多版本冲突将单列，仍需另行核对全文。")
        if any(source == "dblp" for source, _ in calls.values()):
            parts.append("dblp 只用题名做本地筛选，不获取摘要或全文。请求附公开应用标识 " + dblp_keyword.APP + "。")
        if any(source == "doaj" for source, _ in calls.values()):
            parts.append("DOAJ 查询开放期刊的题名与摘要，不打开返回的文章链接。缺少 DOI 的记录另列。")
        if self.local_terms:
            parts.append("这些写法只在本机补筛，不发送给检索服务。\n" + "、".join(self.local_terms))
        if broader_terms(self.terms):
            parts.append("同时使用了带限定词的名称和宽泛词。只命中宽泛词的候选会单列，请回查完整名称。")
        parts.append("请只填写可公开的词。\n不会上传文献库或 PDF，也不会下载全文。")
        return "\n\n".join(parts)


_FAILURE_NAMES = {
    "provider_paused": "该平台曾暂停", "limited": "该平台曾限流", "refused": "该平台曾拒绝访问", "timeout": "上次超时",
    "service": "服务暂不可用", "dns": "域名解析失败", "connection": "连接失败",
    "tls": "安全连接失败", "incomplete_response": "响应不完整", "not_sent": "未发送或中断",
    "other": "请求失败",
}


@dataclass(frozen=True)
class RetryOption:
    number: int
    provider: str
    term: str
    page: int
    reason: str
    suggested: bool


@dataclass(frozen=True)
class RetrySelection:
    search: Search
    numbers: tuple[int, ...]

    def outgoing(self) -> dict[str, tuple[str, str]]:
        return {url: pair for n, (url, pair) in enumerate(self.search.outgoing().items(), 1) if n in self.numbers}

    def preview(self) -> str:
        calls = self.outgoing()
        held = len(self.search.failures) - len(calls)
        note = f"另外 {held} 项本次不发送，仍可稍后补查。\n" if held else ""
        if any(not opt.suggested for opt in self.search.retry_options() if opt.number in self.numbers):
            note += "所选项包含需要先确认服务已恢复或允许访问的来源。\n"
        return note + "每项只试一次，单次连接或读取超时放宽到 45 秒。\n\n" + self.search._preview(calls)


def prepare(text: str, *, europepmc: bool = True, crossref: bool = True, openalex: bool = False,
            openaire: bool = False, doaj: bool = False, dblp: bool = False, journal_only: bool = False,
            page_size: int = PAGE_SIZES[0], europepmc_open_extra: bool = False,
            crossref_publisher_extra: bool = False) -> Search:
    if any(type(flag) is not bool for flag in (europepmc, crossref, openalex, openaire, doaj, dblp,
                                               journal_only, europepmc_open_extra, crossref_publisher_extra)):
        raise ValueError("请重新选择检索来源。")
    if not europepmc and not crossref and not openalex and not openaire and not doaj and not dblp:
        raise ValueError("请至少选择一个来源。")
    if journal_only and not crossref:
        raise ValueError("仅期刊选项需要勾选 Crossref。")
    lines = [s.strip() for s in text.split("\n") if s.strip()]
    if not 1 <= len(lines) <= 6:
        raise ValueError("请填写 1 至 6 个可公开的关键词或短语，每行一个。")
    if any("@" in t or t.startswith(("/", "~")) or any(unicodedata.category(c)[0] == "C" for c in t)
           for t in lines):
        raise ValueError("请去掉邮箱、文件路径和隐藏字符，只保留可公开的关键词。")
    try:
        terms = keyword_topic(lines).products
        keyword_topic(list(terms))  # Check the length again after Unicode case folding.
    except ValueError as exc:
        raise ValueError("每行最多 120 个字符。请去掉网址、路径、引号、通配符和检索语法。") from exc
    sources = tuple(s for s, chosen in (("europepmc", europepmc), ("crossref", crossref),
                                        ("openalex", openalex), ("openaire", openaire), ("doaj", doaj),
                                        ("dblp", dblp)) if chosen)
    return Search(terms, sources, journal_only, page_size=page_size, europepmc_open_extra=europepmc_open_extra,
                  crossref_publisher_extra=crossref_publisher_extra)


def _page(url: str, route: dict) -> _Page:
    term = route["query"]
    if route["provider"] == "europepmc":
        term = discovery.epmc_term(term)
    page = _Page(url, route["provider"], term, route["page"])
    if page.source == "europepmc" and not discovery.valid_public_cursor(page.cursor):
        raise ValueError("invalid continuation cursor")
    return page


@dataclass(frozen=True)
class Supplement:
    previous: Search
    fresh: Search

    @property
    def combine(self) -> bool:
        return not self.previous.history and len(self.previous.terms) + len(self.fresh.terms) <= 6

    def preview(self) -> str:
        if self.combine:
            note = "只发送下面的新词。原词的第一页取自本机，失败项不重发。新旧结果将在新文件夹合并去重。"
        else:
            note = "原检索已翻页，或合并后超过 6 个词。只查下面的新词并单独保存，不合并原清单。"
        return note + "\n\n" + self.fresh.preview()


@dataclass(frozen=True)
class SourceExpansion:
    previous: Search
    combined: Search

    def outgoing(self) -> dict[str, tuple[str, str]]:
        old = self.previous.routes()
        return {k: v for k, v in self.combined.routes().items() if k not in old}

    def preview(self) -> str:
        note = ("本次只补查下列途径。沿用原来公开检索的关键词和条数，在新文件夹合并去重。"
                "原请求使用本机记录，失败项不重发。")
        return note + "\n\n" + self.combined._preview(self.outgoing())


_OPEN_EXTRA = "europepmc_open"
_PUBLISHER_EXTRA = "crossref_publishers"


@dataclass(frozen=True)
class SourceChoices:
    previous: Search

    @property
    def available(self) -> dict[str, str]:
        choices = {k: v for k, v in _PROVIDERS.items() if k not in self.previous.sources}
        if not all(dblp_keyword.supported(t) for t in self.previous.terms):
            choices.pop("dblp", None)
        if not self.previous.europepmc_open_extra:
            choices[_OPEN_EXTRA] = "Europe PMC 另查开放全文（只取题录）"
        if not self.previous.crossref_publisher_extra:
            choices[_PUBLISHER_EXTRA] = "Crossref 补查出版平台（只取题录）"
        return choices

    def select(self, keys: tuple[str, ...], *, journal_only: bool = False) -> SourceExpansion:
        if (type(journal_only) is not bool or not isinstance(keys, tuple) or not keys
                or any(not isinstance(k, str) or k not in self.available for k in keys)
                or len(set(keys)) != len(keys) or (journal_only and "crossref" not in keys)):
            raise ValueError("请从原检索未使用的途径中选择。")
        prior = self.previous
        sources = tuple(k for k in _PROVIDERS if k in prior.sources or k in keys)
        if _OPEN_EXTRA in keys and "europepmc" not in sources:
            raise ValueError("补查开放全文需要先选择 Europe PMC。")
        if _PUBLISHER_EXTRA in keys and "crossref" not in sources:
            raise ValueError("补查出版平台需要先选择 Crossref。")
        combined = Search(prior.terms, sources, prior.journal_only or journal_only, page_size=prior.page_size,
                          europepmc_open_extra=prior.europepmc_open_extra or _OPEN_EXTRA in keys,
                          crossref_publisher_extra=prior.crossref_publisher_extra or _PUBLISHER_EXTRA in keys)
        return SourceExpansion(prior, combined)


def extra_sources(folder: Path) -> SourceChoices:
    query = from_folder(folder)
    if query.history or query.more:
        raise ValueError("这次检索已经翻页。请选择最初的第一页结果文件夹补查来源。")
    choices = SourceChoices(query)
    if not choices.available:
        raise ValueError("已查过所有可选途径。可补查失败项，或选择再查一页。")
    return choices


def _source_replay(request: SourceExpansion, parent: Path) -> discovery.Discovery:
    prior, combined = request.previous, request.combined
    if not prior.capture or _output_parent(str(parent)).resolve().is_relative_to(prior.capture.parent.resolve()):
        raise ValueError("请在原检索目录之外选择保存位置。")
    choices = extra_sources(prior.capture)
    added = tuple(k for k in combined.sources if k not in prior.sources)
    if not prior.europepmc_open_extra and combined.europepmc_open_extra:
        added += (_OPEN_EXTRA,)
    if not prior.crossref_publisher_extra and combined.crossref_publisher_extra:
        added += (_PUBLISHER_EXTRA,)
    if choices.select(added, journal_only="crossref" in added and combined.journal_only) != request:
        raise ValueError("检索来源或原始内容有变化，请重新核对。")
    inspected = inspect_capture(prior.capture, advancing=True)
    if inspected.search != prior:
        raise ValueError("检索来源或原始内容有变化，请重新核对。")
    assert inspected.checked is not None
    return inspected.checked[0]


@dataclass(frozen=True)
class SpellingSelection:
    search: Search
    additions: tuple[str, ...]


@dataclass(frozen=True)
class Spellings:
    search: Search
    choices: tuple[local_spellings.Option, ...]

    def select(self, additions: tuple[str, ...], *, new_search: bool = False) -> SpellingSelection | Search:
        if (type(new_search) is not bool or not isinstance(additions, tuple)
                or not 1 <= len(additions) <= local_spellings.MAX_ADDITIONS
                or any(not isinstance(t, str) or t not in {c.term for c in self.choices} for t in additions)
                or len(set(additions)) != len(additions)):
            raise ValueError("请从观察到的其他写法中选择 1 至 6 个不同的词。")
        if new_search:
            sources = self.search.sources
            return prepare("\n".join(additions), europepmc="europepmc" in sources, crossref="crossref" in sources,
                           openalex="openalex" in sources, openaire="openaire" in sources, doaj="doaj" in sources,
                           dblp="dblp" in sources,
                           journal_only=self.search.journal_only,
                           crossref_publisher_extra=self.search.crossref_publisher_extra,
                           europepmc_open_extra=self.search.europepmc_open_extra, page_size=self.search.page_size)
        additions = tuple(t for t in additions if t not in self.search.local_terms)
        if not additions:
            raise ValueError("这些写法已在本机补筛。可改选其他写法，或单独确认联网。")
        if len(self.search.local_terms) + len(additions) > local_spellings.MAX_ADDITIONS:
            raise ValueError("本机补筛累计最多 6 项。请减少选择，或从原始检索开始新一轮。")
        local_spellings.expand(keyword_topic(list(self.search.terms)), self.search.local_terms + additions)
        return SpellingSelection(self.search, additions)

    def supplement(self, terms: tuple[str, ...]) -> Supplement:
        return Supplement(self.search, self.select(terms, new_search=True))


def spellings(folder: Path) -> Spellings:
    """Reconstruct the discarded rows from captured responses, never from an editable suggestions CSV."""
    return _review_forms(folder)[0]


def _review_forms(folder: Path) -> tuple[Spellings, discovery.Discovery]:
    from .core import merge_records
    from .discovery_bridge import replay_records
    from .models import SOURCE_QUARANTINE

    inspected = inspect_capture(folder)
    search = inspected.search
    try:
        runner, report = inspected.replay()
        raw = replay_records(report)
        del inspected, report
        original = keyword_topic(list(search.terms))
        merged = merge_records((r for r in raw if SOURCE_QUARANTINE not in r.processing_warnings),
                               original, shared_titles={})
    except (OSError, ValueError, TypeError, KeyError, RecursionError) as exc:
        raise ValueError("无法在本机复原初筛，请确认原检索结果完整。") from exc
    choices = local_spellings.options(original, (), merged)
    if not choices:
        raise ValueError("没有找到可以补筛的其他写法。未去掉限定词，也没有联网。")
    return Spellings(search, choices), runner


def _saved_screen(directory: Path, query: Search) -> tuple[tuple[str, ...], str | None]:
    """Read local spellings and an optional report digest, never a remote plan."""
    screen = directory.parent / "screen"
    index = screen / "run_manifest.json"
    marker = screen / "spelling_changes.csv"
    if _redirected(screen) or _redirected(index) or _redirected(marker):
        raise ValueError("补筛文件路径异常。")
    # A plain capture can be replayed without a working overview or screen manifest.
    if not marker.exists():
        if not index.is_file():
            return (), None
        try:
            hint = discovery._read_json(index)
        except (OSError, ValueError, RecursionError):
            return (), None
        if isinstance(hint, dict) and "local_spelling" in hint:
            raise ValueError("本机补筛变化表缺失，请使用完整的原目录。")
        saved_input = hint.get("input") if isinstance(hint, dict) else None
        if not isinstance(saved_input, dict) or "sha256" not in saved_input:
            return (), None
        digest = saved_input["sha256"]
        # A malformed fingerprint cannot match. Do not keep an unbounded manifest value alive.
        return (), digest if isinstance(digest, str) and len(digest) == 64 else ""
    manifest = discovery._read_json(index)
    source = directory / "discovery.json"
    if (not marker.is_file() or _redirected(source) or not isinstance(manifest, dict)
            or not isinstance(manifest.get("input"), dict) or "local_spelling" not in manifest
            or manifest["input"].get("sha256") != hashlib.sha256(
                discovery._read_bytes(source, MAX_INPUT_BYTES)).hexdigest()):
        raise ValueError("补筛记录和检索快照不符。")
    data = manifest["local_spelling"]
    original = keyword_topic(list(query.terms))
    if (not isinstance(data, dict) or data.get("scope") != "local_spelling"
            or data.get("original_terms") != list(query.terms) or data.get("original_topic_hash") != original.fingerprint
            or not isinstance(data.get("added_terms"), list)):
        raise ValueError("补筛词和原检索不一致。")
    terms = tuple(data["added_terms"])
    topic = local_spellings.expand(original, terms)
    if manifest.get("topic_hash") != topic.fingerprint:
        raise ValueError("本机补筛词已经改变。")
    return terms, manifest["input"]["sha256"]


@dataclass(frozen=True)
class _Inspection:
    search: Search
    checked: tuple[discovery.Discovery, dict] | None
    screen_digest: str | None

    def replay(self) -> tuple[discovery.Discovery, dict]:
        """Reuse pagination work within this read only. Still check all input files."""
        search = self.search
        plan = search.plan()
        if self.checked is not None:
            discovery._response_index(search.capture, plan, expected_index_hash=search.index_hash)
            return self.checked
        runner = discovery.Discovery(plan, None, replay_dir=search.capture, preserve_failures=True,
                                     expected_index_hash=search.index_hash)
        return runner, runner.run()


def inspect_capture(folder: Path, *, advancing: bool = False) -> _Inspection:
    """Rebuild later pages from prior responses, without trusting a stored URL or report."""
    root = Path(folder).absolute()
    if root.name == "screen" and not (root / "capture").is_dir() and (root.parent / "capture").is_dir():
        if _redirected(root) or not root.is_dir():
            raise ValueError("请选择原始公开检索文件夹。")
        root = root.parent
    directory = root if root.name == "capture" else root / "capture"
    try:
        if any(_redirected(p) for p in (*directory.parents, directory,
                                       directory / "plan.json", directory / "responses.json")):
            raise ValueError
        plan = discovery.validate_plan(discovery._read_json(directory / "plan.json"))
        terms = plan["topic"]["terms"]
        query = prepare("\n".join(terms), europepmc="europepmc" in plan["sources"],
                        crossref="crossref" in plan["sources"], journal_only="crossref_filter" in plan,
                        openalex="openalex" in plan["sources"], openaire="openaire" in plan["sources"],
                        doaj="doaj" in plan["sources"], dblp="dblp" in plan["sources"],
                        europepmc_open_extra="europepmc_open_extra" in plan,
                        crossref_publisher_extra="crossref_publisher_extra" in plan,
                        page_size=plan["budgets"]["page_size"])
        raw = discovery._read_bytes(directory / "responses.json", discovery.MAX_JSON)
        rows = loads(raw)
        index_hash = hashlib.sha256(raw).hexdigest()
        initial = list(query.routes())
        pauses = plan.get("paused_sources", {})
        query = replace(query, crossref_window_from=plan.get("crossref_window_from"),
                        paused_sources=tuple(sorted(pauses.items())))
        if (not isinstance(rows, list) or not len(initial) <= len(rows) <= MAX_PAGES * len(initial)
                or plan != query._plan(len(rows)) or [r["url"] for r in rows[:len(initial)]] != initial):
            raise ValueError
        failed, codes = [], []
        for n, row in enumerate(rows, 1):
            url = row["url"]
            if type(row["request_id"]) is not int or row["request_id"] != n:
                raise ValueError
            if row["status"] in ("failed", "interrupted"):
                failed.append(url)
                codes.append(discovery.failure_hint(row))
            elif row["status"] == "received":
                if (row["file"] != f"response_{n:04d}.json" or _redirected(directory / row["file"])
                        or type(row["bytes"]) is not int or not isinstance(row["sha256"], str)):
                    raise ValueError
            elif row["status"] != "unavailable":
                raise ValueError
        checked = None
        history = ()
        if advancing or len(rows) > len(initial):
            previous = discovery.Discovery(plan, None, replay_dir=directory, preserve_failures=True,
                                           expected_index_hash=index_hash)
            checked = previous, previous.run()
            for entry, regenerated in zip(rows, previous.requests, strict=True):
                if (entry["url"] != regenerated["url"] or entry["route"] != regenerated["route"]
                        or type(entry["route"]["page"]) is not int):
                    raise ValueError
                if entry["status"] == "received" and any(
                        entry[k] != regenerated.get(k) for k in ("file", "sha256", "bytes")):
                    raise ValueError
            depth = max(r["page_attempts"] for r in previous.coverage)
            # Stopping mid-round could make a retry silently send another page.
            if depth > MAX_PAGES or any(r["page_attempts"] != pauses.get(r["route"]["provider"], depth)
                                        and r["status"] not in ("zero_hit", "api_reported_end") for r in previous.coverage):
                raise ValueError
            history = tuple(_page(row["url"], row["route"]) for row in previous.requests[len(initial):])
        if pauses and (not history or max(pauses.values()) >= max(p.number for p in history)):
            raise ValueError
        if query.crossref_window_from and not any(
                p.source == "crossref" and p.number == query.crossref_window_from for p in history):
            raise ValueError
        local_terms, digest = _saved_screen(directory, query)
        search = replace(query, capture=directory, failures=tuple(failed), failure_codes=tuple(codes), history=history,
                         index_hash=index_hash, local_terms=local_terms)
        return _Inspection(search, checked, digest)
    except (OSError, ValueError, TypeError, AttributeError, KeyError, IndexError, RecursionError) as exc:
        raise ValueError("请选择公开检索生成的完整结果文件夹，或其中的 capture 文件夹。") from exc


def from_folder(folder: Path) -> Search:
    return inspect_capture(folder).search


def _advance(folder: Path, *, keep_failures: bool = False) -> tuple[Search, discovery.Discovery]:
    inspected = inspect_capture(folder, advancing=True)
    query = inspected.search
    assert inspected.checked is not None
    previous = inspected.checked[0]
    if query.failures and not keep_failures:
        raise ValueError("请先补查失败项，再从补查结果继续。")
    if previous.errors and not keep_failures:
        raise ValueError("上次有异常响应，请核对来源后重新检索。")
    if any(p.number >= MAX_PAGES for p in query.history):
        raise ValueError(f"每个词在每个来源最多查 {MAX_PAGES} 页。请按需细化检索词。")
    try:
        urls = previous.next_keyword_urls(keep_failures=keep_failures)
        more = tuple(_page(url, route) for url, route in urls.items())
    except ValueError as exc:
        raise ValueError("上次的翻页信息异常，请重新检索。") from exc
    pauses = tuple(sorted(previous.continuation_pauses().items()))
    if not more:
        if pauses:
            raise ValueError("其他来源没有可查的下一页。请回原目录补查传输失败项，分页有变化的来源请重新检索。")
        raise ValueError("所有来源都已返回末页，没有可查询的下一页。")
    window = query.crossref_window_from or next((p.number for p in more if p.source == "crossref"), None)
    current = replace(query, more=more, crossref_window_from=window, paused_sources=pauses)
    current.plan()  # Check the cumulative budget before offering to send the next round.
    return current, previous


def next_page(folder: Path, *, keep_failures: bool = False) -> Search:
    """Preview a new round. Optionally leave failed providers at their current page."""
    if type(keep_failures) is not bool:
        raise ValueError("请重新确认续查范围。")
    return _advance(folder, keep_failures=keep_failures)[0]


class ConfirmedClient:
    """One serial attempt per approved endpoint, shared by search and selected checks."""
    def __init__(self, routes: dict[str, tuple[str, str]], cancelled: Event, progress: Callable[[str], None],
                 *, retry: bool = False):
        self.timeout = 45 if retry else 20
        self.remaining = dict(routes)
        self.total = len(self.remaining)
        self.attempts = 0
        self._health = ServiceHealth()
        self.paused = self._health.paused
        self.cancelled, self.progress = cancelled, progress
        self.client = HttpClient(email="", retries=0, allow_redirects=False)
        self.next_at = 0.0

    def _send(self, action: str, send: Callable, url: str, **kwargs):
        if url not in self.remaining:
            raise discovery.RequestNotSent("outside_selection")
        source, term = self.remaining.pop(url)
        if source in self.paused:
            raise discovery.RequestNotSent("provider_paused")
        if self.cancelled.wait(max(0.0, self.next_at - time.monotonic())):
            raise discovery.RequestNotSent("cancelled")
        if _open_extra(source, url):
            term += "  ·  补查开放全文"
        if _publisher_extra(source, url):
            term += "  ·  补查出版平台"
        self.progress(f"正在{action} {self.attempts + 1}/{self.total}  ·  {_PROVIDERS[source]}  ·  {term}")
        if self.cancelled.is_set():
            raise discovery.RequestNotSent("cancelled")
        self.next_at = time.monotonic() + MIN_INTERVAL
        self.attempts += 1
        return send(url, timeout=self.timeout, **kwargs)

    def request(self, url: str, **kwargs):
        return self._send("检索", self.client.request, url, **kwargs)

    def get_json(self, url: str) -> dict:
        # Discovery tracks its own HTTP requests. Selected checks use this
        # separate JSON path, without going through Discovery.
        service = self.remaining.get(url, ("", ""))[0]
        try:
            result = self._send("核验", self.client.get_json, url)
        except discovery.RequestNotSent as exc:
            raise NetworkError("未发送该请求", category=str(exc)) from exc
        except NetworkError as exc:
            self._health.observe(service, exc)
            raise
        self._health.observe(service)
        return result


@dataclass(frozen=True)
class Result:
    directory: Path
    report: Path
    message: str
    checked: int
    total: int
    network: int
    retryable: int
    retained: int


def _summary(report: dict, counts: dict, online: bool, stopped: bool) -> tuple[str, int, int]:
    routes = report["coverage"]
    checked = sum(row["pages_validated"] >= 1 and row["status"] not in ("failed", "partial") for row in routes)
    retryable = sum(r.get("recovery") == "retry_failed" for r in routes)
    label = "已停止后续请求" if stopped and retryable else "公开检索" if online else "离线重放"
    parts = [f"{label}已完成 {checked}/{len(routes)} 项。"]
    if not checked and not report["counts"]["observations"]:
        parts.append("不能判断是否有相关文献。")
    elif not report["counts"]["observations"]:
        parts.append("有效途径返回零条。")
    else:
        parts.append(f"导入 {counts['raw']} 条，去重后 {counts['deduplicated']} 条，待复核 {counts['retained']} 条。")
        skipped = report["counts"]["observations"] - counts["raw"]
        if skipped > 0:
            parts.append(f"另有 {skipped} 条未导入，请查原因。")
    codes = {e.get("http_status") for e in report["errors"]}
    failures = {e.get("failure_category") for e in report["errors"]}
    if 429 in codes:
        parts.append("服务限流，已暂停该来源，请稍后再试。")
    elif codes.intersection({401, 403}):
        parts.append("服务拒绝访问，已暂停该来源。")
    elif "provider_paused" in failures:
        parts.append("平台要求访问验证，已暂停该来源。")
    elif "timeout" in failures:
        parts.append("部分请求超时。")
    elif "dns" in failures:
        parts.append("域名解析失败，请检查网络。")
    elif "tls" in failures:
        parts.append("安全连接失败，请核对本机时间和证书。")
    if (not codes.intersection({401, 403, 429}) and "provider_paused" not in failures
            and any(e.get("reason") == "provider_paused" for e in report["errors"])):
        parts.append("同一来源连续三次连接或传输失败，已暂停该来源。")
    if retryable:
        parts.append(f"可补查 {retryable} 项。")
    if any(r.get("recovery") == "new_search" for r in routes):
        parts.append("有响应内容异常，请核对来源后重新检索。")
    if any(r.get("recovery") in ("check_snapshot", "check_local") for r in routes):
        parts.append("请检查本地文件是否完整，以及保存位置和可用空间。")
    if trial := counts.get("local_spelling"):
        parts.append(f"本机补筛新增 {trial['gained']} 条，移出 {trial['lost']} 条。")
    if options := counts.get("keyword_gaps", {}).get("spelling_examples"):
        parts.append("可用“补筛写法”查看 " + "、".join(options[:2])[:68] + "。")
    return "".join(parts), checked, retryable


@dataclass(frozen=True)
class LocalReplay:
    """A local folder picked for offline use without a separate preview."""
    folder: Path


@dataclass(frozen=True)
class SnapshotReplay(LocalReplay):
    """Limit verification to snapshots in a second user-selected directory."""
    verification_run: Path


def run(query: Search | SpellingSelection | Supplement | SourceExpansion | RetrySelection | LocalReplay,
        parent: Path, *,
        online: bool = False, cancelled: Event | None = None,
        progress: Callable[[str], None] = lambda _: None) -> Result:
    """Recheck consent scope and input integrity before creating a result directory."""
    scope = None
    from_local_folder = isinstance(query, LocalReplay)
    if from_local_folder:
        if online is not False:
            raise ValueError("本地重放只能离线使用。")
        if isinstance(query, SnapshotReplay):
            from .selected_checks import snapshot_scope
            scope = snapshot_scope(query.verification_run)
        query = from_folder(query.folder)
    additions = ()
    supplement = None
    retained_local = ()
    consent = query
    source_baseline = None
    retry_only = None
    if isinstance(query, RetrySelection):
        if online is not True or query.search.retry(query.numbers) != query:
            raise ValueError("请选择要补查的失败项并确认联网。")
        retry_only = frozenset(query.outgoing())
        query = query.search
    if isinstance(query, SourceExpansion):
        if online is not True:
            raise ValueError("补查来源需要先核对发送内容并确认联网。")
        supplement = _source_replay(query, parent)
        source_baseline = query.previous.plan()
        retained_local = query.previous.local_terms
        query = query.combined
    if isinstance(query, Supplement):
        if online is not True or not query.previous.capture or query.previous.more:
            raise ValueError("补查写法需要先核对发送内容并确认联网。")
        options, earlier = _review_forms(query.previous.capture)
        if options.supplement(query.fresh.terms) != query:
            raise ValueError("补查内容有变化，请重新核对。")
        if _output_parent(str(parent)).resolve().is_relative_to(query.previous.capture.parent.resolve()):
            raise ValueError("请在原检索目录之外选择保存位置。")
        consent = query.fresh
        if query.combine:
            supplement = earlier
            retained_local = tuple(t for t in query.previous.local_terms if t not in query.fresh.terms)
            query = replace(query.fresh, terms=query.previous.terms + query.fresh.terms)
        else:
            query = query.fresh
    if isinstance(query, SpellingSelection):
        request = query
        query, additions = request.search, request.additions
        if (online is not False or not query.capture or query.more
                or spellings(query.capture).select(additions) != request):
            raise ValueError("补筛仅能在本机使用。请核对原目录和选择。")
    if type(online) is not bool or (not online and (query.capture is None or query.more)):
        raise ValueError("新检索需要先核对发送内容并确认联网。")
    if online and not query.outgoing():
        raise ValueError("没有可补查的失败请求。内容异常的响应需要重新检索。")
    target = _output_parent(str(parent)).resolve()
    if scope is not None and target.is_relative_to(scope.directory.parent.resolve()):
        raise ValueError("请在原核验目录之外选择保存位置。")
    previous = None
    if query.capture is None:
        canonical = prepare("\n".join(query.terms), europepmc="europepmc" in query.sources,
                            crossref="crossref" in query.sources, journal_only=query.journal_only,
                            openalex="openalex" in query.sources, openaire="openaire" in query.sources,
                            doaj="doaj" in query.sources, dblp="dblp" in query.sources,
                            europepmc_open_extra=query.europepmc_open_extra,
                            crossref_publisher_extra=query.crossref_publisher_extra,
                            page_size=query.page_size)
    else:
        if query.more:
            canonical, previous = _advance(query.capture, keep_failures=bool(query.paused_sources))
        else:
            # Only folder requests were just built here. Recheck every caller-supplied preview.
            canonical = query if from_local_folder else from_folder(query.capture)
        if target.is_relative_to(query.capture.parent.resolve()):
            raise ValueError("请在原检索目录之外选择保存位置。")
    if canonical != query:
        raise ValueError("检索内容有变化，请重新核对。")
    plan = query.plan()
    # The preflight and the runner must read the same reviewed index, even if
    # an entire set of otherwise valid responses is replaced between them.
    expected_index_hash = None
    if query.capture and previous is None:
        expected_index_hash = query.index_hash
        try:
            discovery._response_index(query.capture, plan, expected_index_hash=expected_index_hash)
        except (OSError, ValueError, TypeError, KeyError) as exc:
            raise ValueError("上次检索的原始响应缺失或已改变，请核对原目录。") from exc
    stop = cancelled or Event()
    client = ConfirmedClient(consent.outgoing(), stop, progress, retry=retry_only is not None) if online else None
    action = "rescreen" if additions else "extend" if query.more else "search" if not query.capture else "retry" if online else "replay"
    directory = _destination(str(target), "supplement" if supplement else action)
    capture, screen = directory / "capture", directory / "screen"
    usage = {}
    report = discovery.execute(plan, capture, online=online, client=client, request_usage=usage,
                               replay_dir=query.capture if not online else None, preserve_failures=not online,
                               retry_failed_dir=query.capture if online and not query.more else None, extend=previous,
                               supplement=supplement, retry_only=retry_only, expected_index_hash=expected_index_hash)
    progress("正在本机去重、初筛并整理待复核清单…")
    counts = _screen(directory, previous_round=query.previous_round(), source_baseline=source_baseline,
                     local_terms=query.local_terms + additions + retained_local, snapshot_scope=scope)
    message, checked, retryable = _summary(report, counts, online, stop.is_set())
    if scope is not None:
        stats = counts["metadata_cache"]
        message += (f"本地核验快照命中 {stats['disk_hits']} 次，候选中 {counts['identity_verified']} 条书目通过，"
                    f"{counts['identity_conflicts']} 条书目信息冲突。引用前请联网复查撤稿和更正。")
    if source_baseline:
        delta = counts["source_changes"]["counts"]
        message = (f"复用 {usage['snapshot']} 份响应，加查来源联网 {usage['network']} 次。"
                   f"新增 {delta['仅第二轮']} 条，移出 {delta['仅第一轮']} 条，另有 {delta['需核对编号']} 条待核对编号。" + message)
    elif supplement:
        message = f"原词复用 {usage['snapshot']} 份响应，新词联网 {usage['network']} 次。合并后" + message
    return Result(directory, screen / counts["overview_file"], message, checked,
                  len(report["coverage"]), usage["network"], retryable, counts["retained"])


def _screen(directory: Path, selection: SelectedChecks | None = None, *,
            previous_round: tuple[int, dict] | None = None, local_terms: tuple[str, ...] = (),
            source_baseline: dict | None = None, snapshot_scope: SnapshotScope | None = None) -> dict:
    capture, screen = directory / "capture", directory / "screen"
    cache = snapshot_scope.directory if snapshot_scope is not None else directory / "cache"
    parser = cli.build_parser()
    bound = selection.local_pdf if selection is not None else None
    pdf_dir = bound.root if bound is not None else directory / "pdfs"
    options = [
        f"--from-discovery={capture}", f"--out-dir={screen}", f"--pdf-dir={pdf_dir}",
        f"--cache-dir={cache}", "--skip-download",
        "--email", "", "--ncbi-api-key", "", "--openalex-api-key", "",
    ]
    if bound is None:
        options.append("--skip-pdf-extraction")
    if selection is not None:
        options.extend(["--network-retries", "0", "--verification-workers", "1"])
        if snapshot_scope is None:
            options.extend(["--verify-online", "--refresh-verification"])
    args = parser.parse_args(options)
    cli._validate_args(parser, args)
    return cli.run(args, selection=selection, previous_round=previous_round, local_terms=local_terms,
                   source_baseline=source_baseline, snapshot_scope=snapshot_scope)
