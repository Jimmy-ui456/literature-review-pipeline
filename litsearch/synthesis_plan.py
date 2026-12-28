"""Question-level requirements, explicit assignments and bounded search plans."""
from __future__ import annotations

import re
from collections import Counter, defaultdict
from collections.abc import Callable
from dataclasses import dataclass, field
from functools import lru_cache, partial
from itertools import chain

from .article_ids import valid_pmid
from .core import KeywordIndex, keyword_hits, norm_doi
from .discovery import Budgets, _KEYWORD_SOURCES, build_plan, validate_seeds
from .review_queue import _STEPS
from .synthesis_sources import REVIEW_HOLDS, Catalog, Claim, Lead
from .topics import keyword_topic, validate_aliases

ROLES = {"any": "不限用途", "primary": "原始研究", "background": "背景", "method": "方法"}
POINT_ID = r"[a-zA-Z][a-zA-Z0-9_-]{0,39}"
CLAIM_ID = r"[a-f0-9]{24}"


def initial_outline(catalog: Catalog, title: str = "", terms: list[str] | None = None) -> dict:
    if not catalog.topics and not (title or terms):
        raise ValueError("请提供检索结果、既有大纲，或填写题目或检索词开始规划")
    if not terms and catalog.topics:
        # An engineering profile may include names unsuitable for literal search.
        terms = []
        for name in catalog.topics[0].products:
            try:
                terms.extend(validate_aliases([name]))
            except ValueError:
                continue
    title = title or (catalog.topics[0].name if catalog.topics else terms[0])
    points = [
        ("background", "研究背景", "研究对象和问题如何界定？", "any"),
        ("methods", "方法与路线", "各项研究采用了哪些方法，适用条件有何差别？", "any"),
        ("results", "结果与比较", "原始研究提供了哪些直接证据？", "primary"),
        ("limits", "局限与展望", "哪些条件下证据仍不足，是否有相反结果？", "any"),
    ]
    return {"schema_version": 1, "title": title, "points": [
        {"id": uid, "section": section, "question": question, "terms": terms or [], "role": role}
        for uid, section, question, role in points]}


def _text(value, field_name: str) -> str:
    if (not isinstance(value, str) or not value.strip() or len(value) > 500
            or re.search(r"[\x00-\x1f\x7f\u0085\u2028\u2029]", value)):
        raise ValueError(f"{field_name} 应为 1 至 500 字的单行文字")
    return value.strip()


def _dois(values: list) -> list[str]:
    return [seed["doi"] for seed in validate_seeds([{"doi": doi} for doi in values])]


def _terms(values: list) -> list[str]:
    terms = validate_aliases(values)
    # Saved outlines and search plans validate the folded phrases again.
    # Catch expansions such as ﬃ -> ffi while the original positions are known.
    if any(len(term) > 120 for term in terms):
        raise ValueError("大小写转换后的检索词超过 120 个字符")
    return terms


def _entries(values: object, label: str, validate: Callable[[list], list[str]], hint: str) -> list[str]:
    if not isinstance(values, list) or len(values) > 100:
        raise ValueError(f"{label}应为列表，最多 100 项")
    try:
        return validate(values)
    except ValueError as exc:
        # Locate the first invalid original entry before normalization or deduplication.
        for i, value in enumerate(values, 1):
            try:
                validate([value])
            except ValueError:
                raise ValueError(f"{label}第 {i} 项无效。{hint}") from exc
        raise ValueError(f"{label}无效。{hint}") from exc


