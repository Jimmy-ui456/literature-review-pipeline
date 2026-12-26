"""Compare an original exchange file with a manager re-export, without changing either."""
from __future__ import annotations

import argparse
import json
import re
import unicodedata
from collections import Counter
from html import escape
from itertools import chain, groupby
from pathlib import Path
from typing import NamedTuple

from .candidate_diff import _AMBIGUOUS, _identifiers, _links
from .core import (CITATION_LABELS, ID_ONLY_SEPARATE, SEPARATION_REASONS, VERSION_TYPES,
                   _repeated_library_entry, citation_conflicts, title_key)
from .endnote_citations import verify_review_export, write_citations
from .library_import import FIELD_CHECKS, LibraryKeywordHints, _title_digest, read_for_check
from .models import MERGED_AUTHOR_CONFLICT, MERGED_CITATION_CONFLICT, BibliographyRow, Record
from .outputs import _atomic_write_text, _write_csv
from .reference_types import work_types
from .review_overview import _STYLES
from .search_fields import KEYWORD_GROUPING, SearchFieldAudit

_FIELDS = {
    "doi": "DOI", "pmid": "PMID", "pmcid": "PMCID", "title": "题名", "authors": "作者及顺序", "year": "年份",
    "journal": "刊名或来源", "volume": "卷", "issue": "期", "pages": "页码", "publication_types": "文献类型",
    "publisher": "出版方", "article_number": "文章编号", "standard_numbers": "ISBN 或 ISSN",
}
_COLUMNS = ["结果", "原文件序号", "导回序号", "原题名", "导回题名", "原 DOI", "导回 DOI", "原 PMID", "导回 PMID",
            "核对项", "原值", "导回值"]
_VERSION_CHANGES = {"only_original": "仅原文件有", "only_returned": "仅导回有", "changed": "两边标记不同"}


def _version_change(old, new) -> str:
    """A missing export field is not evidence that the notice was withdrawn."""
    if old == new:
        return ""
    if not new:
        return "only_original"
    return "changed" if old else "only_returned"


def write_field_checks(out: Path, info: dict) -> int:
    """List conflicting fields in imported candidates without copying private metadata."""
    flagged = []
    for i, part in enumerate(info.get("files", [info]), 1):
        for group, key, label, message in FIELD_CHECKS:
            if positions := part.get(group, {}).get(key):
                flagged.append((i, label, message, positions))
    if not flagged:
        return 0
    rows = ({"文件序号": i, "文件内序号": number, "核对项": label, "需要核对": message}
            for i, label, message, positions in flagged for number in positions)
    _write_csv(out / "library_field_checks.csv", rows, ["文件序号", "文件内序号", "核对项", "需要核对"])
    return sum(len(positions) for _, _, _, positions in flagged)


def _value(rec: Record | BibliographyRow, key: str):
    value = getattr(rec, key)
    if key == "standard_numbers":
        return tuple(sorted(re.sub(r"[\s-]", "", number).upper() for number in value))
    if isinstance(value, list):
        return tuple(_normalize(v) for v in value)
    text = _normalize(value)
    if key == "pages":
        text = re.sub(r"(?<=\d)\s*(?:--?|[–−])\s*(?=[A-Za-z]*\d)", "-", text)
    return text


def _normalize(text: str) -> str:
    return " ".join(unicodedata.normalize("NFC", text).split())


def _display(value) -> str:
    return " | ".join(value) if isinstance(value, tuple) else value


_BASIS = {"identifier": "编号", "metadata": "书目信息", "sparse": "信息不足", "single": "单条"}


class LibraryGroup(NamedTuple):
    number: int
    basis: str
    missing_ids: int
    priority_reason: str = ""

    @property
    def label(self) -> str:
        return _BASIS[self.basis]


def _merge_basis(rec: Record, originals: dict[str, Record]) -> str:
    if len(rec.source_ids) == 1:
        return "single"
    result = "identifier"
    for source in rec.source_ids:
        row = originals[source]
        if not (row.doi or row.pmid):
            if not (row.authors and row.year):
                return "sparse"
            result = "metadata"
    return result


def _position(source: str) -> tuple[str, str]:
    # Single-file imports have stable format:row IDs. Batches use format:file:row.
    prefix, entry = source.rsplit(":", 1)
    return prefix.partition(":")[2] or "1", entry


