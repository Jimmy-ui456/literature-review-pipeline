"""Attribute retained publications to observed keyword routes without changing screening."""
from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass, field
from pathlib import Path

from .article_ids import valid_arxiv_id
from .core import keyword_hits, norm_doi, record_fingerprint, screening_abstract, title_key, title_notice
from .discovery import _count_term_match, _empty_term_matches, epmc_open_query, epmc_term
from .models import Record
from .outputs import _write_csv
from .review_queue import _SOURCE_GROUPS, publication_group


_PROVIDERS = {"europepmc": "Europe PMC", "crossref": "Crossref", "openalex": "OpenAlex · 开放题录",
              "openaire": "OpenAIRE Graph · 开放题录", "doaj": "DOAJ · 开放期刊",
              "dblp": "dblp · 计算机科学"}
_STATES = {"unattempted": "未查询", "zero_hit": "返回零条", "failed": "查询失败",
           "api_reported_end": "接口报告已到末页", "partial": "部分返回",
           "budget_truncated": "预算截断", "unknown": "覆盖信息待核"}
_RECOVERY = {
    "retry_failed": ("可补查失败请求", "检查网络和服务状态，恢复后可用 --online --retry-failed 补查原目录。"),
    "new_search": ("需要重新检索", "已保存的响应未通过检查，补查会复用同一份内容。核对来源后在新目录重新检索。"),
    "check_snapshot": ("缺少快照", "缺少对应响应。核对原检索目录和请求记录，必要时在新目录重新检索。"),
    "check_local": ("需检查本地文件", "响应读取或保存失败。检查文件、可用空间和写入权限，再核对响应大小。"),
}
_PAGE_ISSUES = {
    "prior_changed": "旧记录内容变化",
    "prior_missing": "缺少旧记录",
    "repeated_id": "编号重复",
    "total_changed": "分页总数变化",
}
_HEADERS = ["关键词", "来源", "状态", "接口返回条数", "已检查条数", "题名或摘要含词", "未附摘要",
            "可导入条数", "去重后篇数", "保留候选", "仅此途径保留", "下一步建议",
            "期刊组候选", "仅此途径的期刊组候选"]


@dataclass(frozen=True)
class _Key:
    provider: str
    query: str
    publisher_extra: bool = False
    batch: int = 0

    @property
    def open_extra(self) -> bool:
        return self.provider == "europepmc" and epmc_open_query(self.query)


def route_label(provider: str, *, batch: int = 0, open_extra: bool = False, publisher_extra: bool = False) -> str:
    prefix = f"第 {batch} 批 · " if type(batch) is int and batch > 0 else ""
    suffix = " · 补查开放全文" if open_extra else " · 补查出版平台" if publisher_extra else ""
    return prefix + _PROVIDERS[provider] + suffix


def _label(key: _Key) -> str:
    return route_label(key.provider, batch=key.batch, open_extra=key.open_extra, publisher_extra=key.publisher_extra)


def _key(row: dict) -> _Key | None:
    route, batch = row.get("route"), row.get("batch", 0)
    if (type(batch) is int and isinstance(route, dict) and route.get("kind") == "query"
            and route.get("route_class") == "user_keyword"
            and isinstance(route.get("provider"), str) and isinstance(route.get("query"), str)):
        extra = route.get("publisher_extra", False)
        if type(extra) is bool and (not extra or route["provider"] == "crossref"):
            return _Key(route["provider"], route["query"], extra, batch)
    return None


def _status(audits: list[dict], stats: dict) -> tuple[str, int | None]:
    # The plan is checked by the bridge, but saved summary fields are untrusted.
    if len(audits) != 1:
        return "unknown", None
    row = audits[0]
    state, returned, total = row.get("status"), row.get("returned"), row.get("reported_total")
    reported = row.get("term_matches")
    if (not isinstance(state, str) or state not in _STATES or state == "unknown"
            or type(returned) is not int or returned < stats["checked"]
            or reported != stats or any(type(reported[k]) is not type(v) for k, v in stats.items())
            or (total is not None and (type(total) is not int or total < returned))
            or (state != "budget_truncated" and returned != stats["checked"])
            or (state in ("unattempted", "failed", "zero_hit") and returned != 0)
            or (state == "zero_hit" and total != 0)
            or (state == "api_reported_end" and (not returned or total != returned))):
        return "unknown", None
    return state, returned