def normalize_outline(value: dict) -> dict:
    if (not isinstance(value, dict) or set(value) - {"schema_version", "title", "points", "sources"}
            or type(value.get("schema_version")) is not int or value["schema_version"] != 1
            or not isinstance(value.get("points"), list) or not 1 <= len(value["points"]) <= 500):
        raise ValueError("请使用第 1 版大纲，包含标题和 1 至 500 个问题")
    title = _text(value.get("title"), "标题")
    sources = value.get("sources", ["crossref"])
    if not isinstance(sources, list) or not sources or any(s not in _KEYWORD_SOURCES for s in sources):
        raise ValueError("检索源请从以下列表中选择 " + "、".join(_KEYWORD_SOURCES))
    defaults = {"role": "any", "pdf": False, "quantitative": False, "min_papers": 1,
                "terms": [], "dois": [], "claims": []}
    seen, result = set(), []
    for n, spec in enumerate(value["points"], 1):
        if not isinstance(spec, dict) or set(spec).difference(defaults, {"id", "section", "question"}):
            raise ValueError(f"第 {n} 个问题含未知字段")
        point = {**defaults, **spec}
        uid = point.get("id")
        if not isinstance(uid, str) or not re.fullmatch(POINT_ID, uid) or uid in seen:
            raise ValueError(f"第 {n} 个问题需有唯一的英文编号，以字母开头，可用数字、下划线和连字符")
        seen.add(uid)
        for name in ("section", "question"):
            point[name] = _text(point.get(name), f"{uid} 的 {name}")
        if (point["role"] not in tuple(ROLES) or type(point["pdf"]) is not bool
                or type(point["quantitative"]) is not bool or type(point["min_papers"]) is not int
                or not 1 <= point["min_papers"] <= 500):
            raise ValueError(f"{uid} 的文献用途、证据类型或篇数无效")
        claims = point["claims"]
        if (not isinstance(claims, list) or len(claims) > 500 or
                any(not isinstance(k, str) or not re.fullmatch(CLAIM_ID, k) for k in claims)
                or len(claims) != len(set(claims))):
            raise ValueError(f"{uid} 需填写不重复的已审论点编号")
        where = f"第 {n} 个问题（{uid}）的"
        point["dois"] = _entries(point["dois"], where + "必读 DOI ", _dois,
                                 "请填写完整的 DOI 或 doi.org 链接，每项只填一个。")
        point["terms"] = _entries(point["terms"], where + "补检索词", _terms,
                                  "每项限 1 至 120 个字符，大小写转换后也须符合。"
                                  "请去掉英文括号、双引号和通配符等检索符号，"
                                  "避免单独填写 AND、OR 或 NOT。")
        result.append(point)
    return {"schema_version": 1, "title": title, "sources": list(dict.fromkeys(sources)), "points": result}


@dataclass
class Assignment:
    spec: dict
    linked: list[Claim] = field(default_factory=list)
    rejected: dict[str, str] = field(default_factory=dict)
    suggestions: list[str] = field(default_factory=list)
    missing_dois: list[str] = field(default_factory=list)
    deferred_dois: list[str] = field(default_factory=list)
    gaps: list[str] = field(default_factory=list)
    next_steps: Counter = field(default_factory=Counter)

    @property
    def uid(self) -> str:
        return self.spec["id"]

    @property
    def papers(self) -> int:
        return len({row.key for row in self.linked})


def mismatch(spec: dict, row: Claim) -> str:
    if row.caution:
        return row.caution
    if spec["role"] not in ("any", row.paper["role"]):
        return "文献用途不符，要求" + ROLES[spec["role"]]
    if spec["pdf"] and not row.pdf:
        return "仅有摘要，要求已核验 PDF 证据"
    if spec["quantitative"] and row.data["kind"] != "quantitative":
        return "要求已审定量论点"
    return ""


def _keyword_lookup(terms: tuple[str, ...], rows: int):
    # Above the phrase cache capacity, rescanning the whole list per row
    # evicts each entry before reuse. Avoid building an index for small jobs.
    if len(terms) > 4096 and rows >= 8:
        return KeywordIndex(terms).hits
    # Smaller vocabularies still fit in the phrase cache. Wait for repeated
    # lookups before building buckets, since identical leads share a lookup.
    if len(terms) >= 2048 and rows >= 32:
        return KeywordIndex(terms, direct_scans=12).hits
    return partial(keyword_hits, terms)


def _suggestions(item: Assignment, catalog: Catalog, by_doi: dict[str, list[str]],
                 by_term: dict[str, list[str]]) -> list[str]:
    # Rank missing DOIs first, then order each group by unique claim ID.
    spec = item.spec
    seen = set(spec["claims"])
    result = []
    for index, labels in ((by_doi, item.missing_dois), (by_term, spec["terms"])):
        groups = [index[label] for label in labels if label in index]
        if not groups:
            continue
        candidates = groups[0] if len(groups) == 1 else sorted(set().union(*groups))
        for key in candidates:
            if key in seen:
                continue
            seen.add(key)
            if mismatch(spec, catalog.claims[key]):
                continue
            result.append(key)
            if len(result) == 12:
                return result
    return result