def _priority_reason(rec: Record, originals: dict[str, Record]) -> str:
    """Rank unconfirmed joins using the original inputs, never enriched fields."""
    rows = [originals[key] for key in rec.source_ids]
    reasons = []
    if MERGED_CITATION_CONFLICT in rec.processing_warnings:
        labels = [CITATION_LABELS[key] for key in citation_conflicts(rows)]
        reasons.append("、".join(labels) + "不一致" if labels else MERGED_CITATION_CONFLICT)
    if _repeated_library_entry(rows):
        reasons.append("同一文件中有多条记录且编号不全")
    if MERGED_AUTHOR_CONFLICT in rec.processing_warnings:
        reasons.append(MERGED_AUTHOR_CONFLICT)
    elif len({_value(row, "authors") for row in rows if row.authors}) > 1:
        reasons.append("作者名单、写法或顺序不同")
    return "、".join(reasons)


def _original_row(row: Record, group: LibraryGroup) -> dict:
    file_no, entry = _position(row.source_ids[0])
    return {"合并组": group.number, "合并依据": group.label, "文件序号": file_no, "文件内序号": entry,
            "作者及顺序": " | ".join(row.authors), "题名": row.title, "DOI": row.doi, "PMID": row.pmid,
            "年份": row.year, "刊名或来源": row.journal, "卷": row.volume, "期": row.issue,
            "页码": row.pages, "文章编号": row.article_number, "文献类型": " | ".join(row.publication_types)}


def _library_rows(info: dict, originals: dict[str, Record], merged: list[Record], retained: list[Record],
                  groups: dict[int, LibraryGroup]):
    """List each input once. Count a merged work only once per contributing file."""
    files = info.get("files", [])
    counts = info["merge_basis"] = dict.fromkeys(_BASIS, 0)
    selected = {id(r) for r in retained}
    for part in files:
        part.update(exclusive=0, shared=0, retained=0)
    for rec in merged:
        group = groups[id(rec)]
        counts[group.basis] += 1
        reason = next((w for w in rec.processing_warnings if w in SEPARATION_REASONS), "")
        indices = {int(_position(key)[0]) for key in rec.source_ids} if files else set()
        category = "exclusive" if len(indices) == 1 else "shared"
        kept = id(rec) in selected
        for index in indices:
            files[index - 1][category] += 1
            files[index - 1]["retained"] += int(kept)
        for key in rec.source_ids:
            yield {**_original_row(originals[key], group),
                   "来源范围": "单文件" if not files else "独有" if len(indices) == 1 else "重叠",
                   "保留为候选": "是" if kept else "否", "分开保留原因": reason}


def _field_varies(rows: list[Record], key: str) -> bool:
    if key == "publication_types":
        return len({kind for row in rows for kind in work_types(row.publication_types)}) > 1
    return len({_value(row, key) for row in rows if getattr(row, key)}) > 1


def _title_hint(rows: list[Record]) -> tuple[int, str]:
    """Describe visible differences, without inferring identity from a matching title."""
    ids = ["多个 " + _FIELDS[key] for key in ("doi", "pmid") if _field_varies(rows, key)]
    if ids:
        return 3, "、".join(ids) + "，请分开核对版本"
    fields = ("authors", "year", "journal", "volume", "issue", "pages", "article_number",
              "publication_types", "publisher", "standard_numbers")
    changed = [key for key in fields if _field_varies(rows, key)]
    if changed:
        return 2, "、".join(_FIELDS[key] for key in changed) + "有差异，请查原文"
    if any(not r.authors or not r.year for r in rows):
        return 1, "有题录缺少作者或年份，请查原文"
    return 0, "作者和年份相同，仍需核对编号和原文"


