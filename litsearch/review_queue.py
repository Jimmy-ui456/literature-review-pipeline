"""A read-only next step for every screened record, kept separate from approvals."""
from __future__ import annotations

import re
from collections import Counter, defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from .article_ids import valid_pmid
from .core import (CITATION_LABELS, SEPARATION_REASONS, has_retraction_label, key_for, norm_doi, norm_title,
                   patent_ids, record_fingerprint)
from .models import OUTSIDE_SNAPSHOT_SCOPE, Record
from .net import registry_failed
from .outputs import _write_csv
from .pdf_identity import BODY_FORM_HOLD, PDF_ISSUES
from .reference_types import BY_TYPE
from .source_notices import (BATCH_TARGETS, INCOMPLETE, RELATED_WORK, incomplete_notices, notice_kind,
                             source_withdrawal, typed_notices)

if TYPE_CHECKING:
    from .library_check import LibraryGroup


# Order safety issues first, then immediately reviewable material and gaps.
# Retain the original screening order within each group.
_STEPS = {
    "retracted": ("暂停引用", "数据库标记为撤稿。核对撤稿通知，不可作为有效结果引用。"),
    "retraction_label": ("核对撤回标记", "题名、文献类型或检索来源带撤回标记。先暂停引用，另查出版社和撤回通知。"),
    "publication_update": ("查阅更新通知", "有更正、关注声明或其他更新。先检查通知及受影响的结论。"),
    "metadata_conflict": ("核对书目信息", "来源信息互相矛盾。查看 identity_audit.csv，核对题名和标识符。"),
    "ambiguous": ("区分同一标识下的记录", "记录无法唯一定位。核对来源并消除歧义后重新生成模板。"),
    "updates_unknown": ("补查撤稿和更正", "书目匹配，更新核验未完成。检查服务或缓存后重新核验。"),
    "document_type": ("核对文献类型", "确认是原文、更新通知还是附件。题名中的 correction 也可能指技术校正。综述不能当作原始研究。"),
    "recheck_claim": ("重新核对结论和证据", "用本次模板重新核对书目信息、原文页码、证据卡编号、材料依赖和结论。每条结论内不要重复引用同一张卡。"),
    "recheck_quantity": ("核对数值归属", "查看 review_claim_checks.csv 中的核对提示，按结论编号回查原句、对象、单位和条件。整篇暂缓导出。"),
    "review_pdf": ("核对正文", "用 record_hash 查证据卡，核对 record_key，按页码回查原文上下文。"),
    "review_abstract": ("核对摘要", "用 record_hash 查卡，核对 record_key。仅摘要，未核全文。"),
    "pdf_mismatch": ("核对 PDF 身份", "首页未确认。请核对题名、DOI 或 PMID 并检查是否为补充材料。"),
    "no_evidence": ("补充可定位的证据", "检查摘要、正文结果段和补充材料是否齐全，缺少可核对的证据时保留待审。"),
    "missing_id": ("核对标识符", "缺少有效 DOI 或 PMID。回原始记录核对，不通过相似题名猜测。"),
    "not_indexed": ("复查收录情况", "权威来源未找到对应条目。核对标识符和来源覆盖范围。"),
    "verify": ("补做身份核验", "查看 identity_audit.csv。检查本地缓存，或在允许联网时重新核验。"),
    "screened_out": ("抽查未保留记录", "查看 screening_decisions.csv 中的筛选理由，检查是否漏掉了相关文献。"),
    "excluded": ("人工排除", "保留审核记录。"),
    "approved": ("已通过人工审核", "仅使用 review_ready.json 中已核对的结论和对应证据。"),
}
_HEADERS = ["顺序", "建议操作", "题名", "DOI", "PMID", "可核对正文卡", "可核对摘要卡", "下一步",
            "保留为候选", "规则分类", "身份核验", "PDF匹配", "人工审核", "record_key", "record_hash",
            "核查DOI", "更新通知DOI", "更新类型", "文献类型", "版本提示", "资料分组", "核验待查项"]

_CHECKS = {"crossref": "Crossref 书目", "crossref_updates": "Crossref 撤稿和更正",
           "europepmc": "Europe PMC 书目和更新", "bibliography": "来源间对照"}
_INDEX_NAME = {"pubmed": "PubMed", "europepmc": "Europe PMC", "crossref": "Crossref"}
CONFLICT_FIELDS = {"doi": "DOI", "pmid": "PMID", "pmcid": "PMCID", "title": "题名", "authors": "作者",
                   "year": "年份", **CITATION_LABELS}
