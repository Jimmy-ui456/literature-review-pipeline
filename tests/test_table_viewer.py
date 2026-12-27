"""Local page review. Only synthetic images and invented values are used here."""
from __future__ import annotations

import base64
import copy
import hashlib
import importlib.util
import io
import json
import re
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from litsearch.document_parse import DocumentBytes, Options, main, parse_document
from litsearch.table_viewer import review_html


def payload(html):
    return json.loads(re.search(rb'<script type="application/json" id="data">(.*?)</script>', html, re.S)[1])


def page_fixture():
    from PIL import Image, PngImagePlugin

    raw = io.BytesIO()
    meta = PngImagePlugin.PngInfo()
    meta.add_text("sample", "private-image-comment")
    with Image.new("RGB", (320, 180), "white") as image:
        image.paste((230, 26, 15), (90, 42, 118, 56))
        image.paste((12, 129, 65), (115, 122, 139, 138))
        image.save(raw, "PNG", pnginfo=meta)
    scan = {"image_size_pixels": [320, 180]}
    check = {"image_size_pixels": [180, 100], "region": {"origin_pixels": [30, 70],
             "page_size_pixels": [320, 180]}, "raw_matrices": [[["+1.45"]]], "compared_cells": 0,
             "different_cells": 0, "unmatched_cells": 1, "unmatched_check_cells": 1,
             "unmatched_positions": [{"matrix": 0, "row": 0, "column": 0, "bbox": [85, 52, 109, 68],
                                      "review_flags": [], "minimum_word_confidence": 88.0}]}
    report = {"source": {"path": "private-file-name.png", "sha256": hashlib.sha256(raw.getvalue()).hexdigest()},
              "status": "partial", "pages": [{"page": 1, "ocr": scan, "ocr_check": check, "status": "partial"}],
              "errors": [{"layer": "ocr_comparison", "error": "sensitive exception", "page": 1}],
              "tables": [{"id": "ocr-table-page-1", "method": "ocr_captioned_rules", "grid": [["C1"]],
                          "page": 1, "status": "unresolved", "cells": [{"row": 0, "column": 0,
                          "raw_text": "-03.50", "id": "C1", "bbox": [90, 42, 118, 56],
                          "coordinates": "image_pixels_top_left", "review_flags": ["check_sign"]}]}]}
    return raw.getvalue(), report


