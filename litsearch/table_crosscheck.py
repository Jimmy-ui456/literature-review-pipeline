"""Compare local PDF and JATS readings. No online checks or changes to source values."""
from __future__ import annotations

import re
from collections import Counter, defaultdict
from io import BytesIO

from .core import norm_doi
from .models import Record
from .pdf_identity import (
    PdfIdentityHold, checked_first_page, duplicate_resolver_text, pdf_identity_issue, pdf_issue_code, plos_comparison_text,
)
from .pdf_regions import caption_label


_STATUS = {
    "unlabelled": "PDF 未能确定原表号",
    "no_label_match": "XML 没有对应的表号",
    "nonunique_label": "原表号重复或只提取到局部",
    "grid_mismatch": "行列、缺格或合并范围不同",
    "axis_reordered": "行名或列名次序不同，请检查原表",
    "outside_article": "XML 中的表格位于补充材料、附录或参考文献中",
    "matched": "表号和格子位置对应",
}
CELL_STATUS = {"same_text": "文字相同", "different": "文字不同", "unresolved": "需查原表",
               "spacing": "排版空格不同"}


_PRIMARY = {"research-article", "review-article", "brief-report", "case-report", "data-paper",
            "systematic-review", "article"}
_WIDTH = str.maketrans({n: n - 0xFEE0 for n in range(0xFF01, 0xFF5F)})
_PRINTED_DOI = re.compile(r"(?im)(?<![a-z])doi[ \t]*:[ \t]*(10\.[0-9]{4,9})[ \t]+/[ \t]+(\S+)[ \t]*\r?$")
_NAVIGATION = re.compile(
    r"(?m)^Cite This: ACS [^\r\n]{1,130}\r?\n[ \t]*Read Online\r?\nACCESS\r?\n[ \t]*Metrics & More\r?\n"
    r"[ \t]*Article Recommendations \*s[iı] (?P<link>Supporting Information)\r?\nABSTRACT:")


def _has_navigation_link(page, doi):
    """Inspect a local link annotation only. Never request it."""
    target = f"https://pubs.acs.org/doi/{doi}?goto=supporting-info&ref=pdf"
    if page.get("/Annots") is None:
        return False
    annotations = page["/Annots"]
    if not isinstance(annotations, list) or len(annotations) > 512:
        return False
    for ref in annotations:
        item = ref.get_object()
        if item.get("/Subtype") == "/Link" and "/A" in item:
            action = item["/A"]
            if action.get("/S") == "/URI" and action.get("/URI") == target:
                return True
    return False


def _comparison_opening(text, page, doi, kind):
    """Recognize specific printed forms without changing a quote or the PDF verification policy."""
    notes = []
    normalized = _PRINTED_DOI.sub(r"DOI: \1/\2", text.translate(_WIDTH))
    if normalized != text:
        notes.append("核对首页时统一了全角字符或 DOI 分隔符两侧的排版空格。")
    normalized = plos_comparison_text(normalized, doi, notes)
    normalized = duplicate_resolver_text(normalized, page, doi, notes)
    if (kind == "research-article" and doi.startswith("10.1021/")
            and (nav := _NAVIGATION.search(normalized[:1500])) and _has_navigation_link(page, doi)):
        start, end = nav.span("link")
        normalized = normalized[:start] + " " * (end - start) + normalized[end:]
        notes.append("首页摘要上方有指向同一 DOI 的补充材料导航链接。请核对文件版本。")
    return normalized, notes


class OpeningIssue(ValueError):
    """Keep a safe reason for the reading list without copying PDF contents."""

    def __init__(self, message: str):
        self.issue = pdf_issue_code(message)
        super().__init__("PDF/XML comparison stopped. " + (message if self.issue else "Cannot confirm the opening page"))


def check_opening(pdf: bytes, info: dict) -> tuple[str, list[str]]:
    """Apply the project's conservative identity check to the same PDF bytes."""
    from pypdf import PdfReader

    title, doi = info.get("title"), norm_doi(info.get("doi"))
    if not title or not doi:
        raise ValueError("PDF/XML comparison requires a JATS title and DOI")
    kind = info.get("article_type", "").strip().casefold()
    if "article_type" in info and kind not in _PRIMARY:
        raise ValueError("PDF/XML comparison cannot confirm the article type")
    try:
        reader = PdfReader(BytesIO(pdf))
        page = reader.pages[0]
        first, notes = _comparison_opening(checked_first_page(reader, page), page, doi, kind)
        record = Record(title=title, doi=doi)
        issue = pdf_identity_issue(record, first, require_unique_doi=True, comparison_page=page,
                                   comparison_notes=notes)
    except PdfIdentityHold as exc:
        raise OpeningIssue(str(exc)) from exc
    except Exception as exc:
        raise ValueError("PDF/XML comparison cannot read the opening page") from exc
    if issue:
        raise OpeningIssue(issue)
    return doi, notes