_FAILURES = {
    "dns": "域名解析失败", "tls": "安全连接失败", "timeout": "请求超时", "connection": "连接失败",
    "http": "服务请求失败", "incomplete_response": "响应不完整", "invalid_json": "响应格式异常",
    "invalid_response": "返回内容异常", "cache_miss": "没有可用的本地快照",
    "cancelled": "已停止后续请求", "provider_paused": "本轮已暂停该来源",
    "outside_selection": "不在确认范围或本轮已尝试",
}
_MISSING_SNAPSHOTS = {source: f"{_CHECKS[source]}（{_FAILURES['cache_miss']}）"
                      for source in ("crossref", "crossref_updates", "europepmc")}
_SNAPSHOT_FIELDS = {"source", "status", "reason", "failure_category", "notice_fields_complete", "checked_doi"}
_MISSING_ADVICE = "缺可用快照。核对本地缓存，或获准后联网查编号。"


@dataclass(slots=True)
class _SnapshotRange:
    first: int
    last: int
    sources: frozenset[str]


class SnapshotRanges:
    """Keep only the first eight runs of three or more rows, in this queue's display order."""

    def __init__(self) -> None:
        self.shown: list[_SnapshotRange] = []
        self._current: _SnapshotRange | None = None
        self.total = 0

    def clear(self) -> None:
        self.shown.clear()
        self._current = None
        self.total = 0

    def add(self, rank: int, rec: Record) -> None:
        # A DOI and PMID can trigger separate checks against the same source.
        sources = frozenset(c["source"] for c in rec.identity_checks)
        span = self._current
        if span is None or rank != span.last + 1 or span.sources != sources:
            self._current = _SnapshotRange(rank, rank, sources)
            return
        span.last = rank
        if rank == span.first + 2:
            self.total += 1
            if len(self.shown) < 8:
                self.shown.append(span)


def _check_details(rec: Record) -> tuple[str, str | None]:
    """Use fixed labels only. Exception text can contain paths or service queries."""
    if len(rec.identity_checks) == 0 and len(rec.source_notices) == 0 and len(rec.processing_warnings) == 0:
        return "", None
    issues = [f'{_INDEX_NAME[link["source"]]}（检索时的更新信息不完整）'
              for link in rec.source_notices if link["type"] == INCOMPLETE]
    snapshot_only = (bool(rec.identity_checks) and rec.identity_status == rec.pdf_identity_status == "unverified"
                     and not (rec.source_notices or rec.processing_warnings))
    outside = missing = False
    for check in rec.identity_checks:
        source = check.get("source")
        status = check.get("status")
        # Extra diagnostics such as identifier conflicts always take the full audit path.
        if (status == "unavailable" and check.get("failure_category") == "cache_miss"
                and source in _MISSING_SNAPSHOTS and check.keys() <= _SNAPSHOT_FIELDS):
            # A scoped replay rejects unselected queries before looking for a file.
            if check.get("reason") == OUTSIDE_SNAPSHOT_SCOPE:
                issues.append(f"{_CHECKS[source]}（查询不在所选批次内）")
                outside = True
            else:
                issues.append(_MISSING_SNAPSHOTS[source])
                missing = True
            continue
        snapshot_only = False
        label = _CHECKS.get(source)
        if not label:
            continue
        if check.get("identifier_issue"):
            reason = "同条记录的编号冲突" if status == "conflict" else "编号或全文编号列表异常"
        elif status == "not_requested" and check.get("discovered_doi"):
            reason = "新发现的 DOI 未发送，请另行核对"
        elif status == "unavailable":
            reason = _FAILURES.get(check.get("failure_category"), "未能完成")
            if check.get("source") == "crossref_updates" and check.get("unconfirmed_notice_pairs"):
                reason = "响应异常，版本提示中的线索待核实"
            code = check.get("http_status")
            if type(code) is int and 400 <= code <= 599:
                reason = "请求过于频繁" if code == 429 else reason
                reason += f" (HTTP {code})"
        elif status == "conflict":
            reason = "书目信息冲突"
            fields = check.get("conflict_fields") or check.get("citation_conflicts")
            if isinstance(fields, (dict, list)) and (known := [v for k, v in CONFLICT_FIELDS.items() if k in fields]):
                reason = "、".join(known) + "不一致"
        elif status == "truncated":
            reason = "结果未取全"
        elif status == "matched" and check.get("notice_fields_complete") is False:
            reason = "更新信息不完整"
        else:
            continue
        issues.append(f"{label}（{reason}）")
    if rec.pdf_identity_status == "mismatch_or_unconfirmed":
        issues.extend(issue for issue in PDF_ISSUES.values() if issue in rec.processing_warnings)
    if BODY_FORM_HOLD in rec.processing_warnings:
        issues.append(BODY_FORM_HOLD)
    issues.extend(issue for issue in SEPARATION_REASONS if issue in rec.processing_warnings)
    issues.extend(rec.input_conflicts)
    advice = None
    if snapshot_only:
        if outside and missing:
            advice = "范围外的查询请另选核验批次。缺快照的查询请检查本地缓存。"
        elif outside:
            advice = "请另选包含这些查询的核验批次，再离线重查。"
        else:
            advice = _MISSING_ADVICE
    return " / ".join(dict.fromkeys(issues)), advice