def _write_title_checks(out: Path, info: dict, originals: dict[str, Record], merged: list[Record],
                        retained: list[Record], groups: dict[int, LibraryGroup]) -> None:
    """Keep unnumbered rows beside their title peers, once per input, never once per pair."""
    pending = {}
    for rec in merged:
        if ID_ONLY_SEPARATE in rec.processing_warnings:
            key = title_key(rec.title)
            if any(c.isalnum() for c in key):
                pending.setdefault(key, [])
    if not pending:
        return
    for rec in merged:
        if (peers := pending.get(title_key(rec.title))) is not None:
            peers.append(rec)
    sets = []
    for peers in pending.values():
        if len(peers) > 1:
            sources = [originals[k] for rec in peers for k in rec.source_ids]
            rank, hint = _title_hint(sources)
            sets.append((rank, hint, peers))
    if not sets:
        return
    selected = {id(rec) for rec in retained}

    def rows():
        for number, (_, hint, peers) in enumerate(sorted(sets, key=lambda item: item[0]), 1):
            for rec in peers:
                for key in rec.source_ids:
                    source = originals[key]
                    yield {"同题对照组": number, "核对提示": hint, "保留为候选": "是" if id(rec) in selected else "否",
                           **_original_row(source, groups[id(rec)]), "出版方": source.publisher,
                           "ISBN 或 ISSN": " | ".join(source.standard_numbers)}

    _write_csv(out / "library_title_checks.csv", rows(),
               ["同题对照组", "核对提示", "合并组", "文件序号", "文件内序号", "题名", "DOI", "PMID",
                "作者及顺序", "年份", "刊名或来源", "卷", "期", "页码", "文章编号", "文献类型",
                "出版方", "ISBN 或 ISSN", "合并依据", "保留为候选"])
    info["title_checks"] = {"sets": len(sets), "records": sum(len(peers) for _, _, peers in sets),
                            "source_rows": sum(len(r.source_ids) for _, _, peers in sets for r in peers),
                            "different_ids": sum(rank == 3 for rank, _, _ in sets)}


def _write_keyword_hints(out: Path, hints: LibraryKeywordHints, originals: dict[str, Record],
                         merged: list[Record], retained: list[Record], groups: dict[int, LibraryGroup]) -> dict:
    """List missed groups only. No tag becomes a searchable abstract or a new candidate."""
    selected = {id(rec) for rec in retained}
    counts = dict(checked=hints.checked, groups=0, entries=0)

    def rows():
        for rec in merged:
            # Exclude notices, already retained papers and title/abstract
            # matches, including hits from another record in the group.
            if id(rec) in selected or rec.relevance_status != "out_of_scope":
                continue
            matched = []
            for key in rec.source_ids:
                file_no, entry = map(int, _position(key))
                if (file_no, entry) in hints.by_entry:
                    matched.append((file_no, entry, key))
            if matched:
                counts["groups"] += 1
                counts["entries"] += len(matched)
            for file_no, entry, key in sorted(matched):
                row = originals[key]
                terms = hints.by_entry[file_no, entry]
                yield {"合并组": groups[id(rec)].number, "文件序号": file_no, "文件内序号": entry,
                       "命中检索词": " | ".join(terms), "题名": row.title, "DOI": row.doi, "PMID": row.pmid,
                       "作者及顺序": " | ".join(row.authors), "年份": row.year, "刊名或来源": row.journal}

    stream = rows()
    if first := next(stream, None):
        _write_csv(out / "library_keyword_hints.csv", chain((first,), stream), list(first))
    return counts