def assign(outline: dict, catalog: Catalog) -> list[Assignment]:
    """Only explicit links count. Literal hits rank choices, never approve them."""
    result = []
    by_term, by_doi = defaultdict(list), defaultdict(list)
    terms = tuple(dict.fromkeys(t for point in outline["points"] for t in point["terms"]))
    requested = {doi for point in outline["points"] for doi in point["dois"]}
    hits_for = _keyword_lookup(terms, len(catalog.claims))
    for key, row in catalog.claims.items():
        if not row.caution:
            if requested and (doi := norm_doi(row.paper["doi"])) in requested:
                by_doi[doi].append(key)
            for term in hits_for(row.paper["title"], row.text) if terms else ():
                by_term[term].append(key)
    # A shared single hit list can be scanned directly for each question.
    for group in chain(by_doi.values(), by_term.values()):
        group.sort()
    for spec in outline["points"]:
        item = Assignment(spec)
        for key in spec["claims"]:
            row = catalog.claims.get(key)
            reason = mismatch(spec, row) if row else "论点已变更或未提供对应的审核结果"
            if reason:
                item.rejected[key] = reason
            else:
                item.linked.append(row)
        if item.rejected:
            item.gaps.append(f"{len(item.rejected)} 项关联待修正")
        if item.papers < spec["min_papers"]:
            item.gaps.append(f"还差 {spec['min_papers'] - item.papers} 篇")
        present = {norm_doi(c.paper["doi"]) for c in item.linked}
        item.missing_dois = [doi for doi in spec["dois"] if doi not in present]
        if item.missing_dois:
            item.gaps.append("缺少指定文献 " + "、".join(item.missing_dois))
        item.suggestions = _suggestions(item, catalog, by_doi, by_term)
        result.append(item)
    return result


LEAD_COLUMNS = ["来源组", "总表序号", "候选序号", "涉及问题", "指定 DOI 的问题", "命中词", "原复核清单操作",
                "按问题核对", "题名", "DOI", "PMID", "复核分组"]
LEAD_GROUPS = {
    "hold": "先核对风险", "read": "可回查证据卡", "supply": "需补材料或换原始研究",
    "verify": "需核验书目", "outside": "未保留或已排除",
}
_STEP_ORDER = {name: i for i, name in enumerate(_STEPS)}
_GROUP_ORDER = {name: i for i, name in enumerate(LEAD_GROUPS.values())}


@dataclass(frozen=True)
class _ReadingMatch:
    """Only the fields that determine the question list and reading instructions."""

    hits: tuple[str, ...]
    target_doi: str | None
    step: str
    background: bool
    caution: str


def _lead_group(row: _ReadingMatch, actions: dict) -> str:
    if row.caution or row.step in REVIEW_HOLDS:
        return "hold"
    if row.step in {"review_abstract", "review_pdf"}:
        return "read" if _STEPS[row.step][0] in actions else "supply"
    if row.step in {"pdf_mismatch", "no_evidence"}:
        return "supply"
    if row.step in {"screened_out", "excluded"}:
        return "outside"
    return "verify"


def _advice(row: _ReadingMatch, spec: dict) -> str:
    if row.caution:
        return row.caution
    if row.step in ("review_abstract", "review_pdf"):
        if spec["role"] == "primary" and row.background:
            return "综述仅作背景，查找原始研究"
        if row.step == "review_abstract" and spec["pdf"]:
            return "需补全文证据"
    return _STEPS[row.step][0]


def _conflict_locations(leads: list[Lead]) -> dict[tuple[str, str], tuple[int, int]]:
    """Index the first direct conflict even if it falls outside the reading terms."""
    found = {}
    for row in leads:
        if row.step != "metadata_conflict":
            continue
        if doi := norm_doi(row.doi):
            found.setdefault(("DOI", doi), (row.run, row.number))
        if valid_pmid(row.pmid):
            found.setdefault(("PMID", row.pmid), (row.run, row.number))
    return found


def _conflict_hint(row: Lead, locations: dict[tuple[str, str], tuple[int, int]]) -> str:
    matches = defaultdict(list)
    for kind, value in (("DOI", norm_doi(row.doi)), ("PMID", row.pmid)):
        if place := locations.get((kind, value)):
            matches[place].append(kind)
    return "".join(f"。同 {'、'.join(names)} 的书目冲突可先查来源 {run} 的总表第 {number} 条"
                   for (run, number), names in matches.items())