def _check_issues(rec: Record) -> str:
    return _check_details(rec)[0]


# Mutually exclusive navigation hints, never evidence of peer review or eligibility.
_SOURCE_GROUPS = {
    "journal": "期刊文章", "posted": "预印本或发布稿", "conference": "会议论文", "proceedings": "会议论文集",
    "book": "图书或条目", "standard": "标准", "thesis": "学位论文", "report": "报告",
    "patent": "专利", "data": "数据或组件", "mixed": "多类标记待核", "other": "其他或未标明",
}
_MANAGER_GROUPS = {
    "Journal Article": "journal", "Book": "book", "Book Section": "book", "Conference Paper": "conference",
    "Conference Proceedings": "proceedings", "Thesis": "thesis", "Report": "report",
}
_GROUP_BY_TYPE = {
    **{label: _MANAGER_GROUPS[item.name] for label, item in BY_TYPE.items() if item.name in _MANAGER_GROUPS},
    "preprint": "posted", "posted-content": "posted", "reference-book": "book", "reference-entry": "book",
    "standard": "standard", "patent": "patent",
    "dataset": "data", "component": "data",
}


def publication_group(rec: Record) -> str:
    """Classify explicit labels on the merged record. Never guess based on title or venue."""
    groups = {_GROUP_BY_TYPE.get(kind.strip().casefold()) for kind in rec.publication_types}
    groups.discard(None)
    if any(value.startswith("EuropePMC:PPR:") for value in rec.source_ids):
        groups.add("posted")
    if patent_ids(rec):
        groups.add("patent")
    if len(groups) > 1:
        return "mixed"
    return next(iter(groups), "other")


def preprint_links(provenance: dict) -> dict[str, set[str]]:
    """Keep display hints for imported observations, never an identity or notice."""
    hints = defaultdict(set)
    for link in provenance["observations"]:
        obs = link["observation"]
        if link["record_index"] is None or obs["route"].get("provider") != "europepmc":
            continue
        item = obs["payload"]
        source = item.get("source")
        links = item.get("commentCorrectionList")
        if not isinstance(links, dict) or not isinstance(source, str) or registry_failed(links) or registry_failed(item):
            continue
        entries = links.get("commentCorrection")
        if not isinstance(entries, list):
            continue
        for row in entries:
            if not isinstance(row, dict) or registry_failed(row) or not isinstance(row.get("type"), str):
                continue
            direction = source.upper(), notice_kind(row["type"]), row.get("source")
            if direction == ("PPR", "preprint of", "MED"):
                ppr, pmid = item.get("id"), row.get("id")
            elif direction == ("MED", "preprint in", "PPR"):
                ppr, pmid = row.get("id"), item.get("id")
            else:
                continue
            if valid_pmid(pmid) and isinstance(ppr, str) and re.fullmatch(r"PPR[1-9][0-9]{0,15}", ppr):
                hints[link["source_id"]].add(f"Europe PMC 将预印本 {ppr} 与 PMID {pmid} 关联，版本待核")
    return hints