def write_library_coverage(out: Path, info: dict, raw: list[Record], merged: list[Record],
                           retained: list[Record], *,
                           keyword_hints: LibraryKeywordHints | None = None) -> dict[int, LibraryGroup]:
    """Keep group numbers stable when the queue sorts the same records by review priority."""

    originals = {r.source_ids[0]: r for r in raw}
    groups = {}
    for number, rec in enumerate(merged, 1):
        missing = sum(not (originals[k].doi or originals[k].pmid) for k in rec.source_ids)
        check = missing or any(reason in rec.processing_warnings
                               for reason in (MERGED_CITATION_CONFLICT, MERGED_AUTHOR_CONFLICT))
        reason = _priority_reason(rec, originals) if check and len(rec.source_ids) > 1 else ""
        groups[id(rec)] = LibraryGroup(number, _merge_basis(rec, originals), missing, reason)
    _write_title_checks(out, info, originals, merged, retained, groups)
    if keyword_hints is not None:
        info["keyword_hints"] = _write_keyword_hints(out, keyword_hints, originals, merged, retained, groups)
    info["priority_merges"] = sum(bool(g.priority_reason) for g in groups.values())
    if info["priority_merges"]:
        checks = ({"优先核对原因": group.priority_reason, **_original_row(originals[key], group),
                   "ISSN/ISBN": " | ".join(originals[key].standard_numbers)}
                  for rec in merged if (group := groups[id(rec)]).priority_reason for key in rec.source_ids)
        _write_csv(out / "library_merge_checks.csv", checks,
                   ["合并组", "优先核对原因", "文件序号", "文件内序号", "题名", "DOI", "PMID",
                    "作者及顺序", "年份", "刊名或来源", "卷", "期", "页码", "文章编号", "文献类型", "合并依据", "ISSN/ISBN"])
    _write_csv(out / "library_records.csv", _library_rows(info, originals, merged, retained, groups),
               ["合并组", "合并依据", "文件序号", "文件内序号", "来源范围", "保留为候选", "题名", "DOI", "PMID",
                "年份", "刊名或来源", "卷", "期", "页码", "文章编号", "文献类型", "分开保留原因", "作者及顺序"])
    if files := info.get("files"):
        columns = {"文件序号": "index", "格式": "format", "文件条数": "entries", "已导入": "imported",
                   "未导入": "skipped", "仅见于本文件": "exclusive", "也见于其他文件": "shared",
                   "筛选保留": "retained", "内容相同的前一文件": "duplicate_of", "SHA-256": "sha256"}
        _write_csv(out / "library_sources.csv",
                   ({name: f.get(key, "") for name, key in columns.items()} for f in files), list(columns))

    different = 0

    def differences():
        nonlocal different
        for rec in merged:
            if len(rec.source_ids) < 2:
                continue
            observations = [originals[key] for key in rec.source_ids]
            seen_difference = False
            for key in ("title", "authors", "journal", "volume", "issue", "pages", "publisher", "article_number",
                        "publication_types"):
                if not _field_varies(observations, key):
                    continue
                if not seen_difference:
                    different += 1
                    seen_difference = True
                for row in observations:
                    value = getattr(row, key)
                    if not value:
                        continue
                    file_no, entry = _position(row.source_ids[0])
                    yield {"合并组": groups[id(rec)].number, "文件序号": file_no, "文件内序号": entry,
                           "DOI": row.doi, "PMID": row.pmid, "题名": row.title, "核对项": _FIELDS[key],
                           "书目原值": " | ".join(value) if isinstance(value, list) else value}

    rows = differences()
    if first := next(rows, None):
        _write_csv(out / "library_field_changes.csv", chain((first,), rows), list(first))
    info["differing_records"] = different
    return groups


def _row(state, left=None, right=None, reason="", old="", new="") -> dict:
    return dict(zip(_COLUMNS, (
        state, left.position if left else "", right.position if right else "",
        left.title if left else "", right.title if right else "",
        left.doi if left else "", right.doi if right else "", left.pmid if left else "", right.pmid if right else "",
        reason, _display(old), _display(new),
    ), strict=True))


