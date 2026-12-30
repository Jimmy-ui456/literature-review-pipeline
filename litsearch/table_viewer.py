"""Build a self-contained, read-only table review from an in-memory extraction."""
from __future__ import annotations

import base64
import hashlib
import io
import json
import math
import re
from collections import defaultdict

from .document_review import (_GROUPED, _SECTION, _SHARED, _article_context, _check_context, _display_flags, _page_overview,
                              _ranked_notes, _reading_notes, _selection_description, comparison_outcome)
from .jats_tables import JATS_SUFFIXES
from .ocr_layout import is_numeric_cell, page_box, page_size
from .table_area import area_pixels
from .table_crosscheck import CELL_STATUS, comparison_text, skipped_text


def _cell(row, col, value, bbox, flags, *, second=None, second_flags=(), paired_table=False):
    notes, order = _ranked_notes(row, col, flags, second_flags, paired_table=paired_table)
    if value is None or not value.strip():
        notes.append("未定位到内容，空格不能按零处理")
    result = {"r": row + 1, "c": col + 1, "value": value, "second": second, "order": order,
              "notes": notes, "source_box": bbox}
    if "check_ocr_difference" in flags and second is not None and value is not None and value != second:
        result["ocrDiff"] = "number" if _has_number(value, second) else "text"
    return result


def _has_number(left, right):
    """Prioritize possible readings for display only. Never parse or replace a value."""
    for text in (left, right):
        # Short units and exponents may be split by spaces or end in a superscript annotation.
        prefix = "".join(text.partition("〔")[0].split())
        if is_numeric_cell(prefix) or re.match(r"[<>≈=≤≥~±+−-]*[.,]?\d[\d.,]*[eE][+−-]?\d", prefix):
            return True
    return False


def _xml_preview(value, check):
    """A navigation hint only. Preserve both readings and every comparison status."""
    result = {"status": check["status"], "text": check["text"], "description": CELL_STATUS[check["status"]]}
    if check["status"] == "different" and _has_number(value, check["text"]):
        result["number"] = True
    return result


def _gap_boxes(reading):
    by_matrix = defaultdict(list)
    for key in ("unassigned_ink", "unassigned_rows"):
        for region in reading.get("table_detection", {}).get(key, ()):
            if region.get("bbox"):
                by_matrix[region["matrix"]].append(page_box(region["bbox"], reading))
    return by_matrix


def _paired_gaps(table, primary_index, page, regions):
    """Map a matched check table's warnings to the first reading's page coordinates."""
    if not regions:
        return []
    matches = {other.get("matrix", primary_index) for cell in table["cells"]
               if (other := cell.get("check_reading")) and other.get("review_flags")}
    if len(matches) != 1 or not (boxes := regions.get(matches.pop())):
        return []
    w, h = page_size(page["ocr"])
    width, height = page_size(page["ocr_check"])
    if min(w, h, width, height) <= 0 or abs(w * height / (h * width) - 1) > .01:
        return []
    return [[a * w / width, b * h / height, c * w / width, d * h / height] for a, b, c, d in boxes
            if 0 <= a < c <= width and 0 <= b < d <= height]


def _header_depth(table):
    # Later th rows can be section labels. Only use the leading run.
    rows = table["header_rows"]
    for i, row in enumerate(rows):
        if i != row:
            return i
    return len(rows)


def _groups(report):
    pages = {page["page"]: page for page in report["pages"]}
    gaps = {n: _gap_boxes(p.get("ocr") or {}) for n, p in pages.items()}
    check_gaps = {n: _gap_boxes(p.get("ocr_check") or {}) for n, p in pages.items()}
    next_matrix = defaultdict(int)
    for table in report["tables"]:
        if not table["cells"] or table["status"] == "untrusted":
            continue
        number = table["page"]
        ocr = table["method"].startswith("ocr_")
        reading = pages[number]["ocr"] if ocr else {}
        boxes = []
        if ocr:
            index = next_matrix[number]
            boxes = gaps[number][index] + _paired_gaps(table, index, pages[number], check_gaps[number])
            next_matrix[number] += 1
        kind = "OCR 首读" if ocr else "HTML" if table["method"].startswith("html") else "PDF 文字层"
        paired = ocr and any(c.get("check_reading") for c in table["cells"])
        cells = [_cell(c["row"], c["column"], c.get("review_text", c["raw_text"]), page_box(c.get("bbox"), reading),
                       _display_flags(c), second=c.get("check_reading", {}).get("raw_text"),
                       second_flags=c.get("check_reading", {}).get("review_flags", ()), paired_table=paired)
                 for c in table["cells"]]
        layout = table.get("layout_evidence")
        grouped, shared = layout in _GROUPED, layout == _SHARED
        context = {}
        if "jats" in report:
            kind = "JATS XML"
            caption, footnotes = _article_context(table)
            headers = list(range(1, _header_depth(table) + 1))
            context = {"caption": caption, "footnotes": footnotes, "label": table.get("source_label"),
                       "origin": table.get("source_id"), "headers": headers}
        elif table.get("source_label") and table.get("label_bbox"):
            context = {"label": table["source_label"], "label_box": table["label_bbox"]}
        if table.get("xml_match"):
            for cell, item in zip(cells, table["cells"]):
                if check := item.get("xml_check"):
                    cell["xml"] = _xml_preview(cell["value"], check)
        if table["method"] == "html_explicit_spans":
            depth = _header_depth(table)
            if 1 < depth < len(table["grid"]):
                context["headerDepth"] = depth
            for cell, item in zip(cells, table["cells"]):
                if item["rowspan"] > 1:
                    cell["rows"] = item["rowspan"]
                if item["colspan"] > 1:
                    cell["cols"] = item["colspan"]
        elif grouped or shared or layout == _SECTION or "jats" in report or table["method"] == "pdfplumber_geometry":
            sections = {c["id"]: c["row"] + 1 for c in table["cells"] if c["colspan"] > 1}
            row_heads = {}
            for cell, item in zip(cells, table["cells"]):
                cell["rows"], cell["cols"] = item["rowspan"], item["colspan"]
                if "jats" in report:
                    if item.get("footnote_refs"):
                        cell["footnote_refs"] = item["footnote_refs"]
                    if item.get("kind") == "th" and item.get("attributes", {}).get("scope") == "row":
                        # Zero means ambiguous. Do not fall back to a different first cell.
                        for r in range(cell["r"], cell["r"] + cell["rows"]):
                            row_heads[r] = cell["c"] if r not in row_heads and cell["rows"] == 1 else 0
                if section := sections.get(item.get("section_label_cell")):
                    cell["section"] = section
            if row_heads and any(cell.get("footnote_refs") for cell in cells):
                context["rowHeads"] = row_heads
        cells.extend(_cell(r, c, None, None, ()) for r, row in enumerate(table["grid"])
                     for c, value in enumerate(row) if value is None)
        fragment = None
        if table.get("partial_region"):
            hits = [r for r in pages[number].get("table_regions", ()) if (r.get("reading") == "ocr") == ocr
                    and r["label"] == table["partial_region"]]
            if len(hits) == 1:
                a, b, c, d = hits[0]["bbox"]
                if all(a <= x < right <= c and b <= y < bottom <= d
                       for x, y, right, bottom in (item["source_box"] for item in cells if item["source_box"])):
                    fragment = hits[0]["label"]
        yield {**context, "page": number, "id": table["id"], "kind": kind, "secondary": False,
               "cells": sorted(cells, key=lambda item: (item["r"], item["c"])),
               "units": page_size(reading) if ocr else pages[number].get("size_pdf_points"),
               "native": not ocr, "grouped": grouped, "shared": shared, "gap_boxes": boxes, "fragment": fragment}
    for number, page in pages.items():
        for region in page.get("table_regions", ()):
            scan = region.get("coordinates") == "page_pixels_top_left"
            yield {"page": number, "id": region["label"], "kind": "扫描表区域" if scan else "原表区域",
                   "region": True, "area": region["bbox"], "cells": [], "secondary": False,
                   "units": region["page_size_pixels"] if scan else page.get("size_pdf_points"), "native": not scan}
        check = page.get("ocr_check") or {}
        boxes = check_gaps[number]
        unmatched = defaultdict(list)
        for item in check.get("unmatched_positions", ()):
            index, row, col = item["matrix"], item["row"], item["column"]
            box = page_box(item["bbox"], check)
            value = check["raw_matrices"][index][row][col]
            unmatched[index].append(_cell(row, col, value, box, _display_flags(item, unpaired_text=value)))
        for index, cells in unmatched.items():
            # Only the unaligned readings are selectable. Their row and column
            # references may already have matched in the other pass.
            references = {}
            matrix = check["raw_matrices"][index]
            for cell in cells:
                r, c = cell["r"], cell["c"]
                left, top = _check_context(matrix, r - 1, c - 1)
                if left is not None:
                    references[f"{r},1"] = left
                if top is not None:
                    references[f"1,{c}"] = top
            for cell in cells:
                references.pop(f"{cell['r']},{cell['c']}", None)
            yield {"page": number, "id": f"复查表 {index + 1}", "kind": "复查未对齐", "secondary": True,
                   "cells": cells, "units": page_size(check), "references": references,
                   "native": False, "gap_boxes": boxes[index]}