def _version_note(rec: Record, versions: dict[str, set[str]] | None = None) -> str:
    related = {hint for key in rec.source_ids for hint in versions.get(key, ())} if versions else set()
    source_pmids = set()
    source_dois = set()
    local = set()
    for link in rec.source_notices:
        if link["source"] != "batch" or not link["notice_id"]:
            continue
        role = (RELATED_WORK.get(link["type"], "更新通知") if link["provider"] == "crossref"
                else BATCH_TARGETS[link["type"]])
        local.add((link["provider"], role, link["notice_id"]))
    for link in rec.source_notices:
        if link["source"] == "batch":
            provider = link["provider"]
            if provider == "crossref":
                role, field = RELATED_WORK.get(link["type"], "更新通知"), "DOI"
            else:
                role, field = BATCH_TARGETS[link["type"]], "PMID"
            if provider == "pubmed" and link["target_id"].startswith("10."):
                related.add(f"同批 PubMed {role}指向 DOI {link['target_id']}，关联的 PMID 不一致，请核对通知")
                continue
            sender = f" {field} {link['notice_id']}" if link["notice_id"] else "（请查通知原记录）"
            target = f"{field} {link['target_id']}"
            if link.get("related_doi"):
                target += " / DOI " + link["related_doi"]
            related.add(f"同批 {_INDEX_NAME[provider]} {role}{sender} 指向 {target}，待核实")
            if link["notice_id"]:
                (source_dois if field == "DOI" else source_pmids).add((role, link["notice_id"]))
            continue
        if link["type"] == INCOMPLETE:
            related.add(f'{_INDEX_NAME[link["source"]]} 的更新信息未能读全，请查原始记录')
            continue
        if link["source"] == "openalex":
            related.add("OpenAlex 标记为撤稿，请核对出版社和撤稿通知")
            continue
        if link["source"] == "crossref":
            target = link["relation"] == "update-to"
            role = "更新对象" if target else RELATED_WORK.get(link["type"], "更新通知")
            if ("crossref", role, link.get("doi")) not in local:
                related.add(f"Crossref 所列{role} DOI {link['doi']}" if link.get("doi") else f"Crossref 所列{role}待查")
            source_dois.add((role, link.get("doi", "")))
            continue
        origin = "PubMed" if link["source"] == "pubmed" else "Europe PMC"
        role = RELATED_WORK[link["type"]]
        hint = f"{origin} 所列{role} PMID {link['pmid']}" if link.get("pmid") else f"{origin} 所列{role}待查"
        if link.get("related_doi"):
            hint += " / DOI " + link["related_doi"]
        if (link["source"], role, link.get("pmid")) not in local:
            related.add(hint)
        source_pmids.add((role, link.get("pmid", "")))
    for check in rec.identity_checks:
        if check.get("source") == "crossref_updates" and check.get("status") == "unavailable":
            hints = check.get("unconfirmed_notice_pairs")
            for link in hints if isinstance(hints, list) else ():
                doi = norm_doi(link.get("doi")) if isinstance(link, dict) else ""
                if doi and doi != check.get("checked_doi") and isinstance(link.get("type"), str):
                    role = RELATED_WORK.get(link["type"], "更新通知")
                    related.add(f"Crossref 异常响应中的线索，待核实{role} DOI {doi}")
        if check.get("source") in ("crossref", "crossref_updates"):
            for link in check.get("notice_pairs", ()):
                role = RELATED_WORK.get(notice_kind(link["type"]), "更新通知")
                if (role, link.get("doi", "")) not in source_dois:
                    related.add(f"{role} DOI {link['doi']}" if link.get("doi") else f"{role}待查")
        links = check.get("publication_links")
        if check.get("source") == "crossref" and check.get("status") == "matched" and isinstance(links, list):
            for link in links:
                doi = norm_doi(link.get("doi")) if isinstance(link, dict) else ""
                if doi and doi != check.get("remote_doi"):
                    related.add(f"Crossref 所列更新对象 DOI {doi}")
        if check.get("source") != "europepmc":
            continue
        for link in check.get("publication_links", ()):
            role = RELATED_WORK.get(notice_kind(link["type"]), "相关通知或版本")
            if (role, link.get("pmid", "")) not in source_pmids:
                related.add(f"{role} PMID {link['pmid']}" if link.get("pmid") else f"{role}待查")
    notes = [f"{text}。" for text in sorted(related)]
    types = {kind.strip().casefold() for kind in rec.publication_types}
    if "preprint" in types or any(value.startswith("EuropePMC:PPR:") for value in rec.source_ids):
        notes.append("有预印本标记。核对正式发表版本及其更新。")
    elif "posted-content" in types:
        notes.append("来源标为 posted-content。请核对版本和同行评审状态。")
    return "".join(notes)


def _notice_columns(rec: Record) -> tuple[str, str, str]:
    """Keep checked identifiers distinct from user identifiers and notice DOIs."""
    if len(rec.identity_checks) == 0:
        return "", "", ""
    checks = [c for c in rec.identity_checks if c.get("source") in ("crossref", "crossref_updates")]
    checked = {c["checked_doi"] for c in checks if c.get("checked_doi")}
    dois = {value for c in checks for value in c.get("notice_dois", [])}
    types = {value for c in checks for value in c.get("notice_types", [])}
    return " | ".join(sorted(checked)), " | ".join(sorted(dois)), " | ".join(sorted(types))