def _difference(original: list[BibliographyRow], returned: list[BibliographyRow], counts: dict,
                original_info: dict, returned_info: dict, skipped_titles: dict[bytes, int] | None = None,
                search: SearchFieldAudit | None = None):
    """Compare unique reciprocal identifiers. A title is a diagnostic hint only."""
    first, second = ([_identifiers(r) for r in batch] for batch in (original, returned))
    forward, reverse = _links(first, second), _links(second, first)
    url_only = {field: (set(original_info.get(f"{field}_url_only_rows", ())),
                        set(returned_info.get(f"{field}_url_only_rows", ())))
                for field in ("doi", "pmid")}
    internal_checks = [
        (label, message, set(original_info.get(group, {}).get(key, ())),
         set(returned_info.get(group, {}).get(key, ())))
        for group, key, label, message in FIELD_CHECKS
        if group in original_info or group in returned_info
        if not (search is not None and group == "xml_review_rows" and key == "abstract")
    ]
    # Build title indexes only when an identifier had no match. Count every
    # occurrence on each side, including rows already linked by identifier.
    if None in forward:
        originals = Counter(_normalize(r.title) for r in original)
        titles = Counter()
        unique = {}
        for j, record in enumerate(returned):
            title = _normalize(record.title)
            titles[title] += 1
            if titles[title] == 1:
                unique[title] = j
            else:
                unique.pop(title, None)
    hints = set()
    paired = set()
    for i, j in enumerate(forward):
        before = original[i]
        # A full-text identifier can reveal conflicts and duplicates, but
        # cannot by itself authorize pairing two library records.
        if before.pmcid and not (before.doi or before.pmid):
            counts["unresolved"] += 1
            yield _row("需核对编号", before, reason="只有 PMCID，缺少 DOI 和 PMID", old=before.pmcid)
        elif j is None:
            title = _normalize(before.title)
            skipped = skipped_titles.get(_title_digest(title)) if skipped_titles else None
            if skipped is not None:
                # Even a uniquely located hint is not a match. Never borrow
                # an identifier or a citation number from the rejected row.
                counts["unresolved"] += 1
                reason = "导回文件有同题名记录读取异常，仅供核对"
                if skipped and originals[title] == 1 and not titles[title]:
                    reason = f"导回第 {skipped} 条同题名但读取异常，仅供核对"
                yield _row("需核对编号", before, reason=reason)
            elif titles[title]:
                counts["unresolved"] += 1
                k = unique.get(title)
                if originals[title] == 1 and k is not None and (reverse[k] is None or not second[k]):
                    # Present both identifiers as a hint. Count neither record
                    # as matched and never use this hint to approve a paper.
                    hints.add(k)
                    other = returned[k]
                    for field in ("doi", "pmid", "pmcid"):
                        a, b = getattr(before, field), getattr(other, field)
                        if a != b:
                            yield _row("需核对编号", before, other, f"同题名，仅供核对 {_FIELDS[field]}", a, b)
                else:
                    yield _row("需核对编号", before, reason="有同题名条目，编号变化或丢失")
            else:
                counts["missing"] += 1
                yield _row("原条目未找到", before, reason="导回文件中找不到对应编号")
        elif j == _AMBIGUOUS or reverse[j] != i:
            counts["unresolved"] += 1
            reason = "编号冲突、重复或不能一一对应" if first[i] else "缺少 DOI 和 PMID"
            yield _row("需核对编号", before, reason=reason)
        elif before.pmcid and not any(key in first[i] and key in second[j] for key in ("DOI", "PMID")):
            counts["unresolved"] += 1
            yield _row("需核对编号", before, reason="仅 PMCID 相同，未找到共同的 DOI 或 PMID", old=before.pmcid)
        else:
            paired.add(j)
            after = returned[j]
            changed = False
            for field, label in _FIELDS.items():
                if getattr(before, field) == getattr(after, field):
                    continue
                old, new = _value(before, field), _value(after, field)
                if old != new:
                    changed = True
                    if field == "standard_numbers":
                        # Compact and sort only for comparison. Preserve the
                        # recognized spellings in the user's side-by-side view.
                        old, new = tuple(before.standard_numbers), tuple(after.standard_numbers)
                    row = _row("字段变化", before, after, label, old, new)
                    if field == "publication_types":
                        versions = ({kind.casefold() for kind in kinds} & VERSION_TYPES for kinds in (old, new))
                        row["_version"] = _version_change(*versions)
                    yield row
            if before.notice_labels != after.notice_labels:
                changed = True
                row = _row("字段变化", before, after, "PubMed 关联通知", before.notice_labels, after.notice_labels)
                row["_version"] = _version_change(before.notice_labels, after.notice_labels)
                yield row
            left_no, right_no = before.position, after.position
            if search is not None:
                for label, old, new in search.differences(left_no, right_no):
                    changed = True
                    yield _row("字段变化", before, after, label, old, new)
            for field, (before_urls, after_urls) in url_only.items():
                if not getattr(before, field) or getattr(before, field) != getattr(after, field):
                    continue
                label = _FIELDS[field]
                old = "仅网址" if left_no in before_urls else f"{label} 字段"
                new = "仅网址" if right_no in after_urls else f"{label} 字段"
                if old != new:
                    changed = True
                    yield _row("字段变化", before, after, f"{label} 存放位置", old, new)
            for label, message, old_rows, new_rows in internal_checks:
                old = message if left_no in old_rows else ""
                new = message if right_no in new_rows else ""
                if old or new:
                    changed = True
                    yield _row("字段变化", before, after, label, old, new)
            counts["changed" if changed else "exact"] += 1
    for j, after in enumerate(returned):
        if j not in paired:
            counts["unpaired_returned"] += 1
            if j not in hints:
                yield _row("导回条目未配对", right=after, reason="请核对多余、重复或缺失的编号")


_BRACES = "题名仅差外层花括号"
_PRIORITY = ("读取异常", "需核对编号", "原条目未找到", "导回条目未配对", "DOI", "PMID",
             "PMCID", "PubMed 关联通知", "PMID 来源", "DOI 存放位置", "PMID 存放位置")


def _category(row: dict) -> str:
    """Group display differences only. Keep every comparison and CSV row intact."""
    if row["结果"] != "字段变化":
        return row["结果"]
    if row["核对项"] == "题名":
        old, new = row["原值"], row["导回值"]
        if new == "{" + old + "}" or old == "{" + new + "}":
            return _BRACES
    return row["核对项"]