def _advice(state: str, stats: dict, imported: int, retained: int, exclusive: int) -> str:
    if state == "unknown":
        return "请核对原始响应与检索计划，不能据此判断覆盖范围。"
    if state in ("failed", "partial"):
        return "检查来源报错和已保存的响应，核对失败原因后再决定如何补查。"
    if state == "unattempted" or not stats["checked"] and state == "budget_truncated":
        return "检查请求和记录预算，优先补查还没处理的词。"
    if state == "zero_hit":
        return "核对拼写与来源范围，再考虑增加别名。"
    if not stats["either"]:
        if retained:
            return "返回的题名和摘要未见此词。请检查候选命中的其他词、合并后的书目和人工补入记录。"
        return "可见题名和摘要都没找到该词。抽查缺失摘要和排序，另测别名或宽词。"
    if imported < stats["checked"]:
        return "有记录未导入。先查 import_issues.csv，再对照 discovery_provenance.json 中的缺失字段与冲突。"
    if not retained:
        return "抽查筛除理由，核对题名、摘要和文献类型。"
    if not exclusive:
        return "本批候选与其他途径重合，不能仅凭这批结果删词。"
    if state == "budget_truncated":
        return "此途径有独有候选。先核对相关性，再考虑给它增加预算。"
    return "抽查独有候选，确认是否值得保留这个检索词。"


def _page_note(plan: dict, key: _Key, state: str, audit: dict) -> str:
    """Show only bounded counters and fixed labels from a consistent route audit."""
    if state == "unknown":
        return ""
    if state in ("partial", "failed") and audit.get("reason") == "malformed_or_repeated_page":
        issue = audit.get("page_issue")
        if isinstance(issue, str) and issue in _PAGE_ISSUES:
            return _PAGE_ISSUES[issue] + "，本页未计入"
        return ""
    start = plan.get("crossref_window_from")
    pages = audit.get("pages")
    if (not start or key.provider != "crossref" or state not in ("budget_truncated", "api_reported_end")
            or not isinstance(pages, list) or not start <= len(pages) <= 3):
        return ""
    size = plan["budgets"]["page_size"]
    previous, total = 0, None
    for n, page in enumerate(pages, 1):
        if (not isinstance(page, dict) or page.get("status") != "page_validated"
                or any(type(page.get(k)) is not int for k in ("page", "offset", "returned", "reported_total"))
                or page["page"] != n or page["offset"] != previous
                or not 0 <= page["returned"] <= size
                or page["returned"] != min(size, page["reported_total"] - previous)):
            return ""
        if n >= start:
            expected = {"request_offset": 0, "verified_previous": previous, "requested": previous + size,
                        "response_rows": previous + page["returned"], "previous_total": total}
            if any(type(page.get(k)) is not int or page[k] != v for k, v in expected.items()):
                return ""
        previous += page["returned"]
        total = page["reported_total"]
    if previous != audit["returned"] or total != audit["reported_total"]:
        return ""
    last = pages[-1]
    note = f'已核对旧记录 {last["verified_previous"]} 条，新增 {last["returned"]} 条'
    if last["previous_total"] != total:
        note += "，来源总数有变化"
    return note


def _validated_prefix(audit: dict, size: int, checked: int) -> int:
    """Return only fully accounted earlier pages when one later attempt failed."""
    pages = audit.get("pages")
    if (not isinstance(pages, list) or not 1 <= len(pages) <= 2 or type(size) is not int or size <= 0
            or type(audit.get("pages_validated")) is not int or audit["pages_validated"] != len(pages)
            or type(audit.get("page_attempts")) is not int or audit["page_attempts"] != len(pages) + 1
            or checked != len(pages) * size or checked != audit.get("returned")):
        return 0
    for i, page in enumerate(pages):
        if (not isinstance(page, dict) or page.get("status") != "page_validated"
                or any(type(page.get(k)) is not int for k in ("page", "offset", "returned", "reported_total"))
                or (page["page"], page["offset"], page["returned"]) != (i + 1, i * size, size)
                or page["reported_total"] <= (i + 1) * size):
            return 0
    return len(pages)