def _step(rec: Record, retained: bool, cards: Counter) -> str:
    if rec.review_status == "excluded_by_reviewer":
        return "excluded"
    if rec.review_status == "blocked_ambiguous_identity":
        return "ambiguous"
    if rec.identity_status in ("retracted", "metadata_conflict"):
        return rec.identity_status
    if source_withdrawal(rec.source_notices):
        return "retraction_label"
    if rec.identity_status == "publication_update" or typed_notices(rec.source_notices):
        return "publication_update"
    if incomplete_notices(rec.source_notices):
        return "updates_unknown" if rec.identity_status in ("verified", "verified_updates_unknown") else "verify"
    if rec.relevance_score > 0 and has_retraction_label(rec):
        return "retraction_label"
    if rec.relevance_status == "document_type_check" or (
        rec.relevance_status == "excluded_document" and rec.relevance_score > 0
    ):
        return "document_type"
    if rec.identity_status == "verified_updates_unknown":
        return "updates_unknown"
    if not retained:
        return "screened_out"
    if rec.identity_status == "not_indexed":
        return rec.identity_status
    if rec.identity_status != "verified":
        if rec.identity_status == "invalid_identifier" or not (rec.doi or rec.pmid):
            return "missing_id"
        return "verify"
    if rec.review_status == "blocked_document_type" or rec.relevance_status == "excluded_document":
        return "document_type"
    if rec.review_status == "blocked_evidence":
        return "recheck_claim"
    if rec.review_status == "blocked_quantity":
        return "recheck_quantity"
    if rec.review_status == "approved":
        return "approved"
    if cards["pdf_results"]:
        return "review_pdf"
    if cards["verified_abstract"]:
        return "review_abstract"
    if rec.pdf_identity_status == "mismatch_or_unconfirmed":
        return "pdf_mismatch"
    return "no_evidence"


def write_review_queue(out: Path, records: list[Record], candidates: list[Record], *,
                       versions: dict[str, set[str]] | None = None,
                       library_groups: dict[int, LibraryGroup] | None = None,
                       check_selection: list[Record] | None = None,
                       snapshot_ranges: SnapshotRanges | None = None) -> dict:
    """Link to the current decision template without copying quotes or reviewer notes."""
    if snapshot_ranges is not None:
        snapshot_ranges.clear()
    selected = {id(rec) for rec in candidates}
    groups = defaultdict(list)
    sources = Counter()
    for rec in records:
        retained = id(rec) in selected
        category = publication_group(rec)
        if retained:
            sources[category] += 1
        cards = Counter(c.get("source_kind") for c in rec.evidence
                        if c.get("eligible") is True and rec.identity_status == "verified")
        groups[_step(rec, retained, cards)].append((
            rec, retained, cards["pdf_results"], cards["verified_abstract"], category,
        ))
    del selected
    # Only explicit picks from this replay establish who was left out.
    # Neither an empty audit nor a matching DOI establishes that on its own.
    check_ids = {id(rec) for rec in check_selection} if check_selection else None
    if check_ids and check_ids.difference(map(id, records)):
        raise ValueError("核验选择中有记录不属于当前批次。")

    def rows():
        rank = 0
        for code, (label, advice) in _STEPS.items():
            for rec, retained, pdf_count, abstract_count, category in groups.get(code, ()):
                rank += 1
                next_step = advice
                version = _version_note(rec, versions)
                issues, snapshot_advice = _check_details(rec)
                if numbers := patent_ids(rec):
                    note = "按 Europe PMC 专利编号 " + "、".join(numbers) + " 核对原始记录。"
                    next_step = note if code == "missing_id" else advice + note
                elif code == "verify" and snapshot_advice and (library_groups is None or len(rec.source_ids) == 1):
                    next_step = snapshot_advice
                elif (check_ids and code == "verify" and id(rec) not in check_ids
                      and library_groups is None and rec.review_status == "pending"
                      and rec.identity_status == rec.pdf_identity_status == "unverified"
                      and not (rec.identity_checks or rec.source_notices or rec.processing_warnings)):
                    next_step = "未选入本次核验。请先核对版本提示。" if version else "未选入本次核验。需要时请另选。"
                row = dict(zip(_HEADERS, (
                    rank, label, rec.title, rec.doi, rec.pmid, pdf_count, abstract_count, next_step,
                    "是" if retained else "否", rec.relevance_status, rec.identity_status, rec.pdf_identity_status,
                    rec.review_status, key_for(rec), record_fingerprint(rec), *_notice_columns(rec),
                    " | ".join(rec.publication_types), version, _SOURCE_GROUPS[category], issues,
                ), strict=True))
                group = None
                if library_groups is not None:
                    group = library_groups[id(rec)]
                    size = len(rec.source_ids)
                    row.update({"合并组": group.number, "合并依据": group.label,
                                "原始题录数": size, "缺号题录数": group.missing_ids})
                    if size > 1 and (group.missing_ids or group.priority_reason):
                        missing = f"有 {group.missing_ids} 条原始题录缺少 DOI 和 PMID" if group.missing_ids else ""
                        note = f"核对合并（第 {group.number} 组{missing}）"
                        if group.priority_reason:
                            note = f"优先{note}，{group.priority_reason}"
                        row["核验待查项"] = " / ".join(filter(None, (row["核验待查项"], note)))
                if (snapshot_ranges is not None and code == "verify" and next_step == _MISSING_ADVICE
                        and rec.review_status == "pending" and not row["版本提示"]
                        and (group is None or not (group.missing_ids or group.priority_reason))):
                    snapshot_ranges.add(rank, rec)
                yield row

    path = out / "review_queue.csv"
    extra = ["合并组", "合并依据", "原始题录数", "缺号题录数"] if library_groups is not None else []
    _write_csv(path, rows(), _HEADERS + extra)
    return {"file": path.name, "rows": len(records),
            "source_notice_records": sum(typed_notices(rec.source_notices) for rec in records),
            "source_notice_incomplete": sum(incomplete_notices(rec.source_notices) for rec in records),
            "unconfirmed_pdfs": sum(rec.pdf_identity_status == "mismatch_or_unconfirmed" for rec in records),
            "retained_by_group": {key: sources[key] for key in _SOURCE_GROUPS if key in sources},
            "by_action": {code: len(groups[code]) for code in _STEPS if code in groups}}