def _label(value: str, *, xml=False) -> str:
    text = (value or "").strip().translate(_WIDTH)
    if xml and re.fullmatch(r"[0-9]{1,3}", text):
        return "table" + text
    label = caption_label(text)
    if not label or text[len(label):].strip() not in ("", ".", ":", "："):
        return ""
    key = "".join(label.split()).casefold()
    return re.sub(r"^(?:表|tab\.)(?=[0-9]{1,3}$)", "table", key)


def _anchors(table):
    if not table.get("cells") or any(None in row for row in table["grid"]):
        return {}
    return {(c["row"], c["column"], c["rowspan"], c["colspan"]): c for c in table["cells"]}


def _name_moved(left, right, *, check_permutation=False):
    """Check a whole-row permutation when requested, otherwise use only unique nonblank labels."""
    counts, other = Counter(left.values()), Counter(right.values())
    if check_permutation and counts == other:
        return left != right
    source = {v: i for i, v in left.items() if v and counts[v] == other[v] == 1}
    return any(v in source and source[v] != i for i, v in right.items())


def _body_lines(grid, axis, changed):
    """Use whole lines as order clues when the heading is printed as a formula."""
    rows = defaultdict(list)
    for pos in sorted(p for p in grid if p[axis] and p[1 - axis] in changed):
        text = _spacing(" ".join(grid[pos]["raw_text"].split()))
        rows[pos[1 - axis]].append((pos[axis], pos[2:], text))
    return [tuple(rows[i]) for i in sorted(changed)]


def _reordered(cells, others):
    """Reject contradictory positions. Never use layout clues to rewrite a cell."""
    for axis in (0, 1):
        positions = sorted(p for p in cells if p[axis] == 0)
        left, right = ([" ".join(grid[p]["raw_text"].split()) for p in positions] for grid in (cells, others))
        if left == right:
            continue
        if Counter(left) == Counter(right):
            return True
        # One edited heading or footnote need not obscure a swap elsewhere.
        a, b = ({p[1 - axis]: "".join(text.split()) for p, text in zip(positions, names, strict=True)}
                for names in (left, right))
        if _name_moved(a, b):
            return True
        changed = {i for i in a if i and a[i] != b[i]}
        if len(changed) >= 2:
            # Do not block a genuine difference in one measurement, or a
            # change of readings under labels that stayed in place.
            x, y = (_body_lines(grid, axis, changed) for grid in (cells, others))
            if x != y and Counter(x) == Counter(y):
                return True
    return False


def _subheadings_moved(pdf, xml):
    """Check only rows marked as headers in the XML, after matching all spans."""
    for row in xml.get("header_rows", ()):
        if not row:
            continue  # Already checked as the first axis.
        left, right = pdf["raw_matrix"][row], xml["raw_matrix"][row]
        if left == right:
            continue
        # A span continued from another cell has no label at this position.
        a, b = ({i: "".join(text.split()) for i, text in enumerate(names) if text is not None}
                for names in (left, right))
        if a != b and _name_moved(a, b, check_permutation=True):
            return True
    return False


def _spacing(text):
    """Relax only specific display gaps. Keep digits, signs and word boundaries separate."""
    text = re.sub(r" *([±()%]) *", r"\1", text)
    return re.sub(r"(?<=[A-Za-z]{2}) (?=\d)", "", text)


def _check(cell, other):
    pdf = cell.get("review_text", cell["raw_text"])
    xml = other.get("review_text", other["raw_text"])
    unknown = (not pdf.strip() or not xml.strip() or "check_jats_content" in other.get("review_flags", ())
               or "check_pdf_glyph" in cell.get("review_flags", ()))
    left, right = " ".join(pdf.split()), " ".join(xml.split())
    if unknown:
        status = "unresolved"
    elif left != right and _spacing(left) != _spacing(right):
        status = "different"
    elif other.get("review_flags") or cell.get("review_text") or other.get("review_text"):
        status = "unresolved"
    elif left != right:
        status = "spacing"
    else:
        status = "same_text"
    cell["xml_check"] = {"status": status, "text": xml, "cell_id": other["id"]}
    if status != "same_text":
        cell["status"] = "unresolved"
        flag = {"different": "check_xml_difference", "unresolved": "check_xml_notation",
                "spacing": "check_xml_spacing"}[status]
        cell.setdefault("review_flags", []).append(flag)
    return status