def _author_leads(observations: list, stats: dict, statuses: dict, prefixes: dict) -> list[dict]:
    """Copyable numbers only. Never use a reserved DOI or any supplied article URL."""
    all_terms = tuple(dict.fromkeys(row["term"] for row in stats.values()))
    grouped = {}
    conflicts = set()
    for obs in observations:
        if not isinstance(obs, dict) or not isinstance(payload := obs.get("payload"), dict):
            continue
        identifier = payload.get("arxiv_lead")
        title = payload.get("title")
        if (not valid_arxiv_id(identifier) or not isinstance(title, str) or not 0 < len(title) <= 2000
                or title_notice(title) or not (key := _key(obs)) or key not in stats):
            continue
        state = statuses[key][0]
        if state == "partial" and prefixes.get(key):
            rank = obs.get("query_rank")
            if type(rank) is not int or not 1 <= rank <= stats[key]["checked"]:
                continue
        elif state not in ("api_reported_end", "budget_truncated"):
            continue
        if (key.provider == "dblp" and payload.get("dblp_hold") == "other_publication"
                and payload.get("dblp_key") == "journals/corr/abs-" + identifier.replace(".", "-")):
            origin = "dblp"
        elif (key.provider == "openaire" and payload.get("openaire_hold") == "multiple_doi"
              and isinstance(hints := payload.get("openaire_doi_hints"), list)
              and "10.48550/arxiv." + identifier in hints):
            origin = "OpenAIRE Graph (CC BY)"
        else:
            continue
        heading, sources, terms = grouped.setdefault(identifier, (title, set(), set()))
        if title_key(heading) != title_key(title):
            conflicts.add(identifier)
        sources.add(origin)
        terms.update(keyword_hits(all_terms, title))
    return [{"查询编号": "arXiv:" + identifier, "检索平台题名（待核对）": title, "检索来源": " | ".join(sorted(sources)),
             "题名命中词": " | ".join(sorted(terms)), "作者稿入口": "https://arxiv.org/abs/" + identifier}
            for identifier, (title, sources, terms) in sorted(grouped.items()) if terms and identifier not in conflicts]