_IMPORT_HEADERS = ["问题", "下一步", "冲突字段", "题名", "年份", "DOI", "PMID", "来源",
                   "候选编号", "原始位置", "作者条目数", "刊名", "卷", "期", "页码", "文章编号", "ISSN",
                   "PMCID", "平台编号", "待核对 DOI"]
_INDEX_HOLDS = {
    "identifier_conflict": ("DOI 与出版链接不符", "对照题名与作者，核对出版方登记的 DOI。"),
    "other_publication": ("其他出版类型", "仅纳入期刊和会议论文，其他版本或出版类型请另行复核。"),
    "journal_conflict": ("刊号待核对", "对照期刊信息与文章刊号，先查出版方。"),
    "multiple_doi": ("多个 DOI", "按题名逐个核对候选 DOI，区分期刊版、预印本和其他作品。"),
    "no_doi": ("缺少 DOI", "另查题名和作者，核对期刊登记。"),
    "multiple_ids": ("多个文献编号", "核对原始记录中各版本的 PMID 和 PMCID。"),
    "conflicting_instance": ("版本编号冲突", "核对各版本的 DOI、PMID 和 PMCID。"),
    "version": ("版本待核对", "可能含预印本。请另查期刊正式版。"),
    "year_conflict": ("版本年份冲突", "核对在线日期和纸刊日期。"),
    "notice": ("可能有撤稿或更正", "暂停引用。请核对出版方的更新通知及原文。"),
    "no_matching_open_article": ("未确认开放期刊版", "请另查题名，核对同行评审状态与开放版本。"),
    "missing_authors": ("作者信息不全", "核对作者名单和署名顺序。"),
    "missing_container": ("缺少刊名", "请核对出版物及期刊登记。"),
    "invalid_description": ("摘要格式异常", "核对平台原始摘要或手动查看论文。"),
    "invalid_metadata": ("题录格式异常", "核对原始编号、日期和版本详情。"),
}


_PLATFORM_IDS = {"openaire": "openaire_product", "doaj": "doaj_article", "openalex": "openalex_work",
                 "dblp": "dblp_key"}


def _raw_text(value: object) -> str:
    return value if isinstance(value, str) else ""


def _reported_year(payload: dict, platform: bool) -> str:
    if platform:
        return _raw_text(payload.get("year"))
    if year := _raw_text(payload.get("pubYear")):
        return year
    date = payload.get("issued", payload.get("published"))
    parts = date.get("date-parts") if isinstance(date, dict) else None
    if isinstance(parts, list) and parts and isinstance(parts[0], list) and parts[0]:
        year = parts[0][0]
        if type(year) is int and 1 <= year <= 9999:
            return str(year)
    return ""