class OfflineReviewTests(unittest.TestCase):
    def test_xml_table_lookup_preserves_distinct_source_ids_and_grid_contents(self):
        from tests.test_jats_tables import article, wrap

        row = "<tr><td>T1</td><td>1.50</td></tr>"
        ids = ["T10", "T1", "t1", "", "&lt;/script&gt;"]
        raw = article("".join(wrap(row, name=name, label="Table A") for name in ids))
        source = DocumentBytes(raw, ".xml")
        out = io.BytesIO()
        report = parse_document(source, Options(), html_review=out)
        self.assertEqual(report, parse_document(source, Options()))
        html = out.getvalue()
        data = payload(html)
        self.assertEqual(data["sha256"], hashlib.sha256(raw).hexdigest())
        self.assertEqual([g["origin"] for g in data["groups"]], ["T10", "T1", "t1", "", "</script>"])
        self.assertTrue(all(g["label"] == "Table A" for g in data["groups"]))
        self.assertEqual([[c["value"] for c in g["cells"]] for g in data["groups"]], [["T1", "1.50"]] * 5)
        self.assertEqual(html.count(b"</script>"), 2)
        self.assertEqual(html.count(b'id="findTable"'), 1)
        self.assertEqual(html.count(b'id="find"'), 1)
        self.assertIn(b"#xmlGrid button", html)
        self.assertIn(b'id="xmlPanel"', html)
        self.assertEqual(html.count(b'id="detailPanel"'), 0)
        self.assertNotIn(b"#refGrid table", html)
        self.assertNotIn(b"@VIEW_CSS@", html)

    def test_image_review_only_includes_the_image_and_comparison_styles(self):
        raw, report = page_fixture()
        html = review_html(report, raw, ".png", 1_000_000, 1_000_000)
        self.assertIn(b"#canvas.full", html)
        self.assertIn(b"#refGrid table", html)
        self.assertIn(b'id="detailPanel"', html)
        self.assertEqual(html.count(b'id="xmlPanel"'), 0)
        for absent in (b'id="findTable"', b'id="lookup"', b"#xmlGrid button", b"@VIEW_CSS@"):
            self.assertNotIn(absent, html)

    def test_partial_second_pass_references_use_only_its_own_matrix(self):
        from openpyxl import load_workbook
        from litsearch.document_review import review_workbook

        raw, report = page_fixture()
        report["options"] = {"dpi": 150, "ocr_check_dpi": 300}
        check = report["pages"][0]["ocr_check"]
        left, top = "=sample", 'Size\n</script><b>(cm)'
        check["raw_matrices"] = [
            [["First", "Wrong label"], ["Other", "0.71"]],
            [["Name", top, "Unrelated title"], [left, "+1.45", "Unrelated value"]],
        ]
        check["unmatched_positions"][0].update(matrix=1, row=1, column=1)
        original = copy.deepcopy(report)
        html = review_html(report, raw, ".png", 1_000_000, 1_000_000)
        group = payload(html)["groups"][-1]
        self.assertEqual(group["id"], "复查表 2")
        self.assertIn("首读 1 格、复查 1 格未对齐", payload(html)["comparison"])
        self.assertEqual(group["references"], {"2,1": left, "1,2": top})
        self.assertEqual([(c["r"], c["c"], c["value"]) for c in group["cells"]], [(2, 2, "+1.45")])
        for absent in (b"Wrong label", b"Unrelated", b"</script><b>"):
            self.assertNotIn(absent, html)
        with review_workbook(report) as buffer:
            book = load_workbook(buffer)
            try:
                sheet = book["复查未对齐"]
                self.assertIn(payload(html)["comparison"], dict(book["来源与说明"].values)["两次 OCR"])
                self.assertEqual(sheet.max_row, 2)
                self.assertEqual([c.value for c in sheet[2][8:]], [None, left, top])
                self.assertEqual(sheet["J2"].data_type, "s")
                self.assertEqual(sheet["E2"].value, "+1.45")
                self.assertEqual(book["逐格复核"]["F2"].value, "-03.50")
            finally:
                book.close()
        self.assertEqual(report, original)

    def test_second_pass_label_gaps_do_not_get_filled_from_another_row(self):
        from litsearch.document_review import _unmatched_rows
        from litsearch.table_viewer import _groups

        _, report = page_fixture()
        check = report["pages"][0]["ocr_check"]
        check["unmatched_positions"][0].update(row=2, column=1)
        for left, top, expect_left, expect_top in (
                (None, "", "请回查原页", "（空白）"),
                ("Z" * 32768, "abc\x07", "完整内容见 document.json", "完整内容见 document.json")):
            check["raw_matrices"] = [[["ID", top], ["Label", "Other"], [left, "7.7"]]]
            row, = _unmatched_rows(report)
            self.assertEqual(row[9:], (expect_left, expect_top))
            self.assertEqual(list(_groups(report))[-1]["references"],
                             {"3,1": expect_left, "1,2": expect_top})

    def test_undecoded_glyphs_are_prioritized_in_both_views_and_desktop(self):
        from litsearch.document_review import _review_rows
        from litsearch.library_actions import _table_message
        from litsearch.table_viewer import _groups

        _, report = page_fixture()
        report["errors"] = []
        cell = report["tables"][0]["cells"][0]
        cell.update(raw_text="5 (cid:12)g", review_flags=["check_pdf_glyph"])
        original = copy.deepcopy(report)
        self.assertEqual(next(_groups(report))["cells"][0]["order"], 0)
        self.assertIn("未解码", next(_review_rows(report))[6])
        message, attention = _table_message(report, {"tables_with_cells": 1}, "3")
        self.assertTrue(attention)
        self.assertIn("1 格含未解码字符", message)
        self.assertEqual(report, original)

    def test_focus_preserves_both_readings_and_all_lower_priority_notes(self):
        from litsearch.document_review import _review_rows
        from litsearch.table_viewer import _groups

        _, report = page_fixture()
        report["options"] = {"ocr_check_dpi": 290}
        table = report["tables"][0]
        first = table["cells"][0]
        items = [(["check_ocr_difference"], {"raw_text": "-03.80"}),
                 (["check_ocr_warning"], {"raw_text": "-03.50", "review_flags": ["low_confidence"]}),
                 (["check_ocr_alignment"], None), (["low_confidence"], None), ([], None)]
        table["cells"] = []
        for i, (flags, other) in enumerate(items, 1):
            cell = dict(first, row=i, column=1, id=f"C{i}", review_flags=flags)
            if other is not None:
                cell["check_reading"] = other
            table["cells"].append(cell)
        original = copy.deepcopy(report)
        view = next(_groups(report))["cells"]
        rows = list(_review_rows(report))
        self.assertEqual([c["order"] for c in view], [0, 1, 1, 2, 2])
        self.assertEqual([c.get("ocrDiff") for c in view], ["number", None, None, None, None])
        self.assertEqual([r[6].startswith("重点") for r in rows], [True, True, True, False, False])
        self.assertEqual([bool(c["notes"]) for c in view], [True, True, True, True, False])
        self.assertEqual([r[15] for r in rows], ["-03.80", "-03.50", "", "", ""])
        self.assertTrue(all(r[5] == "-03.50" for r in rows))
        self.assertEqual(report, original)

    def test_ocr_difference_filter_requires_an_aligned_reading_with_a_real_difference(self):
        from litsearch.table_viewer import _cell

        def entry(value, second, flag="check_ocr_difference"):
            return _cell(1, 2, value, None, [flag], second=second)

        for first, second in (("-03.50", "-03.80"), ("Trace", "−0.1"), ("3 mg", "3 µg")):
            cell = entry(first, second)
            self.assertEqual((cell["ocrDiff"], cell["value"], cell["second"]), ("number", first, second))
        self.assertEqual(entry("Mass (mL)", "Mass (ml)")["ocrDiff"], "text")
        for cell in (entry("3", None), entry("3", "3"), entry("3", "4", "check_ocr_alignment"),
                     entry("1", "1", "check_ocr_warning")):
            self.assertNotIn("ocrDiff", cell)

    def test_weak_unpaired_numbers_are_prioritized_in_both_views_without_rewriting_the_report(self):
        from litsearch.document_review import _review_rows, _unmatched_rows
        from litsearch.table_viewer import _groups

        _, report = page_fixture()
        primary = report["tables"][0]
        check = report["pages"][0]["ocr_check"]
        base = primary["cells"][0]
        unpaired = check["unmatched_positions"][0]
        cases = [("59.73", 74.4), ("59.73", 80.0), ("Batch", 74.4), ("04.11", None), ("-0.034", 69)]
        primary["cells"] = [dict(base, row=i, column=1, id=f"C{i}", raw_text=text,
                                 minimum_word_confidence=score, review_flags=["check_ocr_alignment"])
                            for i, (text, score) in enumerate(cases, 1)]
        primary["cells"].append(dict(base, row=6, column=1, raw_text="6.5",
                                      minimum_word_confidence=74.4, review_flags=[]))
        check["raw_matrices"] = [[["", "Value"]] + [["", value] for value, _ in cases]]
        check["unmatched_positions"] = [dict(unpaired, row=i, column=1, minimum_word_confidence=score)
                                        for i, (_, score) in enumerate(cases, 1)]
        original = copy.deepcopy(report)
        first, second = list(_groups(report))
        focus = [True, False, False, False, True]
        self.assertEqual([r[6].startswith("重点") for r in _review_rows(report)], focus + [False])
        self.assertEqual([r[7].startswith("重点") for r in _unmatched_rows(report)], focus)
        for group, expected in ((first, focus + [False]), (second, focus)):
            self.assertEqual([c["order"] < 2 for c in group["cells"]], expected)
            self.assertIn("逐位", "".join(group["cells"][0]["notes"]))
            self.assertEqual(group["cells"][0]["value"], "59.73")
            self.assertIsNone(group["cells"][0]["second"])
        self.assertEqual(report, original)

    def test_show_only_actual_comparisons_in_the_summary(self):
        from litsearch.document_review import comparison_outcome

        report = {"pages": [{"page": 1}]}
        self.assertEqual(comparison_outcome(report), "")
        report["options"] = {"ocr_check_layout": "auto"}
        self.assertIn("未完成", comparison_outcome(report))
        check = {"compared_cells": 6, "different_cells": 1, "unmatched_cells": 2, "unmatched_check_cells": 0}
        report["pages"].append({"page": 2, "ocr_check": check})
        summary = comparison_outcome(report)
        for detail in ("对照 6 格", "1 格读数不同", "首读 2 格、复查 0 格未对齐", "共 2 页，仅 1 页"):
            self.assertIn(detail, summary)
        check.update(compared_cells=0, different_cells=0)
        self.assertIn("保留首读", comparison_outcome(report))
        check.update(unmatched_cells=0, unmatched_check_cells=5)
        self.assertIn("仅复查", comparison_outcome(report))
        check.update(unmatched_check_cells=0)
        self.assertIn("没有可对照", comparison_outcome(report))

    def test_fully_missing_grid_cannot_obscure_a_low_confidence_mismatch(self):
        from litsearch.document_review import _page_overview, _review_rows
        from litsearch.table_viewer import _groups

        _, report = page_fixture()
        report["pages"][0]["ocr_check"].update(unmatched_check_cells=0, raw_matrices=[], unmatched_positions=[])
        table = report["tables"][0]
        base = table["cells"][0]
        table["cells"] = [dict(base, row=i, column=1, id=str(i), review_flags=flags)
                          for i, flags in enumerate((["check_ocr_alignment"],
                              ["check_ocr_alignment", "low_confidence"]), 1)]
        cells = next(_groups(report))["cells"]
        self.assertEqual([c["order"] for c in cells], [2, 1])
        self.assertTrue(all(c["notes"] and c["second"] is None for c in cells))
        self.assertEqual([r[6].startswith("重点") for r in _review_rows(report)], [False, True])
        self.assertIn("复查未能拆出表格", next(_page_overview(report))[1])

    @unittest.skipUnless(all(importlib.util.find_spec(x) for x in ("PIL", "openpyxl")), "Review dependencies missing")
    def test_scanned_region_reaches_html_and_excel_without_creating_a_cell(self):
        from openpyxl import load_workbook
        from PIL import Image
        from litsearch.document_review import review_workbook
        raw, _ = page_fixture()
        area = {"label": "Table 3", "bbox": [70, 29, 98, 43], "coordinates": "image_pixels_top_left",
                "status": "located_only", "method": "ocr_caption_and_horizontal_rules"}
        scan = {"image_size_pixels": [280, 160], "quality": "confidence_only_not_validated",
                "region": {"origin_pixels": [20, 13], "page_size_pixels": [320, 180]},
                "table_detection": {"regions_to_review": [area]}, "table_candidates": []}
        with patch("litsearch.document_parse._ocr_image", return_value=scan):
            report = parse_document(DocumentBytes(raw, ".png"), Options(ocr="auto"))
        self.assertEqual(report["status"], "partial")
        self.assertEqual(report["errors"][0]["layer"], "table_region")
        self.assertFalse(report["tables"])
        region, = report["pages"][0]["table_regions"]
        self.assertEqual(region["bbox"], [90, 42, 118, 56])
        self.assertEqual(region["coordinates"], "page_pixels_top_left")
        self.assertEqual(area["bbox"], [70, 29, 98, 43])
        html = review_html(report, raw, ".png", 1_000_000, 1_000_000)
        group, = payload(html)["groups"]
        self.assertTrue(group["region"])
        self.assertFalse(group["cells"])
        self.assertEqual(group["id"], "Table 3")
        with Image.open(io.BytesIO(base64.b64decode(group["png"]))) as clip:
            self.assertEqual(clip.convert("RGB").getpixel((clip.width // 2, clip.height // 2)), (230, 26, 15))
        with review_workbook(report) as data:
            book = load_workbook(data)
            try:
                self.assertEqual(book["逐格复核"].max_row, 1)
                self.assertIn("1 处未拆格原表", book["来源与说明"]["B2"].value)
                self.assertIn("未拆格的原表区域 Table 3", book["来源与说明"]["B" + str(book["来源与说明"].max_row)].value)
            finally:
                book.close()

    def test_location_hints_respect_crops_and_do_not_duplicate_native_or_ocr_areas(self):
        from types import SimpleNamespace
        from litsearch.document_parse import _collect_scan_regions
        page = SimpleNamespace(rotation=0, cropbox=(10, 20, 210, 120))
        primary = {"image_size_pixels": [400, 200], "table_candidates": []}
        area = {"label": "Table 2", "bbox": [40, 40, 120, 120]}
        primary["table_detection"] = {"regions_to_review": [area]}
        other = {"label": "Table 4", "bbox": [500, 80, 720, 240]}
        second = {"image_size_pixels": [800, 400], "table_detection": {"regions_to_review": [
            dict(area, bbox=[80, 80, 240, 240]), other]}}
        data = {"ocr": primary, "ocr_check": second, "table_regions": [{"bbox": [30, 40, 70, 80]}]}
        self.assertTrue(_collect_scan_regions(data, page))
        native, added = data["table_regions"]
        self.assertEqual(added["reading"], "ocr_check")
        self.assertEqual(added["bbox"], other["bbox"])
        self.assertFalse(_collect_scan_regions({"ocr": primary}, page, [{"bbox": native["bbox"], "cells": [{}]}]))
        data = {"ocr": primary, "ocr_check": second}
        self.assertTrue(_collect_scan_regions(data))
        self.assertEqual([r["label"] for r in data["table_regions"]], ["Table 2", "Table 4"])
        primary["table_candidates"] = [{"cells": [{"bbox": [40, 40, 120, 120]}]}]
        second["table_detection"]["regions_to_review"].pop()
        self.assertFalse(_collect_scan_regions({"ocr": primary, "ocr_check": second}))

    def test_fragment_link_needs_a_unique_enclosing_area_on_the_same_page(self):
        from litsearch.table_viewer import _groups
        _, report = page_fixture()
        table = report["tables"][0]
        table["partial_region"] = "Table 7"
        area = {"label": "Table 7", "bbox": [64, 28, 180, 165], "coordinates": "page_pixels_top_left",
                "page_size_pixels": [320, 180], "reading": "ocr"}
        page = report["pages"][0]
        for regions, expected in (([area], "Table 7"), ([area, area], None), ([], None),
                                  ([dict(area, bbox=[64, 78, 180, 165])], None),
                                  ([dict(area, reading="ocr_check")], None)):
            with self.subTest(regions=regions):
                page["table_regions"] = regions
                self.assertEqual(next(_groups(report))["fragment"], expected)

    @unittest.skipUnless(importlib.util.find_spec("PIL"), "Pillow missing")
    def test_gap_overlay_uses_the_primary_region_and_never_becomes_a_value(self):
        raw, report = page_fixture()
        reading = report["pages"][0]["ocr"]
        reading.update(image_size_pixels=[280, 160],
                       region={"origin_pixels": [20, 13], "page_size_pixels": [320, 180]},
                       table_detection={"unassigned_ink": [
                           {"matrix": 0, "before_column": 1, "bbox": [115, 29, 160, 62]},
                           {"matrix": 1, "before_column": 1, "bbox": [5, 5, 10, 10]}]})
        table = report["tables"][0]
        table["cells"][0]["bbox"] = [70, 29, 98, 43]
        table["cells"].append(dict(table["cells"][0], id="C2", column=1, bbox=[175, 48, 200, 62]))
        table["grid"][0].append("C2")
        original = copy.deepcopy(report)
        html = review_html(report, raw, ".png", 1_000_000, 1_000_000)
        first, second = payload(html)["groups"]
        self.assertEqual(report, original)
        self.assertEqual(len(first["cells"]), 2)
        self.assertEqual(first["gaps"], [[57.0, 12.0, 102.0, 45.0]])
        self.assertFalse(second.get("gaps"))
        self.assertIn("虚线".encode(), html)

    @unittest.skipUnless(importlib.util.find_spec("PIL"), "Pillow missing")
    def test_paired_second_pass_gap_is_displayed_on_the_original_at_its_own_scale(self):
        raw, report = page_fixture()
        table = report["tables"][0]
        cell = table["cells"][0]
        cell["check_reading"] = {"raw_text": cell["raw_text"], "bbox": [120, 24, 176, 52],
                                 "matrix": 1, "review_flags": ["check_row_gap"]}
        cell["review_flags"].append("check_ocr_warning")
        check = report["pages"][0]["ocr_check"]
        check.update(image_size_pixels=[400, 200], region={"origin_pixels": [60, 60], "page_size_pixels": [640, 360]},
                     raw_matrices=[[["other"]], [[cell["raw_text"]]]], compared_cells=1, unmatched_cells=0,
                     unmatched_positions=[], unmatched_check_cells=0,
                     table_detection={"unassigned_rows": [
                         {"matrix": 1, "bbox": [128, 6, 152, 20]},
                         {"matrix": 0, "bbox": [160, 10, 176, 20]},
                         {"matrix": 1, "bbox": [0, 0, 15, 10]}]})
        original = copy.deepcopy(report)
        html = review_html(report, raw, ".png", 1_000_000, 1_000_000)
        group, = payload(html)["groups"]
        self.assertEqual(report, original)
        self.assertEqual(len(group["cells"]), 1)
        self.assertEqual(group.get("gaps"), [[16, 3, 28, 10]])
        self.assertTrue(any("漏行" in n for n in group["cells"][0]["notes"]))
        for case in ("distorted", "no_match", "duplicate"):
            changed = copy.deepcopy(report)
            if case == "distorted":
                changed["pages"][0]["ocr_check"]["region"]["page_size_pixels"][1] = 420
            elif case == "no_match":
                changed["tables"][0]["cells"][0].pop("check_reading")
            else:
                changed["pages"][0]["ocr"]["table_detection"] = {
                    "unassigned_rows": [{"matrix": 0, "bbox": [94, 33, 106, 40]}]}
            group, = payload(review_html(changed, raw, ".png", 1_000_000, 1_000_000))["groups"]
            self.assertEqual(len(group.get("gaps", [])), int(case == "duplicate"))

    def test_html_review_keeps_explicit_spans_and_anchor_positions(self):
        rows = (b'<tr><th rowspan="2">ID</th><th colspan="2">Count</th></tr>'
                b'<tr><th>A</th><th>B</th></tr>'
                b'<tr><td rowspan="2" colspan="2">Group</td><td>01</td></tr>'
                b'<tr><td>02</td></tr>'
                b'<tr><td>End</td><td></td></tr>')
        source = DocumentBytes(b"<table>" + rows + b"</table>", ".htm")
        view = io.BytesIO()
        report = parse_document(source, html_review=view)
        self.assertEqual(report, parse_document(source))
        html = view.getvalue()
        group, = payload(html)["groups"]
        self.assertEqual(group["headerDepth"], 2)
        cells = group["cells"]
        self.assertEqual([(c["r"], c["c"], c.get("rows", 1), c.get("cols", 1), c["value"])
                          for c in cells], [
            (1, 1, 2, 1, "ID"), (1, 2, 1, 2, "Count"),
            (2, 2, 1, 1, "A"), (2, 3, 1, 1, "B"),
            (3, 1, 2, 2, "Group"), (3, 3, 1, 1, "01"), (4, 3, 1, 1, "02"),
            (5, 1, 1, 1, "End"), (5, 2, 1, 1, ""), (5, 3, 1, 1, None),
        ])
        self.assertTrue(cells[-2]["notes"])
        self.assertTrue(cells[-1]["notes"])
        self.assertIn("（缺格）".encode(), html)
        self.assertIn("（空白）".encode(), html)
        self.assertNotIn(b"getContext('2d')", html)
        self.assertIsNone(report["human_review"])
        self.assertEqual(report["science_approval"], "none")

    def test_html_review_never_promotes_later_sections_or_row_labels_to_column_headings(self):
        raw = (b'<table><tr><th>Name</th><th>Rate</th></tr>'
               b'<tr><th scope="row">X</th><td>01</td></tr>'
               b'<tr><th colspan="2">Section B</th></tr>'
               b'<tr><td>Y</td><td>02</td></tr></table>'
               b'<table><tr><td>Caption candidate</td></tr>'
               b'<tr><th>Block A</th></tr><tr><th>Block B</th></tr><tr><td>20</td></tr></table>')
        view = io.BytesIO()
        report = parse_document(DocumentBytes(raw, ".html"), html_review=view)
        self.assertEqual([t["header_rows"] for t in report["tables"]], [[0, 2], [1, 2]])
        for group in payload(view.getvalue())["groups"]:
            self.assertNotIn("headerDepth", group)

    def test_html_values_are_inert_and_only_an_explicit_flag_creates_a_view(self):
        malicious = '</script><img src="https://example.invalid/x" onerror="bad()">'
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / "private-file-name.html"
            source.write_text("<table><tr><td>&lt;/script&gt;&lt;img src=&quot;https://example.invalid/x&quot;"
                              " onerror=&quot;bad()&quot;&gt;</td></tr></table>", encoding="utf8")
            out = Path(folder) / "out"
            with redirect_stdout(io.StringIO()) as stdout:
                self.assertEqual(main([str(source), "--review-html", "--out-dir", str(out)]), 0)
            self.assertEqual({p.name for p in out.iterdir()}, {"table_review.html", "document.json"})
            self.assertEqual(json.loads(stdout.getvalue())["review_html"], str(out / "table_review.html"))
            html = (out / "table_review.html").read_bytes()
            self.assertNotIn(malicious.encode(), html)
            self.assertNotIn(b"private-file-name", html)
            self.assertIn(b"default-src 'none'", html)
            self.assertNotIn(b"innerHTML", html)
            self.assertEqual(html.count(b"</script>"), 2)
            self.assertEqual(payload(html)["groups"][0]["cells"][0]["value"], malicious)
            script = re.search(rb"<script>(.*?)</script>", html, re.S)[1]
            self.assertIn(b"sha256-" + base64.b64encode(hashlib.sha256(script).digest()), html)
            doc = json.loads((out / "document.json").read_bytes())
            self.assertIsNone(doc["human_review"])
            self.assertEqual(doc["science_approval"], "none")

    def test_budget_counts_escaped_markup_and_multibyte_text_exactly(self):
        raw = '<table><tr><td>浓度 🧪 α&lt;3 &lt;/script&gt; \\u003c</td></tr></table>'.encode()
        report = parse_document(DocumentBytes(raw, ".html"))
        original = copy.deepcopy(report)
        html = review_html(report, raw, ".HTML", 1_000_000, 1_000_000)
        self.assertEqual(payload(html)["groups"][0]["cells"][0]["value"], "浓度 🧪 α<3 </script> \\u003c")
        self.assertIn("α\\u003c3 \\u003c/script>".encode(), html)
        self.assertEqual(html.count(b"</script>"), 2)
        self.assertEqual(review_html(report, raw, ".html", 1_000_000, len(html)), html)
        with self.assertRaisesRegex(ValueError, "max_output_bytes"):
            review_html(report, raw, ".html", 1_000_000, len(html) - 1)
        self.assertEqual(report, original)

    def test_budget_covers_the_entire_output_before_publication(self):
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / "simple.html"
            source.write_bytes(b"<table><tr><td>Hello</td></tr></table>")
            out = Path(folder) / "out"
            with redirect_stderr(io.StringIO()) as stderr:
                self.assertEqual(main([str(source), "--review-html", "--out-dir", str(out),
                                       "--max-output-bytes", "6000"]), 2)
            self.assertIn("max_output_bytes", stderr.getvalue())
            self.assertFalse(out.exists())

    @unittest.skipUnless(importlib.util.find_spec("PIL"), "Pillow missing")
    def test_local_clips_land_on_the_original_pixels_without_rewriting_the_report(self):
        from PIL import Image
        raw, report = page_fixture()
        original = copy.deepcopy(report)
        with patch("socket.create_connection", side_effect=AssertionError):
            html = review_html(report, raw, ".png", 1_000_000, 1_000_000)
        self.assertEqual(report, original)
        self.assertNotIn(b"private-file-name", html)
        self.assertNotIn(b"sensitive exception", html)
        first, second = payload(html)["groups"]
        self.assertEqual(first["cells"][0]["value"], "-03.50")
        self.assertEqual(second["cells"][0]["value"], "+1.45")
        self.assertFalse(first["secondary"])
        self.assertTrue(second["secondary"])
        for group, color in ((first, (230, 26, 15)), (second, (12, 129, 65))):
            with Image.open(io.BytesIO(base64.b64decode(group["png"]))) as clip:
                self.assertNotIn("sample", clip.info)
                self.assertLess(clip.width, 320)
                x, y, r, b = group["cells"][0]["box"]
                self.assertTrue(0 <= x < r <= clip.width and 0 <= y < b <= clip.height)
                self.assertEqual(clip.convert("RGB").getpixel((int((x + r) / 2), int((y + b) / 2))), color)

    @unittest.skipUnless(importlib.util.find_spec("PIL"), "Pillow missing")
    def test_cell_detail_reuses_the_validated_crop_and_leaves_the_ocr_pair_literal(self):
        raw, report = page_fixture()
        cell = report["tables"][0]["cells"][0]
        cell.update(raw_text="8.44 + 0.51", review_flags=["check_number_pair"])
        original = copy.deepcopy(report)
        html = review_html(report, raw, ".png", 1_000_000, 1_000_000)
        self.assertEqual(report, original)
        self.assertIn(b'<canvas id="detail"', html)
        self.assertIn(b'id="detailPanel" hidden', html)
        self.assertIn(b'<canvas id="headingDetail"', html)
        self.assertIn(b'id="headingPanel" class="detailFrame" hidden', html)
        group = payload(html)["groups"][0]
        self.assertEqual(html.count(group["png"].encode()), 1)
        self.assertEqual(group["cells"][0]["value"], "8.44 + 0.51")
        self.assertIn("±", group["cells"][0]["notes"][0])

        cell["bbox"] = [-1, 42, 102, 60]
        group = payload(review_html(report, raw, ".png", 1_000_000, 1_000_000))["groups"][0]
        self.assertNotIn("png", group)
        self.assertNotIn("box", group["cells"][0])

    @unittest.skipUnless(importlib.util.find_spec("PIL"), "Pillow missing")
    def test_numeric_warnings_on_unmatched_cells_are_not_buried_under_wrapped_labels(self):
        raw, report = page_fixture()
        report["tables"][0]["cells"][0]["review_flags"] = ["check_wrapped_label"]
        check = report["pages"][0]["ocr_check"]
        unmatched = check["unmatched_positions"][0]
        unmatched["review_flags"] = ["check_decimal_separator"]
        check["raw_matrices"] = [[["1245"]]]
        groups = payload(review_html(report, raw, ".png", 1_000_000, 1_000_000))["groups"]
        first, second = [g["cells"][0] for g in groups]
        self.assertLess(second["order"], first["order"])
        self.assertTrue(groups[1]["secondary"])
        self.assertIsNone(first["second"])
        self.assertEqual(second["value"], "1245")
        self.assertIn("小数点", second["notes"][0])

    @unittest.skipUnless(importlib.util.find_spec("PIL"), "Pillow missing")
    def test_fail_closed_on_new_source_bytes_or_an_excessive_render(self):
        raw, report = page_fixture()
        with self.assertRaisesRegex(ValueError, "changed"):
            review_html(report, raw + b"1", ".png", 1_000_000, 1_000_000)
        with self.assertRaisesRegex(ValueError, "max_pixels"):
            review_html(report, raw, ".png", 10_000, 1_000_000)
        with self.assertRaisesRegex(ValueError, "max_output_bytes"):
            review_html(report, raw, ".png", 1_000_000, 1000)

    @unittest.skipUnless(all(importlib.util.find_spec(name) for name in
                             ("reportlab", "pdfplumber", "PIL", "pypdfium2")), "PDF renderer missing")
    def test_native_pdf_uses_page_geometry_without_ocr_or_a_second_extraction(self):
        from scripts.two_column_pages import example
        raw, gold, _ = example("rules", 975522, 0)
        report = parse_document(DocumentBytes(raw, ".pdf"), Options())
        with patch("litsearch.document_parse._ocr_image", side_effect=AssertionError), \
                patch("litsearch.document_parse.parse_document", side_effect=AssertionError):
            view = payload(review_html(report, raw, ".pdf", 5_000_000, 2_000_000))
        group, = view["groups"]
        self.assertEqual(len(group["cells"]), sum(map(len, gold)))
        self.assertTrue(group["png"])
        self.assertEqual(group["cells"][0]["value"], gold[0][0])
        self.assertTrue(all(c["box"] for c in group["cells"]))
        report["pages"][0]["size_pdf_points"][0] += 50
        other = payload(review_html(report, raw, ".pdf", 5_000_000, 2_000_000))
        self.assertFalse(other["groups"][0].get("png"))
        self.assertTrue(other["groups"][0]["warning"])

    @unittest.skipUnless(all(importlib.util.find_spec(name) for name in
                             ("reportlab", "pdfplumber", "PIL", "pypdfium2")), "PDF renderer missing")
    def test_asymmetric_crop_projects_visible_content_and_rejects_cut_off_cells(self):
        from PIL import Image
        from reportlab.pdfgen.canvas import Canvas

        def crop(left):
            buf = io.BytesIO()
            pdf = Canvas(buf, pagesize=(470, 560), pageCompression=0)
            pdf.setCropBox((left, 12, 451, 490))
            pdf.setFillColorRGB(1, 0, 0)
            pdf.rect(143, 332, 12, 10, fill=1, stroke=0)
            pdf.setFillColorRGB(0, 0, 0)
            pdf.grid([60, 120, 178, 243], [413, 382, 352, 322])
            for r in range(3):
                for c in range(3):
                    pdf.drawString(63 + c * 60, 392 - r * 30, str(1 + 3 * r + c))
            pdf.showPage()
            pdf.save()
            raw = buf.getvalue()
            report = parse_document(DocumentBytes(raw, ".pdf"), Options())
            original = copy.deepcopy(report)
            view = payload(review_html(report, raw, ".pdf", 3_000_000, 2_000_000))
            self.assertEqual(report, original)
            group, = view["groups"]
            return group

        group = crop(32)
        self.assertTrue(group.get("png"), group.get("warning"))
        cell, = [c for c in group["cells"] if (c["r"], c["c"]) == (3, 2)]
        self.assertEqual(cell["source_box"], [120, 208, 178, 238])
        a, b, c, d = cell["box"]
        with Image.open(io.BytesIO(base64.b64decode(group["png"]))) as photo:
            self.assertEqual(photo.getpixel((round((a+c)/2), round((b+d)/2))), (255, 0, 0))
        partial = crop(88)
        self.assertFalse(partial.get("png"))
        self.assertTrue(partial.get("warning"))
        self.assertFalse(any("box" in c for c in partial["cells"]))