def _search_report(summary: dict | None) -> str:
    if summary is None:
        return ("<p>本次未比较摘要和书目关键词。如需检查换库后有没有遗漏，"
                "请勾选“同时核对摘要和书目关键词”或使用 <code>--check-search-fields</code>。</p>")
    pairs = summary["compared_pairs"]
    if not pairs:
        return "<section><h2>摘要和书目关键词</h2>没有可唯一配对的条目，无法比较。请先核对编号。</section>"
    labels = (("only_original", "仅原文件有"), ("changed", "内容有变"), ("uncertain", "读不完整或有冲突"),
              ("only_returned", "仅导回有"), ("empty_both", "两份都未见"), ("same", "都有且一致"))
    rows = []
    for key, label in labels:
        rows.append(f'<tr><th scope="row">{label}</th><td>{summary["abstract"][key]:,}</td>'
                    f'<td>{summary["keywords"][key]:,}</td></tr>')
    if grouping := summary["keywords"]["grouping"]:
        rows.append(f'<tr><th scope="row">关键词分隔待查</th><td>—</td><td>{grouping:,}</td></tr>')
    return f"""<section><h2>摘要和书目关键词</h2>
<p>按 DOI 或 PMID 唯一配对 {pairs:,} 条，其中 {summary["changed_pairs"]:,} 条的摘要或关键词需要核对。
同一条可以两项都有变化。</p>
<table><thead><tr><th scope="col">配对结果</th><th scope="col">摘要</th><th scope="col">书目关键词</th></tr></thead>
<tbody>{''.join(rows)}</tbody></table>
<p>先看“仅原文件有”。请在文献软件里确认是否选了导出摘要和关键词，再核对原条目。
两份都未见的字段无法验证。关键词忽略重复和顺序，分隔方式不同也可能触发提示。</p>
<small>报告不列摘要和标签原文。打开差异明细，在“核对项”中查找“摘要”或“书目关键词”，用序号回查。</small></section>"""