def write_publication_dates(out: Path, provenance: dict, records: list[Record]) -> int:
    """Show both dates once per resolved candidate, even if later filtered out."""
    dates = {c["candidate_id"]: c["publication_dates"] for c in provenance["candidates"]
             if not c["withheld"] and "publication_dates" in c}
    if not dates:
        return 0
    rows = []
    for link in provenance["observations"]:
        if link["record_index"] is None or link["candidate_id"] not in dates:
            continue
        record = records[link["record_index"]]
        values = dates.pop(link["candidate_id"])
        rows.append({"题名": record.title, "DOI": record.doi, "在线发表": values["online"],
                     "纸刊出版": values["print"], "初筛年份": values["selected_year"],
                     "候选编号": link["candidate_id"]})
    _write_csv(out / "publication_dates.csv", rows, ["题名", "DOI", "在线发表", "纸刊出版", "初筛年份", "候选编号"])
    return len(rows)


def _reported_citation(payload: dict, platform: bool) -> tuple:
    """Untrusted display hints. Even a malformed observation must remain in the gap report."""
    def obj(value):
        return value if isinstance(value, dict) else {}

    def texts(value):
        return " | ".join(x for x in value if isinstance(x, str)) if isinstance(value, list) else ""

    if platform:
        names = payload.get("authors")
        return (len(names) if isinstance(names, list) else "",
                *(_raw_text(payload.get(k)) for k in ("journal", "volume", "issue", "pages")),
                "", texts(payload.get("standard_numbers")))

    indexed = "source" in payload and payload["source"] in ("MED", "PPR", "PMC", "PAT")
    info = obj(payload.get("journalInfo")) if indexed else payload
    journal = obj(info.get("journal"))
    authors = obj(payload.get("authorList")).get("author") if indexed else payload.get("author")
    return (len(authors) if isinstance(authors, list) else "",
            _raw_text(journal.get("title")) if indexed else texts(payload.get("container-title")),
            _raw_text(info.get("volume")), _raw_text(info.get("issue")),
            _raw_text(payload.get("pageInfo" if indexed else "page")), _raw_text(payload.get("article-number")),
            texts([journal.get("issn"), journal.get("essn")]) if indexed else texts(payload.get("ISSN")))


def _reported_fields(payload: dict, route: dict) -> tuple:
    """Use reference metadata only for display. Never turn it into record metadata."""
    title = payload.get("title")
    if isinstance(title, list):
        title = " ".join(_raw_text(part) for part in title)
    title = norm_title(_raw_text(title))
    platform = any(key in payload for key in _PLATFORM_IDS.values())
    year = _reported_year(payload, platform)
    authors, journal, *details = _reported_citation(payload, platform)
    original = title, year, journal
    if not platform and route.get("kind") == "references" and route.get("direction") == "backward":
        if route.get("provider") == "crossref" and "source" not in payload:
            if "title" not in payload:
                title = norm_title(_raw_text(payload.get("article-title")))
            if "container-title" not in payload:
                journal = _raw_text(payload.get("journal-title"))
            if not {"issued", "published", "pubYear"}.intersection(payload):
                value = _raw_text(payload.get("year"))
                if re.fullmatch(r"[1-9][0-9]{3}", value):
                    year = value
        elif route.get("provider") == "europepmc" and payload.get("source") == "MED":
            value = payload.get("pubYear")
            if not year and type(value) is int and 1000 <= value <= 9999:
                year = str(value)
            if "journalInfo" not in payload:
                journal = _raw_text(payload.get("journalAbbreviation"))
    return title, year, (authors, journal, *details), original != (title, year, journal)


def index_notice_ids(provenance: dict) -> set[str]:
    return {link["candidate_id"] for link in provenance["observations"]
            if isinstance((obs := link["observation"]).get("payload"), dict)
            and any(obs["payload"].get(key + "_hold") == "notice" for key in ("openaire", "doaj", "dblp"))}


def _title_character(char: str) -> str:
    labels = {"": "题名结束", " ": "普通空格", "\xa0": "不换行空格", "\u200b": "零宽空格",
              "-": "连字符", "–": "短破折号", "−": "数学减号", ".": "句点"}
    if char.isascii() and char.isalnum():
        return f"“{char}”"
    return labels[char] if char in labels else f"U+{ord(char):04X}"


def _title_difference_hints(provenance: dict) -> dict[int, str]:
    """Describe raw observations, without changing the displayed title or deciding equivalence."""
    ids = {c["candidate_id"] for c in provenance["candidates"]
           if "title" in c["conflicts"] or "title" in c["computed_conflicts"]}
    if not ids:
        return {}
    groups = defaultdict(list)
    for i, link in enumerate(provenance["observations"]):
        if link["record_index"] is not None or link["candidate_id"] not in ids:
            continue
        payload = link["observation"].get("payload")
        title = payload.get("title") if isinstance(payload, dict) else None
        if isinstance(title, list) and len(title) == 1:
            title = title[0]
        groups[link["candidate_id"]].append((i, _raw_text(title)))
    hints = {}
    for group in groups.values():
        titles = [title for _, title in group]
        if len(titles) < 2 or not all(t.strip() for t in titles):
            continue
        # The lexicographic extremes share the common prefix of the whole group.
        low, high = min(titles), max(titles)
        if low == high:
            continue
        pos = next((i for i, (a, b) in enumerate(zip(low, high)) if a != b), len(low))
        for i, title in group:
            label = _title_character(title[pos:pos + 1])
            hints[i] = f"该组原始题名从第 {pos + 1} 位开始不同，本条此处为{label}。"
    return hints