def _region_references(report, seen, xml):
    """Show the separately authored grid without creating PDF cells or coordinates."""
    for page in report["pages"]:
        for region in page.get("table_regions", ()):
            if (region.get("coordinates") != "pdf_points_top_left" or region.get("status") != "located_only"
                    or not region.get("label_bbox")):
                continue
            key = _label(region["label"])
            if not key or seen[key] != 1 or len(xml.get(key, ())) != 1:
                continue
            target = xml[key][0]
            if target.get("separate_context") or not _anchors(target):
                continue
            cells = []
            for item in target["cells"]:
                data = {field: item[field] for field in ("row", "column", "rowspan", "colspan", "id", "kind")}
                data.update(text=item.get("review_text", item["raw_text"]), flags=item.get("review_flags", []))
                cells.append(data)
            yield {"page": page["page"], "label": region["label"], "status": "unpaired_xml",
                   "source_label": target["source_label"], "source_id": target["source_id"],
                   "table_id": target["id"], "caption": (target.get("caption") or {}).get("raw_text", ""),
                   "footnotes": "\n".join(note["raw_text"] for note in target.get("notes", ())),
                   "rows": len(target["grid"]), "columns": len(target["grid"][0]), "cells": cells}


def compare_tables(report, article, doi, sha256, notes):
    """One printed label per side and a bijection of all anchors, including spans."""
    native = [t for t in report["tables"] if t["cells"] and t["method"].startswith("pdfplumber_")]
    labels = [_label(t.get("source_label")) if t.get("label_bbox") else "" for t in native]
    seen = Counter(labels)
    seen.update(_label(r["label"]) for p in report["pages"] for r in p.get("table_regions", ())
                if r.get("coordinates") == "pdf_points_top_left")
    xml = {}
    for target in article["tables"]:
        if key := _label(target.get("source_label"), xml=True):
            xml.setdefault(key, []).append(target)
    matched, counts, skipped = 0, Counter(), []
    for t, key in zip(native, labels):
        if not key:
            reason = "unlabelled"
        elif key not in xml:
            reason = "no_label_match"
        elif seen[key] != 1 or len(xml[key]) != 1 or t.get("partial_region"):
            reason = "nonunique_label"
        elif xml[key][0].get("separate_context"):
            reason = "outside_article"
        else:
            target = xml[key][0]
            cells, others = _anchors(t), _anchors(target)
            if not cells or cells.keys() != others.keys():
                reason = "grid_mismatch"
            elif _reordered(cells, others) or _subheadings_moved(t, target):
                reason = "axis_reordered"
            else:
                matched += 1
                t["xml_match"] = {"status": "matched", "source_label": target["source_label"],
                                  "source_id": target["source_id"], "table_id": target["id"]}
                counts.update(_check(cell, others[pos]) for pos, cell in cells.items())
                continue
        t["xml_match"] = {"status": reason}
        skipped.append({"page": t["page"], "id": t["id"], "reason": reason})
    report["xml_comparison"] = {
        "sha256": sha256, "doi": doi, "basis": "local_first_page_title_and_doi", "opening_notes": notes,
        "region_references": list(_region_references(report, seen, xml)),
        "native_tables": len(native), "matched_tables": matched, "skipped": skipped,
        "compared_cells": sum(counts.values()), "different": counts["different"],
        "spacing": counts["spacing"], "unresolved": counts["unresolved"], "same_text": counts["same_text"],
    }
    report["limitations"].append(
        "Only labels unique among the selected native PDF tables and the XML, with identical spans, are compared. "
        "Apparent swaps in headers, row 1 or column 1 stop pairing. Selected spacing differences "
        "are flagged separately. Any XML shown beside unparsed regions is a separate reference, not a "
        "reading from the PDF. Neither source is verified by this comparison.")


def comparison_text(summary):
    extra = reference_text(summary)
    if not summary["native_tables"]:
        return "没有可逐格对照的 PDF 文字层表格。" + extra
    return (f"全文 XML 对照 {summary['matched_tables']}/{summary['native_tables']} 张文字表，"
            f"共 {summary['compared_cells']} 格。文字不同 {summary['different']} 格，"
            f"空格不同 {summary['spacing']} 格，标注或空白待查 {summary['unresolved']} 格。" + extra)


def reference_text(summary):
    count = len(summary.get("region_references", ()))
    return f"另有 {count} 张同号 XML 表可单独查看，未逐格配对。" if count else ""


def skipped_text(item):
    return f"第 {item['page']} 页 {item['id']} 未对照，{_STATUS[item['reason']]}。"