def _report(result: dict, examples: dict[str, dict]) -> str:
    n = result["counts"]
    skipped = result["original"]["skipped"] + result["returned"]["skipped"]
    heading = "已核对的书目字段一致" if result["status"] == "matched" else "有条目需要回查"
    citation_html = ""
    if citation := result.get("endnote_citations"):
        if citation["status"] == "blocked":
            citation_html = "<section><h2>未生成 Word 临时引文</h2><p>" + escape(citation["reason"]) + "</p>"
            if citation.get("issues"):
                items = "".join(f"<li>共 {issue['count']:,} 条，第一处在导回第 {issue['first']:,} 条。"
                                f"{escape(issue['reason'])}。</li>" for issue in citation["issues"])
                citation_html += (f"<ul>{items}</ul><p>导回序号按 XML 中的条目顺序从 1 开始，包含跳过的条目。</p>"
                                  '<nav><a href="endnote_citation_issues.csv">查看全部记录号问题</a></nav>')
            citation_html += "</section>"
        else:
            citation_html = f"""<section><h2>EndNote 临时引文</h2>
<p>已生成 {citation['written']:,} 条，另有 {citation['manual']:,} 条需在 EndNote 中手动插入。</p>
<nav><a href="endnote_citations.csv">打开临时引文表</a></nav>
<p>仅适用于刚才导出的同一文献库、默认记录号和大括号设置。请先把一条“临时引文”粘贴到 Word 测试文档，
用 EndNote 插件更新引用和参考文献，再核对题名与 DOI。同步、复制或换库后请重新导出核对。
这些文本尚未转换成 Word 引用域。</p></section>"""
    cards = "".join(f"<div><b>{n[key]:,}</b>{name}</div>" for key, name in (
        ("exact", "字段一致"), ("changed", "字段变化"), ("missing", "未找到"), ("unresolved", "需核对编号")))
    differences = result["difference_counts"]
    guidance = ""
    if checks := result.get("version_checks"):
        detail = "，".join(f"{label} {checks[key]:,} 处" for key, label in _VERSION_CHANGES.items() if checks.get(key))
        guidance += (f'<p><strong>先核对 {checks["records"]:,} 条记录的通知或版本标记。</strong>'
                     f'已配对的书目中，{detail}。同一条可能涉及多处变化。'
                     '请在明细表筛选“版本核对”列。导出文件没带出标记，仍要查原始记录和发布方的最新通知。</p>')
    if skipped:
        guidance += "<p>先处理读取异常。部分未找到的记录可能出现在未读入的条目中，请按原文件和导回文件的序号核对。</p>"
    if _BRACES in differences:
        only = result["brace_only_records"]
        guidance += (f'<p>字段变化中，{n["changed"] - only:,} 条有其他差异，'
                     f'{only:,} 条仅题名外层花括号不同。请按明细表的“核对顺序”从 1 到 3 查看，'
                     '只差花括号也需要确认。</p>')
    if KEYWORD_GROUPING in differences:
        only = result["keyword_grouping_only_records"]
        guidance += (f"<p>有 {only:,} 条只需核对关键词分隔。按明细表的“核对顺序”先看 1 和 2，再看 3。"
                     "一个字段按逗号或分号拆开后与另一份的多项相同。标点也可能属于词本身，仍需核对。</p>")
    order = [key for key in _PRIORITY if key in differences]
    last = (_BRACES, KEYWORD_GROUPING)
    order.extend(k for k in differences if k not in _PRIORITY and k not in last)
    order.extend(k for k in last if k in differences)
    summary = "".join(f'<li><b>{differences[k]:,} 处</b>{escape(k)}</li>' for k in order)
    samples = []
    for key in order[:8]:
        row = examples[key]
        text = row["原题名"] or row["导回题名"]
        loc = "　".join(f"{label}第 {row[key]} 条" for label, key in
                       [("原文件", "原文件序号"), ("导回", "导回序号")] if row[key])
        detail = row["核对项"]
        if row["原值"] or row["导回值"]:
            detail += "　" + (row["原值"][:180] or "空") + " → " + (row["导回值"][:180] or "空")
        samples.append(f'<li><strong>{escape(loc)}　·　{escape(row["结果"])}</strong>'
                       f'<div>{escape(text[:160])}</div><small>{escape(detail)}</small></li>')
    if samples:
        sample_html = f"""<div class="cols"><section><h2>优先核对</h2>
<p>先看读取和配对问题。每类选一处，最多显示 8 类。请在明细表核对其余记录。</p>
<ul>{''.join(samples)}</ul></section><section><h2>差异分布</h2>
<p>共 {sum(differences.values()):,} 处，按明细表行数统计。一条书目可能有多处变化。</p>
<ul>{summary}</ul><nav><a href="library_check.csv">查看全部差异</a></nav></section></div>"""
    else:
        sample_html = "<section>本次核对的书目字段未发现差异。</section>"
    return f"""<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'">
<title>文献库导入核对</title><style>{_STYLES}li,code{{overflow-wrap:anywhere}}
table{{width:100%;border-collapse:collapse;font-variant-numeric:tabular-nums}}
th,td{{padding:7px 4px;text-align:right;border-bottom:1px solid #dfe8e6}}
th:first-child{{text-align:left}}tbody th{{font-weight:400}}thead th{{color:#125951}}</style></head>
<body><main><header><small>文献管理　/　导入前后对照</small><h1>{heading}</h1>
<p>原文件 {result["original"]["entries"]:,} 条，导回文件 {result["returned"]["entries"]:,} 条。
下面按原文件中可读取的条目计数。</p><div class="metrics">{cards}</div></header>
<section><p>导回文件有 {n["unpaired_returned"]:,} 条无法唯一配对。两份文件合计 {skipped:,} 条读取异常。题名相同但编号不同的条目需人工核对。</p>
{guidance}<nav><a href="library_check.csv">查看差异明细</a><a href="library_check.json">查看文件校验值与统计</a></nav></section>
{citation_html}{_search_report(result.get("search_fields"))}{sample_html}<footer>按 DOI 或 PMID 双向唯一配对。同题名只作查找线索。
核对题名、作者顺序、年份、刊名或来源、卷期页码、文献类型、出版方、文章编号、ISBN 或 ISSN 及 DOI、PMID。PubMed 文件还会核对 PMCID 和所列关联通知。不会写入个人文献库或更改审核决定。
请在原软件中另行检查附件和 Word 引用。</footer></main></body></html>
"""