def _clip(group, page_image, native_size, budget, *, viewport=None, area=None):
    """Project all coordinates together. Suppress the image if alignment is ambiguous."""
    gaps = group.pop("gap_boxes", ())
    units = group["units"]
    if (not units or min(units) <= 0 or
            (group["native"] and (not native_size or any(abs(a - b) > .1 for a, b in zip(native_size, units))))):
        group["warning"] = "页面尺寸或裁切范围不一致，无法可靠定位。请看原页。"
        return 0
    w, h = page_image.size
    left, top, right, bottom = (viewport if group["native"] and viewport else (0, 0, *units))
    sx, sy = w / (right - left), h / (bottom - top)
    if abs(sx / sy - 1) > .01:
        group["warning"] = "图像比例不一致，请看原页。"
        return 0
    positions = []
    sources = [(cell, cell["source_box"]) for cell in group["cells"]]
    if group.get("region"):
        sources.append((None, group.pop("area")))
    for cell, source in sources:
        if source is None:
            continue
        a, b, c, d = source
        if not (left <= a < c <= right and top <= b < d <= bottom):
            group["warning"] = "位置超出原页，已停用这组定位。"
            return 0
        positions.append((cell, ((a - left) * sx, (b - top) * sy, (c - left) * sx, (d - top) * sy)))
    if not positions:
        group["warning"] = "本表缺少原图位置，请看原页。"
        return 0
    pad = max(12, round(.018 * min(w, h)))
    x0 = max(0, math.floor(min(box[0] for _, box in positions)) - pad)
    y0 = max(0, math.floor(min(box[1] for _, box in positions)) - pad)
    x1 = min(w, math.ceil(max(box[2] for _, box in positions)) + pad)
    y1 = min(h, math.ceil(max(box[3] for _, box in positions)) + pad)
    if not area and (label_box := group.get("label_box")):
        a, b, c, d = label_box
        if left <= a < c <= right and top <= b < d <= bottom:
            x0 = max(0, min(x0, math.floor((a - left) * sx) - 4))
            x1 = min(w, max(x1, math.ceil((c - left) * sx) + 4))
            y0 = max(0, min(y0, math.floor((b - top) * sy) - 4))
            y1 = min(h, max(y1, math.ceil((d - top) * sy) + 4))
    if area:
        # Context padding must never extend into an excluded column.
        lft, up, rgt, low = area_pixels(area, (w, h))
        x0, y0, x1, y1 = max(lft, x0), max(up, y0), min(rgt, x1), min(low, y1)
        if (x0 >= x1 or y0 >= y1 or any(a < x0 - 1 or b < y0 - 1 or c > x1 + 1 or d > y1 + 1
                                        for _, (a, b, c, d) in positions)):
            group["warning"] = "表格越过框选边界，请打开原页并重新框选。"
            return 0
    for cell, (a, b, c, d) in positions:
        if cell is not None:
            cell["box"] = [round(v, 3) for v in (a - x0, b - y0, c - x0, d - y0)]
    # A warning can annotate the crop, never enlarge it or add a cell.
    visible = set()
    for a, b, c, d in gaps:
        if x0 <= a * sx < c * sx <= x1 and y0 <= b * sy < d * sy <= y1:
            box = tuple(round(v, 3) for v in (a * sx - x0, b * sy - y0, c * sx - x0, d * sy - y0))
            if box not in visible:
                group.setdefault("gaps", []).append(list(box))
                visible.add(box)
    # Start with fresh pixels so the original file's metadata cannot follow the clip.
    from PIL import Image

    with page_image.crop((x0, y0, x1, y1)) as crop, io.BytesIO() as png:
        with Image.new("RGB", crop.size, "white") as clean, crop.convert("RGBA") as rgba:
            clean.paste(rgba, mask=rgba)
            clean.save(png, "PNG")
        size = 4 * ((png.tell() + 2) // 3)
        if size > budget:
            raise ValueError("Review images exceed max_output_bytes; select fewer pages")
        group["png"] = base64.b64encode(png.getbuffer()).decode("ascii")
        group["size"] = list(crop.size)
        return size


def _native_viewport(page, width, height):
    """Map an unrotated, fully contained crop to top-left media coordinates."""
    if page.get_rotation():
        return None, None
    x, y, mw, mh = page.get_mediabox()
    a, b, c, d = page.get_cropbox()
    if (abs(x) > .01 or abs(y) > .01 or not (0 <= a < c <= mw and 0 <= b < d <= mh)
            or abs(c - a - width) > .1 or abs(d - b - height) > .1):
        return None, None
    return (mw, mh), (a, mh - d, c, mh - b)


def _page_images(groups, raw, suffix, max_pixels, budget, *, area=None):
    if suffix in {".htm", ".html"} or suffix in JATS_SUFFIXES or not groups:
        return
    by_page = defaultdict(list)
    for group in groups:
        by_page[group["page"]].append(group)
    if suffix != ".pdf":
        from PIL import Image

        with Image.open(io.BytesIO(raw)) as image:
            for number, matches in by_page.items():
                image.seek(number - 1)
                if image.width * image.height > max_pixels:
                    raise ValueError("Review image exceeds max_pixels")
                for group in matches:
                    budget -= _clip(group, image, None, budget, area=area)
        return

    import pypdfium2 as pdfium

    with pdfium.PdfDocument(raw) as pdf:
        for number, matches in by_page.items():
            page = pdf[number - 1]
            try:
                w, h = page.get_size()
                scale = min(2.8, 2400 / max(w, h))
                if math.ceil(w * scale) * math.ceil(h * scale) > max_pixels:
                    raise ValueError("Review rendering exceeds max_pixels")
                # PDF text positions use the media box; the renderer uses the crop box.
                # OCR positions already refer to the rendered image, including rotation.
                native, viewport = _native_viewport(page, w, h)
                bitmap = page.render(scale=scale)
                try:
                    with bitmap.to_pil() as image:
                        for group in matches:
                            budget -= _clip(group, image, native, budget, viewport=viewport, area=area)
                finally:
                    bitmap.close()
            finally:
                page.close()


def _review_payload(report: dict, raw: bytes, suffix: str, max_pixels: int, budget: int, *,
                    compact_cells: bool) -> tuple[bytes, bool]:
    """Release the temporary cells and page images before assembling the HTML."""
    groups = sorted(_groups(report), key=lambda g: g["page"])
    try:
        _page_images(groups, raw, suffix, max_pixels, budget,
                     area=report.get("options", {}).get("table_area"))
    except ImportError as exc:
        raise ValueError("Install the parsing dependencies for --review-html") from exc
    data = {"groups": groups, "pages": list(_page_overview(report)), "page_count": len(report["pages"]),
            "comparison": comparison_outcome(report),
            "sha256": report["source"]["sha256"], "partial": report["status"] == "partial"}
    linked = False
    if "jats" in report:
        data["jats"] = report["jats"]
    if compact_cells:
        for group in groups:
            for cell in group["cells"]:
                # The view already defaults to one row and column. Keep only
                # real spans and omit unused PDF geometry and OCR readings.
                if cell["source_box"] is None:
                    del cell["source_box"]
                if cell["second"] is None:
                    del cell["second"]
                if cell.get("rows") == 1:
                    del cell["rows"]
                if cell.get("cols") == 1:
                    del cell["cols"]
                if not cell["notes"]:
                    del cell["order"]  # Only flagged cells are sorted by review priority.
                linked |= "footnote_refs" in cell
    if check := report.get("xml_comparison"):
        data["xml_comparison"] = {**check, "message": comparison_text(check)}
        flags = {f for ref in check["region_references"] for c in ref["cells"] for f in c["flags"]}
        data["reference_warnings"] = {f: "。".join(_reading_notes([f])) for f in sorted(flags)}
        data["pages"].extend(["全文 XML", skipped_text(item), True] for item in check["skipped"])
        data["pages"].extend(["首页核对", note, True] for note in check["opening_notes"])
        data["pages"].append(["本地对照", "仅核对首页题名与 DOI。按选定页内唯一表号、相同行列与合并格对应。"
                              "不对照 OCR。连续空白合为一个空格。文字相同仍须核对含义和单位。", False])
        data["pages"].append(["XML 文件 SHA-256", check["sha256"], False])
    if selection := _selection_description(report):
        data["selection"] = selection
    return json.dumps(data, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode(), linked


def review_html(report: dict, raw: bytes, suffix: str, max_pixels: int, budget: int) -> bytes:
    """Use only the exact source checked by extraction, never a path from a report."""
    if hashlib.sha256(raw).hexdigest() != report["source"]["sha256"]:
        raise ValueError("Source changed before rendering the review")
    suffix = suffix.lower()
    xml = "jats" in report
    markup = not xml and suffix in {".html", ".htm"}
    payload, linked = _review_payload(report, raw, suffix, max_pixels, budget, compact_cells=xml or markup)
    # Less-than must not terminate the inert script element. Do not interpret any
    # untrusted text as markup, CSS, a URL, or a filename in the browser.
    payload = payload.replace(b"<", b"\\u003c")
    # Include only the active renderer. HTML has no page image or XML metadata.
    if markup:
        renderer, index, selection = _HTML_VIEW, _HTML_INDEX, _HTML_SELECTION
    else:
        renderer = _XML_VIEW.replace("@XML_NOTES@", _XML_NOTES if linked else "") if xml else _IMAGE_VIEW
        index, selection = _GRID_INDEX, _GRID_SELECTION
    # Hash and embed the very same bytes. Avoid encoding the script twice.
    script = "".join((_SCRIPT_START, index, _TABS, renderer, _SHOW, selection, _SCRIPT_END)).encode()
    signature = base64.b64encode(hashlib.sha256(script).digest())
    # Keep the fixed parts in UTF-8 and check the exact byte cost before joining.
    pieces = (_BEFORE_SIGNATURE, signature, _BEFORE_VIEW_CSS, _XML_CSS if xml else _IMAGE_CSS,
              _BEFORE_LOOKUP, _LOOKUP if xml else b"", _BEFORE_GRID,
              _XML_PANEL if xml else b"", _VIEWPORT, b"" if xml or markup else _DETAIL_PANEL,
              _BEFORE_DATA, payload,
              b"</script><script>", script, b"</script></body></html>\n")
    if sum(map(len, pieces)) > budget:
        raise ValueError("Combined JSON and review HTML exceed max_output_bytes; select fewer pages")
    return b"".join(pieces)


_LOOKUP = """<div class="rail">
<textarea id="lookup" rows="1" autocomplete="off" spellcheck="false" aria-label="完整单元格文字或原文表格标识"
 title="回车按整格内容查找，忽略首尾空白。缺格和空白的提示不参与匹配。"
 placeholder="整格读数、文字或原表标识" style="min-width:0;flex:1 1 10em;max-width:23em;font:inherit;padding:7px 10px;border:1px solid #a7c1bd;border-radius:8px"></textarea>
<button id="find" type="button">跨表查找</button>
<button id="findTable" type="button" title="按原文标识定位当前文件中的表，区分大小写">按标识定位</button>
<small id="found" role="status"></small></div>
""".encode()

_IMAGE_CSS = """#viewport{margin:16px 0 12px;background:#eaf0ef;border-radius:9px;overflow:auto;max-height:60vh;min-height:140px}
#canvas{position:relative;margin:auto;width:100%;max-width:100%;background:white}
#gaps i{position:absolute;pointer-events:none;border:2px dashed #a01b44;background:#b409360d;border-radius:4px}
#canvas.full{max-width:none;width:max-content}img{display:block;width:100%;height:auto;cursor:crosshair}
.full img{width:auto}#mark{position:absolute;pointer-events:none;outline:3px solid #c65308;outline-offset:2px;
 background:rgba(255,188,42,.13);border-radius:2px;box-shadow:0 0 0 5px #fff8}
#reference{grid-column:1/-1;min-width:0;font-size:14px}
#reference h3{margin:4px 0;color:#115f56}#reference p{max-height:9em;overflow:auto}
#refGrid{overflow:auto;max-height:47vh;margin:10px 0;border:1px solid #cadbd6;border-radius:8px}
#refGrid:focus-visible{outline:3px solid #cb7c16}
#refGrid table{border-spacing:0;min-width:100%;text-align:left;font-size:14px}
#refGrid td,#refGrid th{padding:7px 10px;min-width:5em;max-width:26em;
 border-right:1px solid #d6e3de;border-bottom:1px solid #d6e3de}
#refGrid th{background:#e6f2ed}#refGrid .caution{background:#fff2d9;color:#783d05}
@media(min-width:851px){.work.reference{grid-template-columns:repeat(2,minmax(0,1fr))}}
""".encode()

_XML_CSS = """#xmlPanel{min-width:0}#xmlCaption{max-height:6.5em;overflow:auto}
#xmlGrid{overflow:auto;max-height:min(54vh,580px);margin:12px 0;border:1px solid #cadbd6;border-radius:9px}
#xmlGrid table{border-spacing:0;min-width:100%;font-size:14px;line-height:1.45}
#xmlGrid td,#xmlGrid th{padding:0;border-right:1px solid #d6e3de;border-bottom:1px solid #d6e3de;text-align:left}
#xmlGrid th{background:#e6f2ed}#xmlGrid td:first-child{background:#f3f8f6}
#xmlGrid button{font:inherit;display:block;min-width:5em;width:100%;max-width:26em;padding:8px 10px;
 text-align:inherit;border:0;background:transparent;border-radius:0;white-space:pre-wrap;overflow-wrap:anywhere}
#xmlGrid button.caution{color:#773704;background:#fff5df}
#xmlGrid button:hover,#xmlGrid button:focus-visible{outline:2px solid #176f63;outline-offset:-2px}
#xmlGrid button[aria-current=true]{outline:3px solid #bd530a;outline-offset:-3px;background:#ffe2b8;color:#422101}
#xmlFoot{font-size:14px;max-height:11em;overflow:auto}
""".encode()

_BEFORE_SIGNATURE, _BEFORE_VIEW_CSS = """<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; base-uri 'none'; form-action 'none'; img-src data:; style-src 'unsafe-inline'; script-src 'sha256-@SIGNATURE@'">
<title>表格复核 · 本地原图对照</title>
<style>
*{box-sizing:border-box}body{margin:0;color:#143332;background:#f1f5f4;font:15px/1.6 system-ui,"Microsoft YaHei",sans-serif}
main{width:min(1250px,94%);margin:0 auto;padding:28px 0 20px}
header,nav,.bar,.buttons,.rail{display:flex;gap:10px;align-items:center;flex-wrap:wrap}
header,.bar,nav{justify-content:space-between}header{padding:0 0 20px}
h1,h2,h3,p{margin:0}h1{font-size:28px;line-height:1.35;letter-spacing:.02em}h2{font-size:18px}
small,.note,footer{color:#506866;font-size:14px}strong{color:#08655a}
button,select{font:inherit;font-weight:550;border:1px solid #c8d6d3;color:#163d3b;background:white;
 border-radius:8px;padding:7px 14px;cursor:pointer;max-width:100%;min-height:42px}
button:hover{border-color:#00695c;background:#f2fbf7}
button:focus-visible,select:focus-visible,summary:focus-visible{outline:3px solid #cb7c16;outline-offset:3px}
button:disabled{cursor:default;opacity:.46}button[aria-pressed=true],#next{color:#fff;background:#10564f;border-color:#10564f}
button b{font-variant-numeric:tabular-nums;margin-left:8px}
nav{margin-bottom:14px}.tag{border-radius:24px;background:#deece6;color:#174f44;font-size:14px;padding:6px 14px}
.warn{color:#824409;background:#fff1d8}.panel,details{border-radius:15px;border:1px solid #d3dfdc;background:white}
.work{display:grid;grid-template-columns:minmax(0,1fr) 326px;gap:16px}
.panel{padding:20px;min-width:0}.bar{gap:8px}.bar button{min-height:34px;padding:3px 10px;font-size:14px}
#warning{padding:24px;color:#613b16}.label{font-size:13px;color:#4c6661;margin-bottom:4px}
#value,#other{font-size:26px;font-weight:650;line-height:1.38;white-space:pre-wrap}
#other{font-size:19px}#info{border-top:4px solid #13645b;padding-top:17px}
.raw mark{color:#652708;background:#ffe3ad;border-bottom:2px solid #ac460d}
.raw mark:empty{display:inline-block;height:.94em;vertical-align:-.09em;border:0;border-left:2px solid #ac460d}
#info>div{margin-bottom:15px}#info .reason{padding:13px;border-radius:9px;margin:4px 0 0;background:#edf5f2}
#info .reason.warn{background:#fff5e2}#info .reason.warn .label{color:#854708}
#info .reason:not(:last-child){margin-bottom:15px}
.raw{unicode-bidi:isolate;overflow-wrap:anywhere;white-space:pre-wrap;font-variant-numeric:tabular-nums}
#place{font-weight:650;font-size:17px;margin-bottom:15px}#address{font-size:13px;overflow-wrap:anywhere}
#detailPanel,#above{min-width:0}.detailFrame canvas{display:block;margin:0 auto;max-width:100%;max-height:105px}
#headingDetail{max-height:76px}#headingPanel{margin-top:6px}
.detailFrame{background:white;padding:6px;border-radius:7px;border:1px solid #cfddda}
#idx{min-width:86px;text-align:center;font-variant-numeric:tabular-nums}
#groups{min-width:0;flex:1;max-width:540px}.rail{margin-bottom:14px}
details{padding:13px 20px;margin-top:16px}summary{cursor:pointer;font-weight:600}
#pages p{padding:10px 0;border-bottom:1px solid #e6eeeb;overflow-wrap:anywhere}#pages p.issue{color:#86440a}
footer{padding:14px 3px;overflow-wrap:anywhere}#empty{padding:24px}
#articleTitle{max-height:6.5em;overflow:auto;margin:0 0 12px;color:#375957}
""".encode().split(b"@SIGNATURE@")

_BEFORE_LOOKUP = """
[hidden]{display:none!important}
@media(max-width:850px){.work{grid-template-columns:1fr}main{padding:15px 0;width:94%}
 header{padding-bottom:12px}h1{font-size:23px}.panel,details{padding:14px}
 #groups{max-width:100%}.rail select{flex-basis:100%}#viewport{max-height:45vh;min-height:0}
 nav,.buttons{gap:6px}.buttons button{padding:7px 9px;font-size:14px}.buttons b{margin-left:4px}
 #info{display:grid;grid-template-columns:1fr 1fr;gap:10px 14px}#info>div{margin:0}
 #place,#detailPanel,#info .reason{grid-column:1/-1}#value{font-size:21px}.raw{min-width:0}
 #idx{min-width:76px}nav>div:last-child{margin-left:auto}}
@media(max-width:520px){
 #filters{display:grid;grid-template-columns:repeat(3,1fr);width:100%}
 #filters.even{grid-template-columns:repeat(2,1fr)}
 #filters .wide{grid-column:span 2}
 #filters button{padding:4px 1px;font-size:13px}#filters b{display:block;font-size:16px;line-height:1.2;margin:0}
 #address{display:none}#groups{width:100%;font-size:14px}
 nav>div:last-child{width:100%;justify-content:space-between}
 #summary{font-size:13px}#hint{font-size:13px}header{gap:6px}
 #viewport{margin:10px 0 6px}#info .label{font-size:12px}
}
</style></head><body><main>
<header><div><h1>表格复核</h1><small id="summary"></small></div><span class="tag" id="status">待人工核对</span></header>
<p class="note" id="selection" hidden></p>
<p class="raw" id="articleTitle" hidden></p>
<noscript>启用本地脚本后可逐格查看，或打开同目录的 document.json。</noscript>
<section id="review" hidden>
<nav aria-label="筛选和翻页"><div class="buttons" id="filters">
<button id="xmlDiff" hidden title="PDF 与 XML 文字不同，疑似数值优先">XML 差异<b></b></button>
<button id="xmlNotes" hidden title="对照 XML 查空格差异、标注、空白或未读出内容">空格与标注<b></b></button>
<button id="ocrDiff" hidden title="对齐后读数不同，疑似数值优先">OCR 差异<b></b></button>
<button id="focus" hidden title="优先核对读数、单位和位置">重点提示<b></b></button>
<button id="flag" title="所有待核对格子，含重点提示">全部提示<b></b></button><button id="all">全部首读<b></b></button>
<button id="extra">复查未对齐<b></b></button><button id="areas" hidden>未拆格原表<b></b></button></div>
<div class="buttons"><button id="prev">上一格</button><span id="idx" aria-live="polite"></span><button id="next">下一格</button></div></nav>
<p class="note" id="focusNote" hidden>这里只列出部分提示。核对完请返回“全部提示”，其余读数也需对照原文。</p>
""".encode()

_BEFORE_GRID = """<div class="rail"><select id="groups" aria-label="跳到指定页和表格"></select><small id="address"></small></div>
<section class="work" id="work"><article class="panel"><div class="bar"><h2 id="paper">原图对照</h2><button id="zoom">查看原尺寸</button></div>
""".encode()

_XML_PANEL = """<div id="xmlPanel" hidden><p class="raw" id="xmlCaption"></p>
<div id="xmlGrid" role="region" aria-label="全文表格，可滚动和点选" tabindex="0"></div>
<p class="raw" id="xmlFoot"></p></div>
""".encode()

_VIEWPORT = """<div id="viewport"><div id="canvas"><img id="scan" alt="原表局部，可点选带定位信息的单元格"><span id="gaps" aria-hidden="true"></span><i id="mark" hidden></i></div>
<p id="warning" hidden></p></div><p class="note" id="hint"></p></article>
<aside class="panel" id="info" aria-live="polite"><div id="place"></div>
""".encode()

_DETAIL_PANEL = """<div id="detailPanel" hidden><p class="label">当前格原图 · 含邻近区域</p>
<div class="detailFrame"><canvas id="detail" role="img" aria-label="当前格的原图细节"></canvas></div></div>
""".encode()

_BEFORE_DATA = """<div id="literal"><p class="label" id="source"></p><p id="value" class="raw"></p></div>
<div id="paired"><p class="label" id="pairedTitle">对齐的第二次读数</p><p id="other" class="raw"></p></div>
<div class="reason" id="reason"><p class="label">核对提示</p><p id="notes" class="raw"></p>
<button hidden id="related"></button></div>
<div id="reference" hidden><h3 id="refTitle"></h3><p class="raw" id="refCaption"></p>
<div id="refGrid" role="region" aria-label="同号 XML 表格，未逐格配对，可滚动" tabindex="0"></div>
<p class="raw" id="refFoot"></p></div>
<div id="along"><p class="label" id="along-title">本行首格</p><p id="label" class="raw"></p></div>
<div id="above"><p class="label" id="above-title">首行同列</p><p id="heading" class="raw"></p>
<div id="headingPanel" class="detailFrame" hidden><canvas id="headingDetail" role="img" aria-label="同列首行的原图细节，含邻近区域"></canvas></div></div></aside>
</section></section>
<section id="empty" class="panel" hidden>没有可列出的表格单元格。请查看下方的逐页说明，原文仍可能有表格。</section>
<details id="more"><summary>逐页说明与待检查项</summary><div id="pages"></div></details>
<footer>仅供本地核对。此页含原文片段，分享前请检查权限。选择格子不会改值或通过审核。<br>
原文件 SHA-256　<span id="hash"></span></footer></main>
<script type="application/json" id="data">""".encode()

_XML_NOTES = r"""  const linked=[], shown=new Set();
  let lines;
  function addNotes(cell,role){
    for(const ref of cell?.footnote_refs||[]){
      const label=role+'所引表注'+(ref.rid?' '+ref.rid:'');
      if(!ref.lines){
        linked.push(label+'未能唯一定位，请核对原表。');
        continue;
      }
      if(shown.has(ref.rid))continue;
      shown.add(ref.rid);
      const [first,last]=ref.lines;
      lines??=g.footnotes.split('\n');
      linked.push(label+'　'+lines.slice(first-1,last).join('\n'));
    }
  }
  addNotes(c,'本格');
  if(!g.headers.includes(c.r) && (c.rows||1)===1){
    const head=g.rowHeads?.[c.r], left=g.keys.get(c.r+','+(head??1));
    if(left && left.c+(left.cols||1)<=c.c)addNotes(left,head?'行标题':'本行首格');
  }
  for(const header of seen){
    if(header.c+(header.cols||1)>=c.c+(c.cols||1))addNotes(header,'同列表头');
  }
  if(linked.length){
    const note=c.notes.length?el('notes').textContent:'请核对表注的适用范围、单位和行列归属。';
    txt('notes',note+'\n'+linked.join('\n'));
  }
"""

_SCRIPT_START = r"""
'use strict';
const el=id=>document.getElementById(id);
const txt=(id,text)=>{el(id).textContent=text};
const doc=JSON.parse(el('data').textContent);
const tabs={focus:[],flag:[],all:[],extra:[],areas:[],xmlDiff:[],xmlNotes:[],ocrDiff:[]};
const blank=v=>v==null || String(v).trim()===''?'（空白）':v;
let sequence, index, group, current, back, headingBox;
for (const g of doc.groups){
  if(g.region){
    tabs.areas.push({g,c:null});
    continue;
  }
"""

# The review queues use every cell. Only heading and row context needs a
# positional index. Keep the full grid for explicit JATS row headings.
_GRID_INDEX = r"""  g.keys=new Map();
  for(const [key,value] of Object.entries(g.references||{}))g.keys.set(key,{value});
  const depth=g.headers?.length||(g.grouped||g.shared?2:1);
  for (const c of g.cells){
    if(g.rowHeads || c.r<=depth || c.c<=(g.grouped?2:1)){
      for(let r=c.r;r<c.r+(c.rows||1);r++){
        for(let col=c.c;col<c.c+(c.cols||1);col++)g.keys.set(r+','+col,c);
      }
    }
"""

# The cells already have grid order. Only the first column needs a separate
# list so a label spanning several rows can be found without expanding it.
_HTML_INDEX = r"""  g.firstColumn=[];
  for (const c of g.cells){
    if(c.c===1)g.firstColumn.push(c);
"""

# Priority order puts all focus items first. Avoid a duplicate list if all items qualify.
_TABS = r"""    const entry={g,c};
    tabs[g.secondary?'extra':'all'].push(entry);
    if(c.notes.length)tabs.flag.push(entry);
    const status=c.xml?.status;
    if(status==='different')tabs.xmlDiff.push(entry);
    if(status==='spacing'||status==='unresolved')tabs.xmlNotes.push(entry);
    if(c.ocrDiff)tabs.ocrDiff.push(entry);
  }
}
tabs.flag.sort((a,b)=>a.c.order-b.c.order);
tabs.xmlDiff.sort((a,b)=>Number(!!b.c.xml.number)-Number(!!a.c.xml.number));
tabs.ocrDiff.sort((a,b)=>Number(b.c.ocrDiff==='number')-Number(a.c.ocrDiff==='number'));
const cutoff=tabs.flag.findIndex(({c})=>c.order>=2);
if(cutoff>0)tabs.focus=tabs.flag.slice(0,cutoff);
for(const [id,items] of Object.entries(tabs)){
  const button=el(id);
  button.hidden=!items.length && id!=='flag' && id!=='all';
  button.disabled=!items.length;
  button.querySelector('b').textContent=items.length;
  button.onclick=()=>filter(id);
}
const buttons=el('filters').querySelectorAll('button:not([hidden])');
el('filters').classList.toggle('even',buttons.length===2 || buttons.length===4);
if(buttons.length===5 || buttons.length===8)buttons[buttons.length-1].classList.add('wide');
txt('summary',doc.page_count+' 页  ·  首读 '+tabs.all.length+' 格'+(doc.comparison?'  ·  '+doc.comparison:'')
  +(tabs.areas.length?'，'+tabs.areas.length+' 处原表未拆格':''));
txt('hash',doc.sha256);
if(doc.selection){
  txt('selection',doc.selection);
  el('selection').hidden=false;
}
if(doc.partial){
  txt('status','部分结果 · 请核对原页');
  el('status').classList.add('warn');
}
for(const [name,note,issue] of doc.pages){
  const p=document.createElement('p');
  p.textContent=name+'　'+note;
  if(issue)p.className='issue';
  el('pages').append(p);
}
function markDifference(left,right){
  // Highlight by code point and preserve the literal text.
  const a=Array.from(left),b=Array.from(right),limit=Math.min(a.length,b.length);
  let start=0,end=0;
  while(start<limit && a[start]===b[start])start++;
  while(start+end<limit && a[a.length-1-end]===b[b.length-1-end])end++;
  for(const [id,chars] of [['value',a],['other',b]]){
    const mark=document.createElement('mark'),stop=chars.length-end;
    mark.textContent=chars.slice(start,stop).join('');
    el(id).replaceChildren(chars.slice(0,start).join(''),mark,chars.slice(stop).join(''));
  }
}
function filter(id, focus=null){
  sequence=tabs[id];
  el('focusNote').hidden=!['focus','ocrDiff','xmlDiff','xmlNotes'].includes(id);
  for(const tab in tabs)el(tab).setAttribute('aria-pressed',String(tab===id));
  el('groups').replaceChildren();
  const seen=new Set();
  for(let i=0;i<sequence.length;i++){
    const g=sequence[i].g;
    if(!seen.has(g)){
      g.option=seen.size;
      el('groups').add(new Option(where(g),String(i)));
      seen.add(g);
    }
  }
  show(focus?sequence.findIndex(it=>it.c===focus || it.g===focus):0);
}
"""

_HTML_VIEW = r"""const where=g=>'第 '+g.page+' 页  ·  '+g.kind+'  ·  '+g.id;
const reading=c=>c?.value==null?'（缺格）':blank(c.value);
el('flag').title='所有需核对的位置，含缺格和原表空白';
function covering(cells,r,col){
  const direct=cells[(r===1?col:r)-1];
  if(direct?.r===r && direct.c===col)return direct;
  let lo=0,hi=cells.length;
  while(lo<hi){
    const mid=Math.floor((lo+hi)/2), c=cells[mid];
    if(c.r<r || (c.r===r && c.c<=col))lo=mid+1;
    else hi=mid;
  }
  const c=cells[lo-1];
  return c && r<c.r+(c.rows||1) && c.c<=col && col<c.c+(c.cols||1)?c:null;
}
function displayGroup(g){
  el('canvas').hidden=el('zoom').hidden=el('paired').hidden=true;
  el('warning').hidden=false;
  txt('warning','此表没有可显示的原图，请查看原始文件。');
  txt('paper','原文位置');
  txt('hint','按原表行列定位。表题、单位及脚注请回查 HTML 原文。');
  txt('source',g.kind);
}
function marker(){}
"""

_IMAGE_VIEW = r"""const where=g=>'第 '+g.page+' 页  ·  '+(g.label?g.label+'（待核）  ·  ':'')+g.kind+'  ·  '+g.id;
if(doc.xml_comparison){
  const check=doc.xml_comparison;
  const numbers=tabs.xmlDiff.filter(item=>item.c.xml.number).length;
  const priority=numbers?'“XML 差异”中先看 '+numbers+' 格疑似数值，文字不同也可能只是排版差异。':'';
  txt('articleTitle',check.message+priority+' 本地 DOI '+check.doi+'。保留两份读数，未替换或批准。');
  el('articleTitle').hidden=false;
  if(check.skipped.length || !check.matched_tables)el('more').open=true;
}
function related(g,c){
  const button=el('related');
  button.hidden=true;
  button.onclick=null;
  if(g===back?.area){
    button.hidden=false;
    txt('related','返回刚才的单元格');
    button.onclick=()=>filter(back.tab,back.cell);
    return;
  }
  back=null;
  if(!g.fragment)return;
  const links=tabs.areas.filter(({g:a})=>a.page===g.page && a.id===g.fragment && a.native===g.native && a.png);
  if(links.length!==1)return;
  const area=links[0].g;
  button.hidden=false;
  txt('related','查看原表区域 · '+g.fragment);
  button.onclick=()=>{
    back={area,cell:c,tab:sequence===tabs.focus?'focus':sequence===tabs.flag?'flag':'all'};
    filter('areas',area);
  };
}
function position(m, box){
  const [w,h]=group.size,[a,b,c,d]=box;
  Object.assign(m.style,{left:100*a/w+'%',top:100*b/h+'%',width:100*(c-a)/w+'%',height:100*(d-b)/h+'%'});
}
function detail(box,panel,crop){
  const scan=el('scan');
  panel.hidden=true;
  if(!box || !group.png || !scan.complete || scan.currentSrc!==scan.src)return;
  const [w,h]=group.size, [a,b,c,d]=box;
  if(scan.naturalWidth!==w || scan.naturalHeight!==h)return;
  // Keep a margin for signs and decimal points missed by the OCR box.
  const pad=Math.max(3,(d-b)*.55);
  const x=Math.max(0,Math.floor(a-pad)), y=Math.max(0,Math.floor(b-pad));
  const width=Math.min(w,Math.ceil(c+pad))-x, height=Math.min(h,Math.ceil(d+pad))-y;
  if(width<=0 || height<=0)return;
  const scale=Math.min(4,960/width,360/height);
  crop.width=Math.max(1,Math.round(width*scale));
  crop.height=Math.max(1,Math.round(height*scale));
  const ctx=crop.getContext('2d');
  if(!ctx)return;
  ctx.drawImage(scan,x,y,width,height,0,0,crop.width,crop.height);
  panel.hidden=false;
}
function marker(){
  const m=el('mark'), box=current?.box;
  detail(box,el('detailPanel'),el('detail'));
  detail(headingBox,el('headingPanel'),el('headingDetail'));
  m.hidden=!box;
  if(!current){
    el('viewport').scrollTo(0,0);
    return;
  }
  if(!box)return;
  const [w,h]=group.size,[a,b,c,d]=box;
  position(m,box);
  const v=el('viewport'), canvas=el('canvas');
  v.scrollLeft=canvas.offsetWidth*(a+c)/(2*w)-v.clientWidth/2;
  v.scrollTop=canvas.offsetHeight*(b+d)/(2*h)-v.clientHeight/2;
}
function referenceGrid(g){
  const ref=g.region && g.native && doc.xml_comparison?.region_references.find(
    item=>item.page===g.page && item.label===g.id);
  el('reference').hidden=!ref;
  el('work').classList.toggle('reference',!!ref);
  const holder=el('refGrid');
  holder.replaceChildren();
  if(!ref)return;
  txt('refTitle','同号 XML 表 · '+ref.source_label);
  txt('refCaption',ref.caption);
  txt('refFoot',ref.footnotes?'表注　'+ref.footnotes:'');
  const table=document.createElement('table');
  const rows=Array.from({length:ref.rows},()=>table.insertRow());
  for(const item of ref.cells){
    const node=document.createElement(item.kind==='th'?'th':'td');
    node.textContent=blank(item.text);
    node.className='raw';
    node.colSpan=item.colspan;
    node.rowSpan=item.rowspan;
    const notes=item.flags.map(f=>doc.reference_warnings[f]);
    if(!item.text.trim())notes.push('空白不能按零处理');
    if(notes.length)node.classList.add('caution');
    node.title=['XML 第 '+(item.row+1)+' 行 · 第 '+(item.column+1)+' 列',...notes].join('。');
    rows[item.row].append(node);
  }
  holder.append(table);
  holder.scrollTop=holder.scrollLeft=0;
}
function displayGroup(g){
  referenceGrid(g);
  el('gaps').replaceChildren();
  for(const box of g.gaps || []){
    const area=document.createElement('i');
    position(area,box);
    el('gaps').append(area);
  }
  el('canvas').hidden=!g.png;
  el('zoom').hidden=!g.png;
  el('warning').hidden=!!g.png;
  txt('warning',g.warning || '此表没有可显示的原图，请查看原始文件。');
  el('scan').style.cursor=g.region?'auto':'crosshair';
  el('scan').alt=g.region?'已定位但未拆格的原表区域':'原表局部，可点选带定位信息的单元格';
  if(g.png)el('scan').src='data:image/png;base64,'+g.png;
  else el('scan').removeAttribute('src');
}
el('scan').onload=marker;
el('scan').onclick=e=>{
  if(group.region)return;
  const rect=el('scan').getBoundingClientRect();
  const x=(e.clientX-rect.left)*group.size[0]/rect.width,y=(e.clientY-rect.top)*group.size[1]/rect.height;
  const hits=group.cells.filter(({box:b})=>b && b[0]<=x && x<b[2] && b[1]<=y && y<b[3]);
  if(!hits.length && group.gaps?.some(b=>b[0]<=x && x<b[2] && b[1]<=y && y<b[3])){
    txt('hint','虚线框内有一次或多次识别未读出的印迹。请核对行、列、符号和单位，勿将其视为空白或零。');
    return;
  }
  if(hits.length!==1){
    txt('hint','这里没有唯一对应的格子，选择保持不变。请点击文字中间或用上一格、下一格。');
    return;
  }
  const cell=hits[0],i=sequence.findIndex(it=>it.c===cell);
  if(i===-1)filter(group.secondary?'extra':'all',cell);
  else show(i);
};
el('zoom').onclick=()=>{
  const full=el('canvas').classList.toggle('full');
  txt('zoom',full?'适应宽度':'查看原尺寸');
  marker();
};
"""

_XML_VIEW = r"""function marker(){}
const tableName=g=>(g.label||'未标表号')+'  ·  '+g.id;
const where=g=>tableName(g)+(g.origin?' · 原文标识 '+g.origin:'');
if(doc.jats){
  document.title='表格复核 · 本地全文 XML';
  txt('summary','全文 XML  ·  已拆格 '+doc.groups.length+' / '+doc.pages.length+' 张表  ·  '+tabs.all.length+' 个位置');
  if(doc.partial)txt('status','部分结果 · 请查原文');
  txt('articleTitle',[doc.jats.title,doc.jats.doi,doc.jats.pmcid,'文中标识尚未核验'].filter(Boolean).join(' · '));
  el('articleTitle').hidden=false;
  el('groups').setAttribute('aria-label','跳到指定表格');
  el('all').firstChild.textContent='全部位置';
  el('flag').title='所有需核对的位置，含缺格与上标';
  el('more').querySelector('summary').textContent='原表目录与待检查项';
  el('more').open=doc.partial;
  txt('empty','全文 XML 中没有可列出的单元格，请参照下方目录回查原表。');
  el('xmlPanel').hidden=false;
  el('viewport').hidden=true;
  el('zoom').hidden=true;
}
let lastHit=-1;
const lookup=el('lookup');
function resetLookup(){
  lastHit=-1;
  txt('found','');
}
function locate(){
  const term=lookup.value.trim();
  if(!term){txt('found','请输入整格文字');return;}
  // Scan the existing cells on demand without indexing, converting or ranking values.
  let count=0, first=-1, next=-1, ordinal=1;
  for(let i=0;i<tabs.all.length;i++){
    if(tabs.all[i].c.value?.trim()!==term)continue;
    count++;
    if(first<0)first=i;
    if(i>lastHit && next<0){next=i;ordinal=count;}
  }
  if(!count){txt('found','非空单元格中未找到，请回查原表。');return;}
  const hit=next<0?first:next;
  if(sequence===tabs.all)show(hit);
  else filter('all',tabs.all[hit].c);
  lastHit=hit;
  txt('found',ordinal+' / '+count+(count>1?' 处 · 再查下一处':' 处')+' · 请核对表头和单位');
}
lookup.oninput=resetLookup;
lookup.onkeydown=e=>{
  if(e.key==='Enter' && !e.shiftKey && !e.isComposing){e.preventDefault();locate();}
};
el('find').onclick=locate;
el('findTable').onclick=()=>{
  const id=lookup.value.trim();
  if(!id || /\s/.test(id)){txt('found','请输入一个原表标识');return;}
  let hit;
  for(const g of doc.groups){
    if(g.origin!==id)continue;
    if(hit){txt('found','原表标识重复，请回查原件');return;}
    hit=g;
  }
  if(!hit){txt('found','已拆格的表中没有此标识，请核对原件');return;}
  if(sequence===tabs.all)show(Number(el('groups').options[hit.option].value));
  else filter('all',hit);
  txt('found','仅定位当前文件，请核对版本、表题和单位');
};
let xmlButtons, xmlSelected;
function displayGroup(g){
  const holder=el('xmlGrid'), table=document.createElement('table');
  txt('xmlCaption',g.caption);
  txt('xmlFoot',g.footnotes?'表注　'+g.footnotes:'');
  xmlButtons=new Map();
  xmlSelected=null;
  const headers=new Set(g.headers);
  if(g.cells.length>10000 || g.cells.some(c=>c.c+(c.cols||1)>1001)){
    holder.textContent='表格过大，未生成网格。请用上一格、下一格或 Excel 核对。';
    return;
  }
  let tr, row=0;
  for(const cell of g.cells){
    if(row!==cell.r){
      row=cell.r;
      tr=table.insertRow();
    }
    const td=document.createElement(headers.has(row)?'th':'td'), btn=document.createElement('button');
    td.rowSpan=cell.rows||1;
    td.colSpan=cell.cols||1;
    btn.textContent=cell.value==null?'（缺格）':blank(cell.value);
    btn.title='第 '+cell.r+' 行 · 第 '+cell.c+' 列';
    if(cell.notes.length)btn.className='caution';
    btn.onclick=()=>{
      const i=sequence.findIndex(it=>it.c===cell);
      if(i===-1)filter('all',cell);
      else show(i);
    };
    xmlButtons.set(cell,btn);
    td.append(btn);
    tr.append(td);
  }
  holder.replaceChildren(table);
}
function xmlPosition(g,c){
  txt('address','行 '+c.r+'　列 '+c.c+(g.origin?'　原文标识 '+g.origin:''));
  txt('paper',tableName(g));
  txt('hint','按全文 XML 排列。点选格子或用左右键切换。脚注、幂和单位请结合表注核对。');
  if(c.value==null)txt('value','（缺格）');
  const seen=new Set(), labels=[];
  let partial=false;
  for(const row of g.headers){
    if(row>=c.r)break;
    const header=g.keys.get(row+','+c.c);
    if(header && !seen.has(header)){
      seen.add(header);
      if(c.cols>1 && header.c+(header.cols||1)<c.c+c.cols)partial=true;
      labels.push(header.value==null?'（缺格）':blank(header.value));
    }
  }
@XML_NOTES@  if(labels.length){
    txt('above-title',partial?'起始列表头 · 本格跨列，请核对其余列':'同列表头');
    txt('heading',labels.join(' / '));
    el('above').hidden=false;
  }else if(c.cols>1 && c.r>1){
    const top=g.keys.get('1,'+c.c);
    if(top && top.c+(top.cols||1)<c.c+c.cols)txt('above-title','起始列的首行 · 请核对其余列');
  }
  if(c.rows>1 && c.c>1){
    const left=g.keys.get(c.r+',1');
    if(left)txt('along-title',left.r+(left.rows||1)<c.r+c.rows?
      '起始行首格 · 本格跨行，请核对其余行':'多行共用首格 · 请逐行核对行名');
  }
  if(xmlSelected)xmlSelected.removeAttribute('aria-current');
  xmlSelected=xmlButtons.get(c);
  if(!xmlSelected)return;
  xmlSelected.setAttribute('aria-current','true');
  const holder=el('xmlGrid'), box=holder.getBoundingClientRect(), cell=xmlSelected.getBoundingClientRect();
  if(cell.left<box.left || cell.right>box.right)holder.scrollLeft+=cell.left-box.left-(box.width-cell.width)/2;
  if(cell.top<box.top || cell.bottom>box.bottom)holder.scrollTop+=cell.top-box.top-(box.height-cell.height)/2;
}
"""

_SHOW = r"""function show(i){
  if(i<0 || i>=sequence.length)return;
  index=i;
  const {g,c}=sequence[i];
  current=c;
  headingBox=null;
  if(g!==group){
    group=g;
    displayGroup(g);
  }
  txt('idx',(i+1)+' / '+sequence.length);
  el('prev').disabled=i===0;
  el('next').disabled=i+1===sequence.length;
  el('groups').selectedIndex=g.option;
"""

_HTML_SELECTION = r"""  const marked=false;
  txt('address','第 '+g.page+' 页　行 '+c.r+'　列 '+c.c);
  const span=(c.rows>1?' · 跨 '+c.rows+' 行':'')+(c.cols>1?' · 跨 '+c.cols+' 列':'');
  txt('place','第 '+c.r+' 行 · 第 '+c.c+' 列'+span);
  txt('value',reading(c));
  const left=covering(g.firstColumn,c.r,1),labels=[];
  const last=Math.min(c.r-1,g.headerDepth||1);
  // Preview only complete anchors. An entire column can be marked as th.
  let r=1;
  while(r<=last && labels.length<8){
    const header=covering(g.cells,r,c.c);
    labels.push(reading(header));
    r+=header?.rows||1;
  }
  el('above').hidden=!labels.length;
  el('along').hidden=c.c===1 || !left;
  const title=c.cols>1?'起始列参照 · 本格跨列，请核对其余列':g.headerDepth?'同列表头':'首行同列';
  txt('above-title',r<=last?title+' · 未列全，请回查第 '+r+' 至 '+last+' 行表头':title);
  txt('along-title',c.rows>1?'起始行首格 · 本格跨行，请核对其余行':'本行首格');
  txt('label',reading(left));
  txt('heading',labels.join(' / '));
"""

_GRID_SELECTION = r"""  txt('prev',g.region?'上一处':'上一格');
  txt('next',g.region?'下一处':'下一格');
  el('literal').hidden=!!g.region;
  if(doc.jats)resetLookup();
  else related(g,c);
  if(g.region){
    txt('address','第 '+g.page+' 页　'+g.id);
    txt('paper','未拆格原表');
    txt('place',g.id+' · 第 '+g.page+' 页');
    txt('hint','按左右键切换原表区域。请回到原页查看完整表题、脚注和上下文。');
    for(const id of ['above','along','paired'])el(id).hidden=true;
    el('reason').classList.add('warn');
    txt('notes',el('reference').hidden?'根据表题和横线定位，行列边界尚不可靠。请在原文中逐项核对，暂不提供这一区域的单元格读数。':
        '下表只来自同号 XML，未与 PDF 逐格配对。请先对照原图确认表题、行列和单位。浅黄格有标注或空白，悬停可看提示。');
    marker();
    return;
  }
  txt('address','第 '+g.page+' 页　行 '+c.r+'　列 '+c.c);
  txt('paper',g.label?'原表号线索 · '+g.label:g.png?'原表局部':'原文位置');
  txt('hint',!c.box?'本格没有可靠的原图位置，请回查原文。':g.gaps?.length?
      '虚线框标出识别时可能漏读的位置，请核对原图。橙框标出当前格，左右键切换。':
      '橙框标出当前格。可点选图中其他格子，也可用键盘左右键切换。');
  const span=(c.rows>1?' · 跨 '+c.rows+' 行':'')+(c.cols>1?' · 跨 '+c.cols+' 列':'');
  txt('place','第 '+c.r+' 行 · 第 '+c.c+' 列'+span);
  txt('source',g.secondary?'复查读数（独立编号）':g.kind);
  txt('value',blank(c.value));
  el('paired').hidden=!c.xml && c.second==null;
  txt('pairedTitle',c.xml?'同格 XML · '+c.xml.description:'对齐的第二次读数');
  const other=c.xml?c.xml.text:c.second;
  txt('other',blank(other));
  const marked=(c.xml?.status==='different' || c.ocrDiff) && c.value.trim() && other.trim();
  if(marked)markDifference(c.value,other);
  const hierarchy=g.grouped && c.r>2 && c.c>2;
  const left=g.keys.get(c.r+',1'),top=g.keys.get('1,'+c.c);
  const section=c.section && g.keys.get(c.section+',1');
  const sub=(hierarchy || (g.shared && c.r>2)) && g.keys.get('2,'+c.c);
  el('above').hidden=c.r===1 || !top || (section && c.c===1);
  el('along').hidden=!section && (c.c===1 || !left);
  txt('along-title',section && c.c===1?'组名':(hierarchy || section?'组名与行名':'本行首格'));
  txt('above-title',sub && sub!==top?'上层表头与列名':'首行同列');
  const rowLabel=blank(left?.value)+(hierarchy?' / '+blank(g.keys.get(c.r+',2')?.value):'');
  txt('label',section?blank(section.value)+(c.c>1?' / '+rowLabel:''):rowLabel);
  txt('heading',blank(top?.value)+(sub && sub!==top?' / '+blank(sub.value):''));
  // Text-only references have no coordinates in this image. Never borrow another reading's box.
  if(!el('above').hidden && top.box && top!==c){
    if(!sub || sub===top)headingBox=top.box;
    else if(sub.box && sub!==c){
      const [a,b,d,e]=top.box, [x,y,r,s]=sub.box;
      headingBox=[Math.min(a,x),Math.min(b,y),Math.max(d,r),Math.max(e,s)];
    }
  }
"""

_SCRIPT_END = r"""  const notes=[...c.notes];
  if(marked)notes.unshift('橙底从首处差异标到末处，竖线表示另一边多出文字或空格');
  if(g.secondary)notes.push('和首次未对齐。位置参照来自第二次识别。请对照原页核查，勿按行号补回首读表。');
  el('reason').classList.toggle('warn',!!notes.length);
  txt('notes',notes.join('。') || '没有自动提示，仍需核对原文、单位和行列归属。');
  if(doc.jats)xmlPosition(g,c);
  marker();
}
el('groups').onchange=e=>show(Number(e.target.value));
el('prev').onclick=()=>show(index-1);
el('next').onclick=()=>show(index+1);
if(tabs.all.length || tabs.extra.length || tabs.areas.length){
  el('review').hidden=false;
  filter(tabs.flag.length?'flag':tabs.all.length?'all':tabs.extra.length?'extra':'areas');
  window.addEventListener('resize',marker);
  document.addEventListener('keydown',e=>{
    if(e.altKey || e.ctrlKey || e.metaKey || e.shiftKey || e.target.tagName==='SELECT' ||
       e.target.tagName==='TEXTAREA' || e.target===el('refGrid'))return;
    if(e.key==='ArrowRight' || e.key==='ArrowLeft'){
      e.preventDefault();
      show(index+(e.key==='ArrowRight'?1:-1));
    }
  });
}else{
  el('empty').hidden=false;
  el('more').open=true;
}
"""