@dataclass
class QueryCoverage:
    """Keep route counters, observation links and separate local author-copy leads."""

    stats: dict[_Key, dict]
    statuses: dict[_Key, tuple[str, int | None]]
    links: dict[str, _Key | None]
    recovery: dict[_Key, str]
    page_notes: dict[_Key, str] = field(default_factory=dict)
    ranks: dict[str, int] = field(default_factory=dict)
    prefixes: dict[_Key, int] = field(default_factory=dict)
    different_prefixes: Counter[_Key] = field(default_factory=Counter)
    author_leads: list[dict] = field(default_factory=list)

    @classmethod
    def from_provenance(cls, provenance: dict) -> QueryCoverage:
        stats, protocols = {}, {}
        # Only enumerate actual term/provider pairs. Two batches may have different filters.
        plans = provenance.get("plans")
        for batch, plan in enumerate(plans or [provenance["plan"]], 1 if plans else 0):
            for index, term in enumerate(plan["topic"]["terms"]):
                for provider in plan["sources"]:
                    query = plan["queries" if provider == "europepmc" else provider + "_queries"][index]
                    key = _Key(provider, query, batch=batch)
                    stats[key] = _empty_term_matches(term)
                    protocols[key] = plan
            if "europepmc_open_extra" in plan:
                for query in plan["queries"][len(plan["topic"]["terms"]):]:
                    key = _Key("europepmc", query, batch=batch)
                    stats[key] = _empty_term_matches(epmc_term(query))
                    protocols[key] = plan
            if "crossref_publisher_extra" in plan:
                for term in plan["crossref_queries"]:
                    key = _Key("crossref", term, publisher_extra=True, batch=batch)
                    stats[key] = _empty_term_matches(term)
                    protocols[key] = plan
        audits = defaultdict(list)
        coverage = provenance["input_metadata"].get("coverage")
        if isinstance(coverage, list):
            for row in coverage:
                if isinstance(row, dict) and (key := _key(row)) in stats:
                    audits[key].append(row)

        different_prefixes = Counter()

        def observe(obs: object) -> _Key | None:
            if isinstance(obs, dict) and isinstance(obs.get("payload"), dict):
                key = _key(obs)
                if key in stats:
                    payload = obs["payload"]
                    _count_term_match(stats[key], payload)
                    if key.publisher_extra and norm_doi(payload.get("DOI", "")).partition("/")[0] != payload.get("prefix"):
                        different_prefixes[key] += 1
                    return key
            return None

        links, ranks = {}, {}
        for link in provenance["observations"]:
            key = observe(link["observation"])
            if link["record_index"] is not None:
                # Keep None for seeds and citation routes. They also count against exclusivity.
                links[link["source_id"]] = key
                rank = link["observation"].get("query_rank")
                if key and type(rank) is int and rank > 0:
                    ranks[link["source_id"]] = rank
        for obs in provenance["original_unresolved_references"]:
            observe(obs)
        statuses = {key: _status(audits[key], values) for key, values in stats.items()}
        recovery = {}
        notes = {}
        for key, (state, _) in statuses.items():
            if state != "unknown" and (note := _page_note(protocols[key], key, state, audits[key][0])):
                notes[key] = note
            if state not in ("failed", "partial"):
                continue
            audit, = audits[key]
            action = audit.get("recovery")
            if audit.get("reason") == "malformed_or_repeated_page":
                recovery[key] = "new_search"
            elif (audit.get("reason") == "request_or_response_failure"
                  and isinstance(action, str) and action in _RECOVERY):
                recovery[key] = action
        prefixes = {k: _validated_prefix(audits[k][0], protocols[k]["budgets"]["page_size"], stats[k]["checked"])
                    for k in recovery if statuses[k][0] == "partial"}
        leads = _author_leads(provenance["original_unresolved_references"], stats, statuses, prefixes)
        return cls(stats, statuses, links, recovery, notes, ranks, prefixes, different_prefixes, leads)

    def _contributions(self, out: Path, memberships: list[tuple[Record, set[_Key | None]]]) -> dict:
        """Combine sources for each query without attributing a missing search to a competing term."""
        for key, (state, returned) in self.statuses.items():
            if (state not in {"zero_hit", "api_reported_end", "budget_truncated"}
                    or returned != self.stats[key]["checked"]
                    or (state == "budget_truncated" and not returned)):
                return {"comparable": False}

        totals = {stats["term"]: {"term": stats["term"], "retained": 0, "exclusive": 0,
                                  "exclusive_journals": 0, "exclusive_matching": 0}
                  for stats in self.stats.values()}
        unique = []
        for rec, keys in memberships:
            terms = {self.stats[key]["term"] for key in keys if key is not None}
            for term in terms:
                totals[term]["retained"] += 1
            # A second provider for the same term is still one query term.
            # A seed, citation or unattributed route makes exclusivity uncertain.
            if None in keys or len(terms) != 1:
                continue
            term, = terms
            group = publication_group(rec)
            matched = bool(keyword_hits((term,), rec.title, screening_abstract(rec)))
            totals[term]["exclusive"] += 1
            totals[term]["exclusive_journals"] += group == "journal"
            totals[term]["exclusive_matching"] += matched
            unique.append({"仅靠此词检得": term, "来源": " | ".join(_label(k) for k in self.stats if k in keys),
                           "文献分组": _SOURCE_GROUPS[group], "题名或摘要含此词": "是" if matched else "否",
                           "题名": rec.title, "DOI": rec.doi, "PMID": rec.pmid, "record_hash": record_fingerprint(rec)})

        result = {"comparable": True, "by_term": list(totals.values())}
        if unique:
            path = out / "query_unique.csv"
            _write_csv(path, unique, list(unique[0]))
            result["exclusive_file"] = path.name
        return result

    def write(self, out: Path, records: list[Record], candidates: list[Record]) -> dict:
        selected = {id(rec): number for number, rec in enumerate(candidates, 1)}
        ordered = defaultdict(list)
        imported = Counter(self.links.values())
        merged, retained, exclusive = Counter(), Counter(), Counter()
        journals, exclusive_journals = Counter(), Counter()
        memberships = []
        for rec in records:
            keys = {self.links[pointer] for pointer in rec.source_ids if pointer in self.links}
            merged.update(keys)
            if id(rec) in selected:
                memberships.append((rec, keys))
                for pointer in rec.source_ids:
                    if pointer in self.ranks:
                        ordered[self.links[pointer]].append((self.ranks[pointer], selected[id(rec)]))
                retained.update(keys)
                if len(keys) == 1:
                    exclusive.update(keys)
                if publication_group(rec) == "journal":
                    journals.update(keys)
                    if len(keys) == 1:
                        exclusive_journals.update(keys)
        rows, routes = [], []
        for key, counts in self.stats.items():
            state, returned = self.statuses[key]
            routes.append({"term": counts["term"], "provider": key.provider, "status": state,
                           "checked": counts["checked"], "matched": counts["either"],
                           "missing_abstract": counts["missing_abstract"], "retained": retained[key],
                           "recovery": self.recovery.get(key)})
            # These local positions are suggestions only. A reader must still check
            # the manifest, filter ineligible records, and confirm every selected DOI.
            order = sorted(ordered[key])
            numbers = list(dict.fromkeys(n for _, n in order))
            if ((state in {"budget_truncated", "api_reported_end"} or self.prefixes.get(key)) and numbers
                    and len(numbers) == retained[key] and order[-1][0] <= counts["checked"]
                    and len({rank for rank, _ in order}) == len(order)):
                routes[-1]["candidate_numbers"] = numbers
                if self.prefixes.get(key):
                    routes[-1]["validated_prefix"] = self.prefixes[key]
            if key.batch:
                routes[-1]["batch"] = key.batch
            if key.open_extra:
                routes[-1]["open_extra"] = True
            if key.publisher_extra:
                routes[-1]["publisher_extra"] = True
            if (key.batch or key.open_extra or key.publisher_extra
                    or key.provider in ("openalex", "openaire", "doaj", "dblp")):
                routes[-1]["exclusive"] = exclusive[key]
            advice = (_RECOVERY[self.recovery[key]][1] if key in self.recovery
                      else _advice(state, counts, imported[key], retained[key], exclusive[key]))
            if count := self.different_prefixes[key]:
                routes[-1]["different_doi_prefix"] = count
                advice += f" 本次有 {count} 条登记前缀与原 DOI 不同，仍用原 DOI 查找全文。"
            if note := self.page_notes.get(key):
                routes[-1]["page_note"] = note
                advice = f"{note}。{advice}"
            rows.append(dict(zip(_HEADERS, (
                counts["term"], _label(key), _STATES[state], returned, counts["checked"],
                counts["either"], counts["missing_abstract"], imported[key], merged[key],
                retained[key], exclusive[key], advice, journals[key], exclusive_journals[key],
            ), strict=True)))
        path = out / "query_coverage.csv"
        _write_csv(path, rows, _HEADERS)
        states = Counter(state for state, _ in self.statuses.values())
        result = {"file": path.name, "rows": len(rows), "unconfirmed_routes": states["unknown"],
                  "by_status": dict(states), "recovery": dict(Counter(self.recovery.values())),
                  "routes": routes, "exhaustive_recall": False}
        if self.author_leads:
            target = out / "arxiv_leads.csv"
            _write_csv(target, self.author_leads, list(self.author_leads[0]))
            result["arxiv_leads"] = {"file": target.name, "count": len(self.author_leads),
                                     "preview": [r["查询编号"] for r in self.author_leads[:10]]}
        if len({s["term"] for s in self.stats.values()}) > 1:
            result["contributions"] = self._contributions(out, memberships)
        return result