def compare_files(original: Path, returned: Path, out: Path, *, endnote_citations: bool = False,
                  check_search_fields: bool = False) -> dict:
    if original.samefile(returned):
        raise ValueError("请选择导入前的书目和从文献管理软件重新导出的另一份文件")
    if out.exists() and (not out.is_dir() or any(out.iterdir())):
        raise ValueError("请使用新的空输出目录")
    search = SearchFieldAudit() if check_search_fields else None
    before, first_info, first_issues = read_for_check(original, search_fields=search.original if search else None)
    if endnote_citations:
        verify_review_export(original, first_info)
    numbers = []
    skipped_titles = {}
    after, second_info, second_issues = read_for_check(
        returned, endnote_numbers=numbers if endnote_citations else None,
        skipped_titles=skipped_titles, search_fields=search.returned if search else None)
    counts = dict.fromkeys(("exact", "changed", "missing", "unresolved", "unpaired_returned"), 0)
    difference_counts = Counter()
    version_checks = Counter()
    examples = {}
    brace_only = 0
    grouping_only = 0

    def differences():
        for key, issues in (("原文件序号", first_issues), ("导回序号", second_issues)):
            for issue in issues:
                yield {**_row("读取异常", reason=issue["未导入原因"]), key: issue["文件内序号"]}
        yield from _difference(before, after, counts, first_info, second_info, skipped_titles, search)

    def rows():
        nonlocal brace_only, grouping_only
        # Differences for a single input pair are consecutive. Buffer only
        # that pair so its title and other changes share one review priority.
        for _, items in groupby(differences(), key=lambda row: (row["原文件序号"], row["导回序号"])):
            batch = [(_category(row), row) for row in items]
            version_changes = [row["_version"] for _, row in batch if row.get("_version")]
            if version_changes:
                version_checks["records"] += 1
                version_checks.update(version_changes)
            if version_changes or any(category in _PRIORITY for category, _ in batch):
                priority = "1 读取或编号"
            elif len(batch) == 1 and batch[0][0] == _BRACES:
                priority = "3 仅题名外层花括号"
                brace_only += 1
            elif len(batch) == 1 and batch[0][0] == KEYWORD_GROUPING:
                priority = "3 关键词分隔待查"
                grouping_only += 1
            else:
                priority = "2 核对书目字段"
            for category, row in batch:
                difference_counts[category] += 1
                examples.setdefault(category, row)
                change = row.pop("_version", "")
                yield {**row, "核对顺序": priority, "版本核对": _VERSION_CHANGES.get(change, "")}

    out.mkdir(parents=True, exist_ok=True)
    _write_csv(out / "library_check.csv", rows(), [*_COLUMNS, "核对顺序", "版本核对"])
    ok = counts["exact"] == first_info["entries"] == second_info["entries"]
    result = {"schema_version": 1, "status": "matched" if ok else "needs_review",
              "original": first_info, "returned": second_info, "counts": counts,
              "difference_counts": dict(difference_counts), "brace_only_records": brace_only}
    if version_checks:
        result["version_checks"] = dict(version_checks)
    if search is not None:
        result["search_fields"] = search.summary
        result["keyword_grouping_only_records"] = grouping_only
    if endnote_citations:
        result["endnote_citations"] = write_citations(
            out, after, numbers, matched=ok, problems=second_info.get("endnote_number_issues"))
    _atomic_write_text(out / "library_check.json", json.dumps(result, ensure_ascii=False, indent=2) + "\n")
    _atomic_write_text(out / "library_check.html", _report(result, examples))
    return result


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="在本地核对导入前后的书目，不连接或修改文献库。")
    parser.add_argument("--original", required=True, type=Path, help="导入前的 PubMed NBIB、EndNote XML、ENW、RIS 或 BibTeX 文件")
    parser.add_argument("--returned", required=True, type=Path, help="从软件重新导出的同一批条目")
    parser.add_argument("--out-dir", required=True, type=Path, help="新的空输出目录")
    parser.add_argument("--check-search-fields", action="store_true",
                        help="同时核对已配对条目的摘要和书目关键词。报告只列数量和变化，不列内容。")
    parser.add_argument("--endnote-citations", action="store_true",
                        help="核对通过后，按当前 EndNote 导回 XML 中的记录号生成 Word 临时引文表。")
    args = parser.parse_args(argv)
    try:
        result = compare_files(args.original, args.returned, args.out_dir, endnote_citations=args.endnote_citations,
                               check_search_fields=args.check_search_fields)
    except (ValueError, OSError) as exc:
        parser.exit(2, f"核对未完成。{exc}\n")
    print(json.dumps(result, ensure_ascii=False, indent=2))
    print(f"请打开 {(args.out_dir / 'library_check.html').resolve()}")
    if result["status"] != "matched":
        return 1
    return 0 if not args.endnote_citations or result["endnote_citations"]["status"] == "ready" else 1


if __name__ == "__main__":
    raise SystemExit(main())