def write_import_issues(out: Path, provenance: dict) -> dict:
    """Show raw bibliographic hints for the gaps before screening, never mint records or approvals."""
    conflicts = {item["candidate_id"]: " | ".join(sorted(set(item["conflicts"]) | set(item["computed_conflicts"])))
                 for item in provenance["candidates"]}
    alerts = index_notice_ids(provenance)
    title_hints = _title_difference_hints(provenance)
    issues = Counter()

    def rows():
        for field in ("observations", "original_unresolved_references"):
            for index, value in enumerate(provenance[field]):
                link = value if isinstance(value, dict) else {}
                if field == "observations" and link["record_index"] is not None:
                    continue
                item = link["observation"] if field == "observations" else link
                candidate_id = link["candidate_id"] if field == "observations" else ""
                payload = item.get("payload") if isinstance(item.get("payload"), dict) else {}
                route = item.get("route") if isinstance(item.get("route"), dict) else {}
                title, year, citation, from_reference = _reported_fields(payload, route)
                source = _raw_text(payload.get("source"))
                provider = _raw_text(route.get("provider"))
                hold = _raw_text(payload.get(provider + "_hold")) if provider in ("openaire", "doaj", "dblp") else ""
                if candidate_id in alerts:
                    issue, advice = _INDEX_HOLDS["notice"]
                elif hold in _INDEX_HOLDS:
                    issue, advice = _INDEX_HOLDS[hold]
                elif link.get("unresolved_reason") == "withheld_conflicting_candidate":
                    issue, advice = "书目信息冲突", "按候选编号对照各来源，核对年份、版本和标识符。"
                    fields = conflicts.get(candidate_id, "").split(" | ")
                    hints = [v for k, v in CONFLICT_FIELDS.items() if k in fields]
                    if "author_count" in fields:
                        hints.append("作者条目数")
                    if hints:
                        advice = "按候选编号对照各来源，重点核对" + "、".join(hints) + "。"
                    if field == "observations":
                        advice += title_hints.get(index, "")
                elif provider == "crossref" and payload.get("title") == [""] and payload.get("original-title"):
                    issue, advice = "论文题名缺失", "仅有原语种题名。按 DOI 回查论文与期刊卷期，再核对题名。"
                elif item.get("reason") == "crossref_component_without_title":
                    issue, advice = "无题名组件", "检查是否为图、表或附件，另查对应的论文。"
                elif item.get("reason") == "crossref_project_grant":
                    issue, advice = "资助项目", "来源只提供了项目题名。可另查对应论文。"
                elif item.get("reason") == "europepmc_patent_without_title":
                    number = _raw_text(payload.get("id"))[:80]
                    issue, advice = "无题名专利", f"按 Europe PMC 专利编号 {number} 核对原始记录。"
                elif route.get("kind") == "seed":
                    issue, advice = "起始标识符", "起始标识符本身不是完整书目，请核对对应的检索结果。"
                else:
                    issue, advice = "未能导入", "检查原始条目的标识符、题名和字段格式。"
                if from_reference:
                    advice += "所列引文信息尚未核实。"
                related = payload.get(provider + "_doi_hints") if hold else None
                related = " | ".join(_raw_text(d) for d in related) if isinstance(related, list) else ""
                issues[issue] += 1
                yield dict(zip(_IMPORT_HEADERS, (
                    issue, advice, conflicts.get(candidate_id, ""), title,
                    year, _raw_text(payload.get("doi")) or _raw_text(payload.get("DOI")),
                    _raw_text(payload.get("id" if source == "MED" else "pmid")),
                    source or _raw_text(route.get("provider")), candidate_id, f"{field}[{index}]",
                    *citation, _raw_text(payload.get("pmcid")),
                    _raw_text(payload.get(_PLATFORM_IDS[provider])) if provider in _PLATFORM_IDS else "", related,
                ), strict=True))

    path = out / "import_issues.csv"
    _write_csv(path, rows(), _IMPORT_HEADERS)
    return {"file": path.name, "rows": sum(issues.values()), "by_issue": dict(issues)}