def find_leads(items: list[Assignment], catalog: Catalog) -> list[dict]:
    """Index unresolved questions once. A hit only points to the original review queue."""
    terms, dois = defaultdict(set), defaultdict(set)
    positions = {}
    for index, item in enumerate(items):
        item.next_steps.clear()
        if item.gaps:
            positions[item.uid] = index
            for word in item.spec["terms"]:
                terms[word].add(item.uid)
            for doi in item.missing_dois:
                dois[doi].add(item.uid)
    if not terms and not dois:
        return []
    conflicts = _conflict_locations(catalog.leads)
    words = tuple(terms)
    lookup = _keyword_lookup(words, len(catalog.leads))

    # Identical text can recur in several batches. Cache only literal hits for
    # this outline, bounded by both text pairs and worst-case hit references.
    window = min(512, 65536 // max(1, len(words)))

    @lru_cache(maxsize=window)
    def hits_for(title: str, abstract: str) -> tuple[str, ...]:
        return tuple(lookup(title, abstract))

    def matches():
        # Share long question lists within a bounded batch. Keep each source row,
        # including its original position for ties in the final reading order.
        size = max(1, window)
        for start in range(0, len(catalog.leads), size):
            batch: dict[_ReadingMatch, list[tuple[int, Lead]]] = defaultdict(list)
            for index, row in enumerate(catalog.leads[start:start + size], start):
                hits = hits_for(row.title, row.abstract) if words else ()
                target = row.doi if row.doi in dois else None
                if hits or target is not None:
                    key = _ReadingMatch(hits, target, row.step, row.background, row.caution)
                    batch[key].append((index, row))
            # First occurrence order also preserves ties in next_steps.most_common().
            yield from batch.items()

    results = []
    for match, rows in matches():
        targeted = dois.get(match.target_doi, set())
        matched = sorted(targeted.union(*(terms[word] for word in match.hits)), key=positions.get)
        actions = defaultdict(list)
        for uid in matched:
            item = items[positions[uid]]
            advice = _advice(match, item.spec)
            item.next_steps[advice] += len(rows)
            actions[advice].append(uid)
        groups = " / ".join("、".join(ids) + " · " + what for what, ids in actions.items())
        group = LEAD_GROUPS[_lead_group(match, actions)]
        labels = (" ".join(matched), " ".join(uid for uid in matched if uid in targeted),
                  "、".join(match.hits), _STEPS[match.step][0], groups)
        for index, row in rows:
            values = dict(zip(LEAD_COLUMNS, (
                row.run, row.number, row.candidate or "", *labels, row.title, row.doi, row.pmid, group,
            ), strict=True))
            if match.caution and conflicts:
                values["按问题核对"] += _conflict_hint(row, conflicts)
            order = (_GROUP_ORDER[group], _STEP_ORDER[row.step], not targeted, row.run, row.number, index)
            results.append((order, values))
    results.sort(key=lambda pair: pair[0])
    return [values for _, values in results]


def recovery_plans(items: list[Assignment], sources: list[str]) -> list[dict]:
    """Share literal searches across questions, retaining the many-to-many map."""
    terms, targets = defaultdict(list), defaultdict(list)
    for item in items:
        item.deferred_dois.clear()
        if item.gaps:
            for term in item.spec["terms"]:
                terms[term].append(item.uid)
            for doi in item.missing_dois:
                targets[doi].append(item.uid)
    # A discovery plan is screened with its own keyword topic. Sending a DOI
    # with an unrelated batch can silently screen the required paper out.
    words = list(terms)
    batches = [words[i:i + 6] for i in range(0, len(words), 6)]
    batches_for = defaultdict(set)
    for n, group in enumerate(batches):
        for term in group:
            for uid in terms[term]:
                batches_for[uid].add(n)
    seeds = [{} for _ in batches]
    by_id = {item.uid: item for item in items}
    for doi, owners in targets.items():
        eligible = set().union(*(batches_for[uid] for uid in owners))
        available = (n for n in eligible if len(seeds[n]) < 100)
        chosen = min(available, key=lambda n: (len(seeds[n]), n), default=None)
        if chosen is None:
            for uid in owners:
                by_id[uid].deferred_dois.append(doi)
        else:
            seeds[chosen][doi] = owners
    result = []
    for n, (group, requests) in enumerate(zip(batches, seeds, strict=True)):
        plan = build_plan(keyword_topic(group), [], [{"doi": doi} for doi in requests],
                          recovery_budgets(has_dois=bool(requests)), sources=sources)
        # A single shared DOI lookup retains all owners, but the screening
        # vocabulary of this batch does not necessarily cover all of them.
        review = {}
        for doi, owners in requests.items():
            elsewhere = [uid for uid in owners if batches_for[uid] and n not in batches_for[uid]]
            blank = [uid for uid in owners if not batches_for[uid]]
            if elsewhere or blank:
                review[doi] = {"other_batch": elsewhere, "no_terms": blank}
        result.append({"file": f"search/{len(result)+1:03d}/plan.json",
                       "terms": {word: terms[word] for word in group}, "dois": requests,
                       "doi_review": review, "plan": plan})
    return result


def recovery_budgets(*, has_dois: bool) -> Budgets:
    """Keep the offline preview and the saved keyword plan on the same limits."""
    return Budgets(page_size=20, depth=int(has_dois))
