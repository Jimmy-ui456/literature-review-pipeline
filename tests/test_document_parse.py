from __future__ import annotations

import contextlib
import hashlib
import importlib.util
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from litsearch.document_parse import (DocumentBytes, Options, ParseError, _continuations, _ocr_image,
                                      _merge_pdf_wrapped_rows, _TablePage, _pdf_text_extension,
                                      _pdf_table, _stop_tree, main, parse_bounded,
                                      parse_document, parse_tsv, selected_pages)


TSV = "level\tpage_num\tblock_num\tpar_num\tline_num\tword_num\tleft\ttop\twidth\theight\tconf\ttext\n"


def fake_engine(command, **kwargs):
    # Actual adapter writes PNG and reads engine file; only binary unavailable.
    kwargs["stdout"].write((TSV +
        "5\t1\t1\t1\t1\t1\t10\t10\t30\t10\t95\tDose\n"
        "5\t1\t1\t1\t1\t2\t100\t10\t30\t10\t95\tValue\n"
        "5\t1\t1\t1\t2\t1\t10\t30\t30\t10\t92\tA\n"
        "5\t1\t1\t1\t2\t2\t100\t30\t30\t10\t52\t0.4\n").encode())
    kwargs["stdout"].flush()
    return SimpleNamespace(pid=12345, poll=lambda: 0, wait=lambda timeout: 0)


class DocumentParseTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def html(self, text):
        path = self.root / "table.html"
        path.write_bytes(text.encode("utf-8"))
        return path

    def test_explicit_multirow_headers_spans_units_and_footer(self):
        source = ("<table><caption>Table S1 supplement</caption><thead>"
                  "<tr><th rowspan='2'>Strain</th><th colspan='2'>Yield (g/L)</th></tr>"
                  "<tr><th>A</th><th>B</th></tr></thead><tbody>"
                  "<tr><td>X</td><td>0.4 ± 0.1*</td><td></td></tr></tbody>"
                  "<tfoot><tr><td colspan='3'>* n not reported</td></tr></tfoot></table>"
                  "<p>Supplement note &amp; detail.</p>")
        path = self.html(source)
        report = parse_document(path)
        table = report["tables"][0]
        self.assertEqual(report["source"]["sha256"], hashlib.sha256(path.read_bytes()).hexdigest())
        self.assertEqual(table["header_rows"], [0, 1])
        self.assertEqual(table["raw_matrix"][0], ["Strain", "Yield (g/L)", None])
        self.assertEqual(table["grid"][0][0], table["grid"][1][0])
        self.assertEqual(table["raw_matrix"][2], ["X", "0.4 ± 0.1*", ""])
        self.assertEqual(table["caption"]["raw_text"], "Table S1 supplement")
        self.assertEqual(table["notes"][0]["association"], "explicit_tfoot")
        self.assertIn("Supplement note & detail.", table["notes"][1]["raw_text"])
        self.assertIn("(g/L)", table["unit_candidates"])
        self.assertEqual(table["raw_html"], source[:source.index("</table>") + 8])
        self.assertEqual(report["science_approval"], "none")
        self.assertIsNone(report["human_review"])
        self.assertEqual(path.read_text(encoding="utf-8"), source)

    def test_html_offsets_survive_mixed_newlines_and_distant_tables(self):
        a = "<th>Δ &amp; A</th>"
        b = "<td\n title='例'>试验\r\n4</td >"
        c = "<td>35</td>"
        first = f"<table><tr>{a}{b}</tr></table>"
        second = f"<TABLE>\r<tr>{c}</tr>\n</TABLE >"
        source = ("<p>🧭 方向</p>\r\n" + first + "<!--" + "\n" * 4096 +
                  "-->\r第二张" + second + "\n" * 512)
        report = parse_document(self.html("\ufeff" + source))
        one, two = report["tables"]
        for item, markup in ((one, first), (one["cells"][0], a), (one["cells"][1], b),
                             (two, second), (two["cells"][0], c)):
            start = source.index(markup)
            self.assertEqual(item["source_start"], start)
            self.assertEqual(item["source_line"], 1 + source.count("\n", 0, start))
            self.assertEqual(item["raw_html"], markup)

    def test_exact_whitespace_and_entity_text_preserved(self):
        report = parse_document(self.html("<table><tr><td> A &amp; B\n  0.4 g </td></tr></table>"))
        cell = report["tables"][0]["cells"][0]
        self.assertEqual(cell["raw_text"], " A & B\n  0.4 g ")
        self.assertIn("&amp;", cell["raw_html"])
        self.assertEqual(report["tables"][0]["header_status"], "unresolved")

    def test_html_rendered_boundaries_do_not_create_numbers(self):
        for contents, expected in (("1<br>2", "1\n2"),
                                   ("<div>1</div><div>2</div>", "1\n2\n"),
                                   ("<p>0.4</p><p>g</p>", "0.4\ng\n")):
            with self.subTest(contents=contents):
                source = "<div>Outside1</div><div>Outside2</div><table><tr><td>" + contents + "</td></tr></table>"
                result = parse_document(self.html(source))
                table = result["tables"][0]
                self.assertEqual(table["raw_matrix"], [[expected]])
                self.assertEqual(table["cells"][0]["raw_html"], "<td>" + contents + "</td>")
                self.assertIn("newlines", table["cells"][0]["text_reconstruction"])
                self.assertIn("Outside1\nOutside2\n", result["pages"][0]["native"]["text"])
                self.assertIn("source_html retained", result["pages"][0]["native"]["text_reconstruction"])

    def test_html_mismatched_table_structure_rejected(self):
        for source in ("<table><tr><th>0.4</td></tr></table>",
                       "<table><tr><td>0.4</th></tr></table>",
                       "<table><tbody><tr><td>1</td></tr></thead></table>",
                       "<table><tr><td>1</td></tr></tr></table>",
                       "<table><caption>test</table>",
                       "<table><td>1</td></table>"):
            with self.subTest(source=source), self.assertRaises(ParseError):
                parse_document(self.html(source))

    def test_html_padded_case_closing_markup_preserved(self):
        source = "<TABLE><TR><TD>0.4 g</TD   ></TR ></TABLE >"
        table = parse_document(self.html(source))["tables"][0]
        self.assertEqual(table["raw_html"], source)
        self.assertEqual(table["cells"][0]["raw_html"], "<TD>0.4 g</TD   >")

    def test_html_unresolved_structure_is_not_guessed(self):
        for content in ("<table><tr><td rowspan='0'>x</td></tr></table>",
                        "<table><tr><td colspan='-1'>x</td></tr></table>",
                        "<table><tr><td colspan='a'>x</td></tr></table>",
                        "<table><tr><td rowspan='2'>x</td></tr></table>",
                        "<table><tr><td><table></table></td></tr></table>",
                        "<table><tr><td>x</td></tr>"):
            with self.subTest(content=content), self.assertRaises(ParseError):
                parse_document(self.html(content))

    def test_html_rowspan_cannot_cross_row_group_instances(self):
        anchor = "<tr><td rowspan='2'>0.4</td></tr>"
        next_row = "<tr><td>0.7</td></tr>"
        cases = (
            f"<thead>{anchor}</thead><tbody>{next_row}</tbody>",
            f"<tbody>{anchor}</tbody><tbody>{next_row}</tbody>",
            f"<tbody>{anchor}</tbody><tfoot>{next_row}</tfoot>",
            f"<tfoot>{anchor}</tfoot>{next_row}",
            f"{anchor}<tbody>{next_row}</tbody>",
            f"<tbody>{anchor}</tbody>{next_row}",
            f"{anchor}<tbody></tbody>{next_row}",
        )
        for groups in cases:
            with self.subTest(groups=groups), self.assertRaisesRegex(ParseError, "rowspan crosses a row group"):
                parse_document(self.html(f"<table>{groups}</table>"))

    def test_html_rowspans_stay_within_each_normal_group(self):
        implicit = "<tr><td rowspan='2'>A</td><td>0.4*</td></tr>\n<!-- comment --><tr><td>0.7</td></tr>"
        groups = ("<tbody><tr><td rowspan='2'>B</td><td>1.4</td></tr><tr><td>1.7</td></tr></tbody>"
                  "<tbody><tr><td>C</td><td>2.4</td></tr></tbody>"
                  "<tfoot><tr><td colspan='2'>* n not reported &amp; pending</td></tr></tfoot>")
        source = f"<table>{implicit}{groups}</table>"
        table = parse_document(self.html(source))["tables"][0]
        self.assertEqual(table["raw_matrix"], [
            ["A", "0.4*"], [None, "0.7"], ["B", "1.4"], [None, "1.7"],
            ["C", "2.4"], ["* n not reported & pending", None],
        ])
        self.assertEqual(table["grid"][0][0], table["grid"][1][0])
        self.assertEqual(table["grid"][2][0], table["grid"][3][0])
        self.assertNotEqual(table["grid"][3][0], table["grid"][4][0])
        self.assertEqual(table["raw_html"], source)
        self.assertEqual(table["notes"][0]["association"], "explicit_tfoot")
        self.assertEqual(table["notes"][0]["raw_text"], "* n not reported & pending")

    def test_html_template_content_is_inert_for_rows_cells_and_text(self):
        for inactive in (
            "<template><tbody></tbody></template>",
            ("<template><tbody></tbody>ignored text<template>"
             "<table><tr><td>ignored cell</td></tr></table></template></template>"),
        ):
            with self.subTest(inactive=inactive):
                source = (f"<table><tr><td rowspan='2'>A</td><td>0.4</td></tr>{inactive}"
                          "<tr><td>0.7<template>ignored inline text</template></td></tr></table>")
                report = parse_document(self.html(source))
                self.assertEqual(len(report["tables"]), 1)
                table = report["tables"][0]
                self.assertEqual(table["raw_matrix"], [["A", "0.4"], [None, "0.7"]])
                self.assertEqual(table["grid"][0][0], table["grid"][1][0])
                self.assertNotIn("ignored", report["pages"][0]["native"]["text"])
                self.assertEqual(table["raw_html"], source)

    def test_html_unresolved_template_boundaries_are_rejected(self):
        for source in (
            "<table><template/><tr><td>A</td></tr></table>",
            "<table><template><template/><tr><td>A</td></tr></template></table>",
            "<table><template><tr><td>A</td></tr></table>",
            "<table></template><tr><td>A</td></tr></table>",
        ):
            with self.subTest(source=source), self.assertRaisesRegex(ParseError, "template"):
                parse_document(self.html(source))

    def test_html_grid_bombs_rejected(self):
        with self.assertRaises(ParseError):
            parse_document(self.html("<table><tr><td colspan='999999'>x</td></tr></table>"))
        with self.assertRaises(ParseError):
            parse_document(self.html("<table><tr><td colspan='20'>x</td></tr></table>"),
                           Options(max_cells=10))

    def test_global_expanded_grid_bound_and_body_row_headers(self):
        with self.assertRaisesRegex(ParseError, "Document HTML grid"):
            parse_document(self.html("<table><tr><td colspan='3'>A</td></tr></table>" * 2),
                           Options(max_cells=5))
        result = parse_document(self.html("<table><tr><th scope='row'>A</th><td>1</td></tr></table >"))
        self.assertEqual(result["tables"][0]["header_rows"], [])
        self.assertTrue(result["tables"][0]["raw_html"].endswith("</table >"))

    def test_changed_local_source_invalidates_extraction(self):
        for replacement in (b"xyz", b"ab", b"abcd"):
            path = self.html("abc")
            with patch("litsearch.document_parse._TablesHTML.finish", side_effect=lambda: path.write_bytes(replacement)):
                with self.assertRaisesRegex(ParseError, "Source changed"):
                    parse_document(path)

    def test_empty_corrupt_inputs_and_limits(self):
        path = self.html("")
        with self.assertRaises(ParseError):
            parse_document(path)
        path = self.html("<html><script>abc</script></html>")
        with self.assertRaises(ParseError):
            parse_document(path)
        path = self.root / "bad.pdf"
        path.write_bytes(b"not pdf")
        with self.assertRaises(ParseError):
            parse_document(path)
        path = self.html("text")
        with self.assertRaises(ParseError):
            parse_document(path, Options(max_input_bytes=1))
        with self.assertRaises(ParseError):
            parse_document(path, Options(max_output_bytes=1))
        with self.assertRaises(ParseError):
            parse_document(path, Options(max_seconds=1e-12))

    def test_page_selection_rejects_invalid_and_large_ranges(self):
        self.assertEqual(selected_pages("3,1-2,2", 5, 3), [1, 2, 3])
        for spec in ("0", "4-1", "6", "a", "1-10000000"):
            with self.assertRaises(ParseError):
                selected_pages(spec, 5, 3)
        with self.assertRaises(ParseError):
            selected_pages("", 1000, 10)

    def test_invalid_options(self):
        for opts in (Options(dpi=1000), Options(language="-c evil"), Options(max_seconds=float("nan")),
                     Options(max_cells=0), Options(min_ocr_confidence=200), Options(ocr="maybe")):
            with self.assertRaises(ParseError):
                opts.validate()

    def test_cli_output_collision_prevents_parsing(self):
        target = self.root / "out"
        target.mkdir()
        marker = target / "keep"
        marker.write_text("keep", encoding="utf-8")
        with patch("litsearch.document_parse._bounded_result") as extract:
            self.assertEqual(main([str(self.html("text")), "--out-dir", str(target)]), 2)
            extract.assert_not_called()
        self.assertEqual(marker.read_text(), "keep")

    def test_cli_reparse_parent_rejected(self):
        from litsearch.document_parse import _fresh_output
        original = Path.lstat
        parent = self.root / "redirect"
        def lstat(path):
            if path == parent:
                return SimpleNamespace(st_mode=0, st_file_attributes=0x400)
            return original(path)
        with patch.object(Path, "lstat", lstat), self.assertRaisesRegex(ParseError, "reparse"):
            _fresh_output(parent / "out")

    def test_cli_isolated_html_writes_only_report(self):
        target = self.root / "fresh"
        self.assertEqual(main([str(self.html("<table><tr><td>0.4 g</td></tr></table>")),
                               "--out-dir", str(target)]), 0)
        self.assertEqual([p.name for p in target.iterdir()], ["document.json"])
        data = json.loads((target / "document.json").read_text(encoding="utf-8"))
        self.assertEqual(data["schema_version"], "document-parse/1")

    def test_cli_review_book_preserves_literals_spans_and_pending_state(self):
        from openpyxl import load_workbook

        source = self.html("<table><tr><th colspan='2'>Group</th><th>Note</th></tr>"
                           "<tr><td>001</td><td>+0.40</td><td>=1+1</td></tr>"
                           "<tr><td>002</td><td>-3.00</td><td>#N/A</td></tr></table>")
        target = self.root / "with-review"
        self.assertEqual(main([str(source), "--out-dir", str(target), "--review-xlsx"]), 0)
        self.assertEqual({p.name for p in target.iterdir()}, {"document.json", "table_review.xlsx"})
        report = json.loads((target / "document.json").read_bytes())
        self.assertEqual(report, parse_document(source))
        self.assertIsNone(report["human_review"])
        self.assertEqual(report["science_approval"], "none")
        book = load_workbook(target / "table_review.xlsx")
        self.addCleanup(book.close)
        sheet = book["逐格复核"]
        self.assertEqual(sheet.freeze_panes, "F2")
        self.assertEqual(sheet.auto_filter.ref, "A1:O9")
        self.assertEqual([c.value for c in sheet["F"][1:]],
                         ["Group", "Note", "001", "+0.40", "=1+1", "002", "-3.00", "#N/A"])
        self.assertTrue(all(c.data_type == "s" for c in sheet["F"][1:]))
        self.assertEqual([sheet[k].value for k in ("D2", "E2", "L2", "E3", "D4")], [1, 1, 2, 3, 2])
        self.assertEqual(sheet["J2"].value, "HTML")
        self.assertIn(report["source"]["sha256"], [c.value for c in book["来源与说明"]["B"]])
        small = self.root / "small"
        size = (target / "document.json").stat().st_size
        self.assertEqual(main([str(source), "--out-dir", str(small), "--review-xlsx",
                               "--max-output-bytes", str(size + 1000)]), 2)
        self.assertFalse(small.exists())

    def test_empty_table_export_opens_on_explanation_without_fake_data_rows(self):
        from openpyxl import load_workbook

        target = self.root / "without-tables"
        self.assertEqual(main([str(self.html("<p>Only prose</p>")), "--out-dir", str(target),
                               "--review-xlsx"]), 0)
        book = load_workbook(target / "table_review.xlsx")
        self.addCleanup(book.close)
        self.assertEqual(book.active.title, "来源与说明")
        self.assertEqual(book["逐格复核"].max_row, 1)
        self.assertIn("未定位到表格", book.active["B2"].value)
        self.assertIn("第 1 页", [row[0] for row in book.active.values])

    def test_review_overview_lists_partial_and_unprocessed_pages_without_exposing_errors(self):
        from openpyxl import load_workbook
        from litsearch.document_review import review_workbook

        report = {"status": "partial", "source": {"sha256": "a" * 64}, "total_pages": 8,
                  "tables": [{"id": "s1", "page": 3, "method": "pdf_lines", "status": "untrusted"}],
                  "pages": [{"page": 3, "status": "partial"}, {"page": 6, "status": "partial"},
                            {"page": 7, "status": "pending_review"}],
                  "errors": [{"page": 3, "errors": [{"layer": "table_detection", "error": "=PRIVATE()"}]},
                             {"page": 6, "layer": "ocr", "error": "private file path"}]}
        with review_workbook(report) as stream:
            book = load_workbook(stream)
        self.addCleanup(book.close)
        self.assertEqual(book.active.title, "来源与说明")
        rows = dict(list(book.active.values)[1:])
        self.assertIn("3 / 8", rows["本次处理页数"])
        self.assertIn("结构", rows["第 3 页"])
        self.assertIn("未提取单元格", rows["第 3 页"])
        self.assertEqual(rows["有单元格可复核的表格候选数"], 0)
        self.assertEqual(rows["未提取单元格的候选数"], 1)
        self.assertIn("OCR", rows["第 6 页"])
        self.assertIn("未定位到表格", rows["第 7 页"])
        self.assertNotIn("第 4 页", rows)
        self.assertNotIn("private", str(rows).lower())
        self.assertEqual(book["逐格复核"].max_row, 2)

    def test_layout_only_warnings_stay_visible_without_counting_as_numeric_checks(self):
        from openpyxl import load_workbook
        from litsearch.document_review import review_workbook

        report = {"status": "partial", "source": {"sha256": "b" * 64},
                  "pages": [{"page": 2, "status": "partial"}],
                  "errors": [{"page": 2, "errors": [{"layer": "table_detection", "error": "private"}]}],
                  "tables": [{"id": "s1", "page": 2, "method": "pdfplumber_geometry", "status": "untrusted",
                              "failure_reason": "missing_distinct_header_or_caption_anchor",
                              "bbox": [18, 95, 450, 620], "cells": []}]}
        with review_workbook(report) as stream:
            book = load_workbook(stream)
        self.addCleanup(book.close)
        info = dict(list(book["来源与说明"].values)[1:])
        self.assertEqual(info["待优先核对的行数"], 0)
        self.assertEqual(info["待回查版面的行数"], 1)
        self.assertIn("正文", info["第 2 页"])
        self.assertIn("未找到可靠的表格", info["第 2 页"])
        self.assertNotIn("个候选", info["第 2 页"])
        self.assertEqual(info["解析状态"], "partial")
        sheet = book["逐格复核"]
        self.assertEqual(sheet["A2"].value, "回查版面")
        self.assertEqual(sheet["M2"].value, "18.00, 95.00, 450.00, 620.00")
        self.assertIsNone(sheet["F2"].value)
        self.assertIn("表头", sheet["G2"].value)

    def test_ocr_column_is_explicit_and_requires_enabled_ocr(self):
        source = self.html("<p>Example</p>")
        target = self.root / "no-ocr"
        self.assertEqual(main([str(source), "--out-dir", str(target), "--ocr-layout", "column"]), 2)
        self.assertFalse(target.exists())

    def test_cli_budget_matches_written_utf8_bytes_with_unicode_input(self):
        path = self.html("<p>" + "测试文字" * 200 + "</p>")
        probe_limit = 9999
        report = parse_document(path, Options(max_output_bytes=probe_limit))
        compact = json.dumps(report, ensure_ascii=False, separators=(",", ":")) + "\n"
        exact_limit = len(compact.encode("utf-8"))
        self.assertEqual(len(str(exact_limit)), len(str(probe_limit)))
        target = self.root / "exact"
        self.assertEqual(main([str(path), "--out-dir", str(target),
                               "--max-output-bytes", str(exact_limit)]), 0)
        result = (target / "document.json").read_bytes()
        self.assertEqual(len(result), exact_limit)
        self.assertEqual(json.loads(result)["pages"], report["pages"])
        over_limit = self.root / "over-limit"
        self.assertEqual(main([str(path), "--out-dir", str(over_limit),
                               "--max-output-bytes", str(exact_limit - 1)]), 2)
        self.assertFalse(over_limit.exists())

    def test_chunked_report_matches_compact_json_including_unicode_and_nested_arrays(self):
        from litsearch.document_parse import _report_json, _report_bytes
        text = ('汉字"\\\n😀' * 11_000) + 'μ'
        glyphs = [{"text": chr(i + 1), "x0": i * .1} for i in range(260)]
        cells = [{"raw_text": text, "raw_characters": glyphs}, {"raw_text": "001"}]
        report = {"pages": [{"native": {"characters": glyphs}, "ocr": None}],
                  "tables": [{"cells": cells, "raw_matrix": [[text]]}], "status": "partial"}
        expected = json.dumps(report, ensure_ascii=False, separators=(",", ":")) + "\n"
        self.assertEqual("".join(_report_json(report)), expected)
        size = len(expected.encode("utf-8"))
        self.assertEqual(_report_bytes(report, size), size)
        with self.assertRaisesRegex(ParseError, "max_output_bytes"):
            _report_bytes(report, size - 1)
        with self.assertRaisesRegex(ParseError, "invalid JSON"):
            _report_bytes({"x": float("nan")}, 2000)

    def test_export_reuses_worker_measurement_at_combined_byte_limit(self):
        from litsearch import document_parse as dp

        source = self.html('<table><tr><td>汉字 "😀" &amp; \\</td></tr></table>')
        limit = 90_000
        opts = Options(max_output_bytes=limit)
        html = io.BytesIO()
        expected = parse_document(source, opts, html_review=html)
        compact = (json.dumps(expected, ensure_ascii=False, separators=(",", ":")) + "\n").encode()
        # Keep the workbook size deterministic despite ZIP timestamps.
        remaining = limit - len(compact) - len(html.getvalue())
        self.assertGreater(remaining, 0)
        book = b"x" * remaining
        exact = self.root / "exact-combined"
        small = self.root / "over-combined"
        with patch("litsearch.document_review.review_workbook", side_effect=lambda _: io.BytesIO(book)), \
                patch.object(dp, "_report_bytes", wraps=dp._report_bytes) as remeasure:
            report, _ = dp.export_document(source, opts, exact, review_html=True, review_xlsx=True)
            # Both limits have the same digit count in the report.
            with self.assertRaisesRegex(ParseError, "Combined JSON and review workbook/HTML"):
                dp.export_document(source, Options(max_output_bytes=limit - 1), small,
                                   review_html=True, review_xlsx=True)
        self.assertEqual(report, expected)
        self.assertEqual((exact / "document.json").read_bytes(), compact)
        self.assertEqual((exact / "table_review.html").read_bytes(), html.getvalue())
        self.assertEqual((exact / "table_review.xlsx").read_bytes(), book)
        self.assertFalse(small.exists())
        remeasure.assert_not_called()

    def test_multi_page_input_stops_before_decoding_unaffordable_pages(self):
        fake = Mock(n_frames=12)
        engine = SimpleNamespace(open=lambda _: nullcontext(fake))
        ocr = {"table_candidates": [], "text": "case" * 500, "quality": "confidence_only_not_validated"}
        with patch("litsearch.document_parse._dependency", return_value=engine), \
             patch("litsearch.document_parse._ocr_image", return_value=ocr) as adapter, \
             self.assertRaisesRegex(ParseError, "max_output_bytes"):
            parse_document(DocumentBytes(b"fixture", ".tiff"),
                           Options(ocr="always", max_output_bytes=3200))
        self.assertEqual(adapter.call_count, 2)

    def test_bounded_worker_timeout(self):
        with self.assertRaises(ParseError):
            parse_bounded(self.html("text"), Options(max_seconds=.001))

    def test_table_extension_groups_only_in_bounds_before_wrapping(self):
        words = [dict(x0=x, x1=x+2, top=y, bottom=y+4, text=t)
                 for x, y, t in [(-5, 100, "out"), (1, 102, "left"), (25, 104, "right"),
                                 (12, 112, "wrap"), (12, 116, "late")]]
        page = SimpleNamespace(extract_words=lambda: words)
        self.assertEqual(_pdf_text_extension(page, (0, 0, 30, 100), [0, 10, 20, 30]),
                         (["left", "\nwrap", "right"], 116))

    def test_continuation_only_candidate_no_header_fill(self):
        first = {"id": "a", "page": 1, "caption": {"raw_text": "Table 2 Results"},
                 "raw_matrix": [["Dose", "g/L"]]}
        second = {"id": "b", "page": 2, "caption": {"raw_text": "Table 2 (continued)"},
                  "raw_matrix": [["X", None]]}
        third = {"id": "c", "page": 3, "caption": {"raw_text": "Results"},
                 "raw_matrix": [["A", "B"]]}
        _continuations([first, second, third])
        self.assertEqual(second["continuation"]["candidate_ids"], ["a"])
        self.assertFalse(second["continuation"]["merged"])
        self.assertEqual(second["raw_matrix"], [["X", None]])
        self.assertNotIn("continuation", third)

    def test_pdf_wrapped_row_requires_multiple_alignment_and_text_clues(self):
        def row_cells(row, values, top):
            return [{"id": f"c{row}-{column}", "row": row, "column": column,
                     "bbox": [column * 100, top, (column + 1) * 100, top + 10],
                     "raw_text": value, "raw_characters": []}
                    for column, value in enumerate(values)]
        wrapped = {"id": "table-wrapped",
                   "raw_matrix": [["E. coli", "Escherichia coli sub sp. ATCC9637", "Laboratory"],
                                  ["ATCC9637", "", "stored"]],
                   "cells": row_cells(0, ["E. coli", "Escherichia coli sub sp. ATCC9637", "Laboratory"], 10)
                            + row_cells(1, ["ATCC9637", "", "stored"], 20),
                   "grid": []}
        _merge_pdf_wrapped_rows(wrapped)
        self.assertEqual(wrapped["raw_matrix"], [["E. coli\nATCC9637",
                                                  "Escherichia coli sub sp. ATCC9637",
                                                  "Laboratory\nstored"]])

        sparse = {"id": "table-sparse",
                  "raw_matrix": [["Strains", "Count", "Source"], ["", "2", "y"]],
                  "cells": row_cells(0, ["Strains", "Count", "Source"], 10)
                           + row_cells(1, ["", "2", "y"], 20),
                  "grid": []}
        _merge_pdf_wrapped_rows(sparse)
        self.assertEqual(sparse["raw_matrix"], [["Strains", "Count", "Source"], ["", "2", "y"]])

    def test_tsv_invalid_boxes_and_header(self):
        with self.assertRaises(ParseError):
            parse_tsv("text\nabc\n", 100, 100)
        for box in ("-1\t1\t20\t10", "95\t1\t20\t10"):
            with self.assertRaises(ParseError):
                parse_tsv(TSV + "5\t1\t1\t1\t1\t1\t" + box + "\t99\tx\n", 100, 100)

    def test_tsv_exact_schema_cannot_overwrite_word(self):
        row = "5\t1\t1\t1\t1\t1\t10\t10\t20\t10\t99\t0.4g\n"
        for raw in (TSV.rstrip("\n") + "\ttext\n" + row.rstrip("\n") + "\t4.0g\n",
                    TSV + row.rstrip("\n") + "\t4.0g\n",
                    TSV + "\t".join(row.rstrip("\n").split("\t")[:-1]) + "\n",
                    TSV.replace("conf", "text") + row):
            with self.subTest(raw=raw), self.assertRaises(ParseError):
                parse_tsv(raw, 100, 100)
        self.assertEqual(parse_tsv(TSV + row, 100, 100)[0]["raw_text"], "0.4g")

    @unittest.skipUnless(importlib.util.find_spec("PIL"), "Pillow optional")
    def test_zero_width_spaces_at_the_scan_edge_stay_in_raw_tsv_only(self):
        from PIL import Image
        from litsearch.document_parse import _ocr_issues

        edge = "5\t1\t1\t1\t1\t1\t0\t10\t0\t12\t95\t   \n"
        corner = "5\t1\t8\t1\t1\t1\t0\t0\t0\t0\t95.000000\t \n"
        reading = "5\t1\t1\t1\t2\t1\t10\t30\t20\t12\t98\t7.42\n"

        def photo(row, limit=100):
            def engine(command, **kw):
                kw["stdout"].write((TSV + row + reading).encode())
                kw["stdout"].flush()
                return SimpleNamespace(pid=12345, poll=lambda: 0, wait=lambda timeout: 0)

            with patch("litsearch.document_parse.shutil.which", return_value="fake-tesseract"), \
                 patch("litsearch.document_parse.subprocess.Popen", side_effect=engine):
                return _ocr_image(Image.new("RGB", (100, 100)), 1, Options(max_cells=limit), time.monotonic() + 10)

        with self.assertRaises(ParseError):
            parse_tsv(TSV + edge, 100, 100)
        result = photo(edge)
        self.assertEqual(result["raw_tsv"], TSV + edge + reading)
        self.assertEqual([w["raw_text"] for w in result["words"]], ["7.42"])
        self.assertEqual(result["table_detection"]["empty_edge_markers"], 1)
        self.assertIn("ocr_layout", [e["layer"] for e in _ocr_issues(result)])
        self.assertEqual(result["status"], "pending_review")
        together = photo(edge + corner)
        self.assertEqual(together["raw_tsv"], TSV + edge + corner + reading)
        self.assertEqual([w["raw_text"] for w in together["words"]], ["7.42"])
        self.assertEqual(together["table_detection"]["empty_edge_markers"], 2)
        with self.assertRaises(ParseError):
            parse_tsv(TSV + corner, 100, 100)
        with self.assertRaisesRegex(ParseError, "max_cells"):
            photo(edge, 1)
        with self.assertRaisesRegex(ParseError, "max_cells"):
            photo(corner, 1)
        for bad in (edge + edge, edge.replace("95", "nan"), edge.replace("95", "102"),
                    corner + corner, corner.replace(" \n", "0\n"), corner.replace(" \n", "\n"),
                    corner.replace(" \n", "\u00a0\n"), corner.replace("95.000000", "-1"),
                    corner.replace("\t0\t0\t0\t0\t", "\t0\t0\t9\t0\t"),
                    corner.replace("\t0\t0\t0\t0\t", "\t0\t1\t0\t0\t"),
                    edge.replace("   ", " 0 "), edge.replace("   ", "\u200b"),
                    edge.replace("\t0\t10", "\t15\t10"), edge.replace("\t12\t", "\t99\t")):
            with self.subTest(bad=bad), self.assertRaises(ParseError):
                photo(bad)

    def test_tsv_word_dimensions_hierarchy_and_literal_quotes(self):
        valid = "5\t1\t1\t1\t1\t1\t10\t10\t20\t10\t99\t\"0.4g\"\n"
        self.assertEqual(parse_tsv(TSV + valid, 100, 100)[0]["raw_text"], '"0.4g"')
        fields = valid.rstrip("\n").split("\t")
        for index, value in ((0, "6"), (1, "0"), (2, "0"), (3, "-1"), (4, "0"),
                             (5, "0"), (8, "0"), (9, "0")):
            changed = fields.copy()
            changed[index] = value
            with self.subTest(index=index), self.assertRaises(ParseError):
                parse_tsv(TSV + "\t".join(changed) + "\n", 100, 100)
        with self.assertRaisesRegex(ParseError, "duplicate word"):
            parse_tsv(TSV + valid * 2, 100, 100)
        with self.assertRaisesRegex(ParseError, "hierarchy"):
            parse_tsv(TSV + "1\t1\t1\t0\t0\t0\t0\t0\t100\t100\t-1\t\n", 100, 100)
        self.assertEqual(parse_tsv(TSV + "1\t1\t0\t0\t0\t0\t0\t0\t100\t100\t-1\t\n" + valid,
                                   100, 100)[0]["raw_text"], '"0.4g"')

    def test_stop_tree_missing_posix_group_uses_exact_fallback(self):
        from unittest.mock import Mock
        fallback = Mock()
        with patch("litsearch.document_parse.os.name", "posix"), \
             patch("litsearch.document_parse.signal.SIGKILL", 9, create=True), \
             patch("litsearch.document_parse.os.killpg", create=True, side_effect=ProcessLookupError) as killpg:
            _stop_tree(12345, fallback)
        killpg.assert_called_once()
        fallback.assert_called_once_with()

    def test_stop_tree_nonleader_never_signals_unrelated_group(self):
        from unittest.mock import Mock
        fallback = Mock()
        with patch("litsearch.document_parse.os.name", "posix"), \
             patch("litsearch.document_parse.os.killpg", create=True) as killpg:
            _stop_tree(12345, fallback, process_group=False)
        killpg.assert_not_called()
        fallback.assert_called_once_with()

    def test_stop_tree_windows_failed_taskkill_uses_exact_fallback(self):
        from unittest.mock import Mock
        for outcome in (SimpleNamespace(returncode=1), OSError("missing taskkill"),
                        subprocess.TimeoutExpired("taskkill", 5)):
            fallback = Mock()
            kwargs = {"side_effect": outcome} if isinstance(outcome, Exception) else {"return_value": outcome}
            with patch("litsearch.document_parse.os.name", "nt"), \
                 patch("litsearch.document_parse.subprocess.run", **kwargs):
                _stop_tree(12345, fallback)
            fallback.assert_called_once_with()

    @unittest.skipUnless(importlib.util.find_spec("PIL"), "Pillow optional")
    def test_real_fake_engine_timeout_reaps_exact_process(self):
        from PIL import Image
        real_popen = subprocess.Popen
        engines = []
        def sleeping_engine(command, **kwargs):
            if command[0] != sys.executable:
                return real_popen(command, **kwargs)  # Real taskkill must remain real on Windows.
            process = real_popen([sys.executable, "-c", "import time; time.sleep(60)"], **kwargs)
            engines.append(process)
            return process
        try:
            with patch("litsearch.document_parse.shutil.which", return_value=sys.executable), \
                 patch("litsearch.document_parse.subprocess.Popen", side_effect=sleeping_engine), \
                 patch("litsearch.document_parse._IN_WORKER", True), \
                 self.assertRaisesRegex(ParseError, "timeout"):
                _ocr_image(Image.new("RGB", (50, 50), "white"), 1,
                           Options(ocr_timeout=.05), time.monotonic() + 10)
            self.assertEqual(len(engines), 1)
            self.assertIsNotNone(engines[0].poll())
        finally:
            for process in engines:
                if process.poll() is None:
                    process.kill()
                process.wait(timeout=5)

    @unittest.skipUnless(importlib.util.find_spec("PIL"), "Pillow optional")
    def test_image_adapter_fake_tesseract_preserves_confidence_and_boxes(self):
        from PIL import Image
        image = Image.new("RGB", (200, 100), "white")
        with patch("litsearch.document_parse.shutil.which", return_value="fake-tesseract"), \
             patch("litsearch.document_parse.subprocess.Popen", side_effect=fake_engine) as run:
            result = _ocr_image(image, 7, Options(ocr="always"), time.monotonic() + 20)
        self.assertFalse(run.call_args.kwargs["shell"])
        self.assertEqual(result["words"][3]["confidence"], 52)
        self.assertEqual(result["words"][3]["bbox_pixels"], [100, 30, 130, 40])
        self.assertEqual(result["quality"], "noisy_or_empty")
        self.assertEqual(result["table_candidates"][0]["status"], "unresolved")
        self.assertEqual(result["table_candidates"][0]["page"], 7)
        self.assertTrue(all(word["line"][0] == 1 for word in result["words"]))
        self.assertIsNone(result["table_candidates"][0]["cells"][0]["rowspan"])
        self.assertEqual(result["page_segmentation_mode"], 3)
        with patch("litsearch.document_parse.shutil.which", return_value="fake-tesseract"), \
             patch("litsearch.document_parse.subprocess.Popen", side_effect=fake_engine) as run:
            result = _ocr_image(image, 7, Options(ocr="always", ocr_layout="column"), time.monotonic() + 20)
        command = run.call_args.args[0]
        self.assertEqual(command[command.index("--psm") + 1], "4")
        self.assertEqual(command[command.index("-c") + 1], "tessedit_create_tsv=1")
        self.assertEqual(result["page_segmentation_mode"], 4)

    @unittest.skipUnless(importlib.util.find_spec("PIL"), "Pillow optional")
    def test_single_image_ocr_rejects_other_tsv_pages_at_all_levels(self):
        from PIL import Image
        first = "5\t1\t1\t1\t1\t1\t10\t10\t30\t10\t95\tValid word\n"
        second = first.replace("5\t1\t", "5\t2\t", 1)
        structure = "1\t2\t0\t0\t0\t0\t0\t0\t200\t100\t-1\t\n"
        blank_word = second.replace("Valid word", " ")
        cases = (second, first + second, structure, first + structure, first + blank_word,
                 first + second.replace("Valid word", ""), second.replace("5\t2\t", "5\t3\t", 1))
        image = Image.new("RGB", (200, 100), "white")
        self.assertEqual([word["line"][0] for word in parse_tsv(TSV + first + second, 200, 100)], [1, 2])
        for rows in cases:
            def engine(_command, **kwargs):
                kwargs["stdout"].write((TSV + rows).encode())
                kwargs["stdout"].flush()
                return SimpleNamespace(pid=12345, poll=lambda: 0, wait=lambda timeout: 0)

            with self.subTest(rows=rows), \
                 patch("litsearch.document_parse.shutil.which", return_value="fake-tesseract"), \
                 patch("litsearch.document_parse.subprocess.Popen", side_effect=engine), \
                 patch("litsearch.document_parse._ocr_rows") as rows_to_tables:
                with self.assertRaisesRegex(ParseError, "TSV input page must be 1"):
                    _ocr_image(image, 7, Options(ocr="always"), time.monotonic() + 20)
                rows_to_tables.assert_not_called()

    def _read_with_layout_warning(self, warning_dpi, warning, diagnostic):
        from litsearch.document_parse import _ocr_rows
        from tests.test_ocr_layout import TABLE, words_for

        page = Mock(width=400, height=180, rotation=0, chars=[], edges=[],
                    extract_words=Mock(return_value=[]), extract_text=Mock(return_value=""),
                    find_tables=Mock(return_value=[]))

        def ocr(_source, number, opts, deadline):
            table, = _ocr_rows(words_for(TABLE), number)
            detection = {}
            if opts.dpi == warning_dpi:
                detection.update(diagnostic)
                if warning:
                    table["cells"][4]["review_flags"].append(warning)
            return {"dpi": opts.dpi, "table_candidates": [table], "engine": "tesseract",
                    "page_segmentation_mode": 3, "quality": "confidence_only_not_validated",
                    "image_size_pixels": [400, 180], "raw_tsv": TSV, "table_detection": detection}

        dependency = SimpleNamespace(open=lambda _: nullcontext(SimpleNamespace(pages=[page])))
        with (patch("litsearch.document_parse._dependency", return_value=dependency),
              patch("litsearch.document_parse._pdf_text_candidates", return_value=[]),
              patch("litsearch.document_parse._ocr_pdf", side_effect=ocr)):
            return parse_document(DocumentBytes(b"synthetic", ".pdf"),
                                  Options(ocr="always", dpi=150, ocr_check_dpi=300))

    def test_blank_edge_markers_on_either_pass_require_a_page_check(self):
        from litsearch.document_review import _page_overview

        for dpi, layer in ((150, "ocr_layout"), (300, "ocr_check_layout")):
            with self.subTest(dpi=dpi):
                doc = self._read_with_layout_warning(dpi, None, {"empty_edge_markers": 1})
                page, = doc["pages"]
                self.assertEqual(doc["status"], "partial")
                self.assertEqual([e["layer"] for e in page["errors"]], [layer])
                self.assertEqual(page["ocr_check"]["different_cells"], 0)
                self.assertIn("零宽空格", next(_page_overview(doc))[1])

    def test_second_reading_reports_a_gap_even_if_its_values_agree(self):
        from litsearch.document_review import _review_rows, _page_overview
        from litsearch.table_viewer import _groups
        from tests.test_ocr_layout import TABLE

        doc = self._read_with_layout_warning(300, "check_unassigned_ink", {
            "unassigned_ink": [{"matrix": 0, "before_column": 1, "support_rows": [1, 2, 3]}]})
        self.assertEqual(doc["status"], "partial")
        self.assertEqual(doc["pages"][0]["ocr_check"]["different_cells"], 0)
        self.assertEqual(doc["tables"][0]["raw_matrix"], TABLE)
        cell = doc["tables"][0]["cells"][4]
        self.assertEqual(cell["review_flags"], ["check_ocr_warning"])
        self.assertEqual(cell["check_reading"]["review_flags"], ["check_unassigned_ink"])
        self.assertIn("复查", next(_page_overview(doc))[1])
        note = list(_review_rows(doc))[4][6]
        self.assertIn("漏列", note)
        self.assertIn("复查", note)
        view = next(_groups(doc))["cells"][4]
        self.assertEqual(view["order"], 0)
        self.assertIn(note, view["notes"])

    def test_row_boundary_warning_in_either_reading_cannot_be_cleared_by_matching_values(self):
        from litsearch.document_review import _review_rows, _page_overview
        from litsearch.table_viewer import _groups

        for dpi, layer in ((150, "ocr_rows"), (300, "ocr_check_rows")):
            with self.subTest(dpi=dpi):
                doc = self._read_with_layout_warning(dpi, "check_row_boundary", {
                    "uncertain_rows": [{"matrix": 0, "from_row": 1}]})
                self.assertEqual(doc["status"], "partial")
                page, = doc["pages"]
                self.assertEqual([err["layer"] for err in page["errors"]], [layer])
                self.assertEqual(page["ocr_check"]["different_cells"], 0)
                self.assertIn("行归属", next(_page_overview(doc))[1])
                self.assertIn("重叠", list(_review_rows(doc))[4][6])
                self.assertEqual(next(_groups(doc))["cells"][4]["order"], 0)

    @unittest.skipUnless(importlib.util.find_spec("PIL"), "Pillow optional")
    def test_unassigned_ink_on_a_high_confidence_scan_is_partial(self):
        from tests.test_ocr_layout import TABLE, words_for
        from tests.test_ocr_rules import UnassignedInkTests
        image = UnassignedInkTests.scan("text")
        path = self.root / "missing.png"
        image.save(path)
        with (patch("litsearch.document_parse.shutil.which", return_value="fake"),
              patch("litsearch.document_parse.subprocess.Popen", side_effect=fake_engine),
              patch("litsearch.document_parse.parse_tsv", return_value=words_for(TABLE))):
            result = parse_document(path, Options(ocr="always"))
        self.assertEqual(result["status"], "partial")
        self.assertEqual(result["pages"][0]["status"], "partial")
        self.assertEqual(result["errors"][0]["layer"], "ocr_gap")
        self.assertEqual(result["tables"][0]["raw_matrix"], TABLE)
        self.assertIsNone(result["human_review"])

    def test_optional_second_pdf_render_respects_resource_limits_and_never_replaces_text(self):
        from openpyxl import load_workbook
        from litsearch.document_parse import _ocr_rows
        from litsearch.document_review import review_workbook
        from tests.test_ocr_layout import TABLE, words_for

        def parse(options, *, fail=False, native="", miss_first=False):
            page = Mock(width=400, height=180, rotation=0, chars=[], edges=[], extract_words=Mock(return_value=[]),
                        extract_text=Mock(return_value=native), find_tables=Mock(return_value=[]))
            def ocr(_source, number, opts, deadline):
                if fail and opts.dpi == 300:
                    raise ParseError("Second raster exceeds max_pixels")
                words = words_for(TABLE)
                tables = _ocr_rows(words, number)
                if opts.dpi == 300:
                    tables[0]["cells"][4]["raw_text"] = "=8.3"
                    tables[0]["raw_matrix"][1][1] = "=8.3"
                elif miss_first:
                    tables = []
                return {"dpi": opts.dpi, "table_candidates": tables, "engine": "tesseract",
                        "page_segmentation_mode": 3, "quality": "confidence_only_not_validated",
                        "image_size_pixels": [400, 180], "raw_tsv": TSV}
            dependency = SimpleNamespace(open=lambda _: nullcontext(SimpleNamespace(pages=[page])))
            with (patch("litsearch.document_parse._dependency", return_value=dependency),
                  patch("litsearch.document_parse._pdf_text_candidates", return_value=[]),
                  patch("litsearch.document_parse._ocr_pdf", side_effect=ocr) as run):
                doc = parse_document(DocumentBytes(b"synthetic", ".pdf"), options)
            return doc, run.call_args_list

        doc, calls = parse(Options(ocr="always", dpi=150, ocr_check_dpi=300))
        self.assertEqual([call.args[2].dpi for call in calls], [150, 300])
        self.assertEqual(calls[0].args[3], calls[1].args[3])
        self.assertEqual(doc["pages"][0]["ocr_check"]["different_cells"], 1)
        self.assertEqual(doc["pages"][0]["ocr_check"]["raw_tsv"], TSV)
        self.assertEqual(doc["status"], "partial")
        table, = doc["tables"]
        self.assertEqual(table["raw_matrix"], TABLE)
        self.assertIsNone(doc["human_review"])
        with review_workbook(doc) as buffer:
            book = load_workbook(buffer)
            try:
                sheet = book.worksheets[0]
                self.assertIn("第二次", sheet["P1"].value)
                self.assertEqual(sheet["F6"].value, "0.3")
                self.assertEqual(sheet["P6"].value, "=8.3")
                self.assertEqual(sheet["P6"].data_type, "s")
                self.assertIn("读数不同", sheet["G6"].value)
                self.assertTrue(sheet["G6"].value.startswith("重点"))
                info = dict(book["来源与说明"].values)
                self.assertGreaterEqual(info["其中有重点提示的行数"], 1)
                self.assertEqual(sheet.auto_filter.ref, "A1:P16")
                self.assertNotIn("复查未对齐", book.sheetnames)
            finally:
                book.close()
        for dpi in (None, 300):
            dual, runs = parse(Options(ocr="always", dpi=150, ocr_check_dpi=dpi, ocr_check_layout="column"))
            self.assertEqual([(c.args[2].ocr_layout, c.args[2].dpi) for c in runs],
                             [("auto", 150), ("column", dpi or 150)])
            self.assertEqual(dual["pages"][0]["ocr_check"]["different_cells"], int(bool(dpi)))
            self.assertEqual(dual["tables"][0]["raw_matrix"], TABLE)
        doc, _ = parse(Options(ocr="always", dpi=150, ocr_check_dpi=300), miss_first=True)
        self.assertEqual(doc["tables"], [])
        self.assertEqual(doc["status"], "partial")
        self.assertIsNone(doc["human_review"])
        check = doc["pages"][0]["ocr_check"]
        self.assertEqual(check["unmatched_check_cells"], 15)
        self.assertEqual(len(check["unmatched_positions"]), 15)
        with review_workbook(doc) as buffer:
            book = load_workbook(buffer)
            try:
                self.assertEqual(book.active.title, "来源与说明")
                self.assertIn("复查未对齐", book.active["B2"].value)
                last_page = book.active.cell(row=book.active.max_row, column=2).value
                self.assertIn("仅第二次 OCR 找到表格候选", last_page)
                self.assertNotIn("未定位到表格", last_page)
                self.assertEqual(book["逐格复核"].max_row, 1)
                sheet = book["复查未对齐"]
                self.assertEqual(sheet.max_row, 16)
                self.assertEqual([c.value for c in sheet[6][:5]], [1, 1, 2, 2, "=8.3"])
                self.assertEqual(sheet["E6"].data_type, "s")
                self.assertEqual(sheet["F6"].value, "160.00, 35.00, 178.00, 45.00")
                self.assertEqual(sheet.auto_filter.ref, "A1:K16")
                self.assertEqual([c.value for c in sheet[1][8:]], ["人工备注", "复查本行首格", "复查首行同列"])
                self.assertEqual([c.value for c in sheet[6][8:]], [None, "Amber", "Time (s)"])
                self.assertEqual([c.value for c in sheet[2][8:]], [None, None, None])
            finally:
                book.close()
        for fail, limit in ((True, 100), (False, 20)):
            doc, calls = parse(Options(ocr="always", ocr_check_dpi=300, max_cells=limit), fail=fail)
            self.assertEqual(doc["status"], "partial")
            self.assertEqual(doc["tables"][0]["raw_matrix"], TABLE)
            self.assertEqual(doc["pages"][0]["errors"][0]["layer"], "ocr_check")
            self.assertNotIn("ocr_check", doc["pages"][0])
        auto, calls = parse(Options(ocr="auto", ocr_check_dpi=300), native="A sufficiently long text layer.")
        self.assertEqual(len(calls), 0)
        self.assertNotIn("ocr_check", auto["pages"][0])
        default, calls = parse(Options(ocr="always"))
        self.assertEqual(len(calls), 1)
        self.assertNotIn("ocr_check", default["pages"][0])

    def test_deskew_check_requires_explicit_ocr_on_a_raster_or_pdf(self):
        for opts in (Options(ocr_check_deskew=True), Options(ocr="auto", ocr_check_deskew=1)):
            with self.assertRaisesRegex(ParseError, "deskew"):
                opts.validate()
        with self.assertRaisesRegex(ParseError, "deskew"):
            parse_document(self.html("text"), Options(ocr="always", ocr_check_deskew=True))

    @unittest.skipUnless(importlib.util.find_spec("PIL"), "OCR extra")
    def test_deskew_is_limited_to_second_reading_and_never_uses_an_oversized_canvas(self):
        from PIL import Image
        from litsearch.document_review import _page_overview
        from litsearch.ocr_layout import page_size

        path = self.root / "tilted.png"
        Image.new("L", (200, 100), "white").save(path)
        initial = path.read_bytes()
        for angle, budget, status in ((2.5, 30000, "applied"), (None, 30000, "no_stable_angle"),
                                      (-2.5, 20000, "pixel_limit")):
            shapes = []

            def engine(command, **kwargs):
                with Image.open(command[1]) as image:
                    shapes.append(image.size)
                return fake_engine(command, **kwargs)

            with (self.subTest(angle=angle, budget=budget),
                  patch("litsearch.ocr_skew._rotation", return_value=angle),
                  patch("litsearch.document_parse.shutil.which", return_value="fake-tesseract"),
                  patch("litsearch.document_parse.subprocess.Popen", side_effect=engine) as run):
                report = parse_document(path, Options(ocr="auto", ocr_check_deskew=True, max_pixels=budget))
                page, = report["pages"]
                first, second = page["ocr"], page["ocr_check"]
                self.assertEqual([c.args[0][c.args[0].index("--psm") + 1] for c in run.call_args_list], ["3", "4"])
                self.assertEqual(shapes[0], (200, 100))
                self.assertNotIn("deskew", first)
                self.assertEqual(first["words"][0]["bbox_pixels"], [10, 10, 40, 20])
                self.assertEqual(first["raw_tsv"], second["raw_tsv"])
                self.assertEqual(second["deskew"]["status"], status)
                self.assertEqual(tuple(page_size(second)), shapes[0])
                self.assertEqual(tuple(second["image_size_pixels"]), shapes[1])
                self.assertLessEqual(shapes[1][0] * shapes[1][1], budget)
                self.assertEqual(shapes[1] != shapes[0], status == "applied")
                self.assertIn("转正" if status == "applied" else "未旋转", next(_page_overview(report))[1])
                self.assertIsNone(report["human_review"])
                self.assertEqual(path.read_bytes(), initial)

    def test_second_layout_rejects_disabled_ocr_repetition_and_html(self):
        for kwargs in ({"ocr": "off"}, {"ocr_layout": "column"}, {"ocr_check_layout": "single"},
                       {"ocr_check_layout": False}, {"ocr_check_region": True}):
            with self.subTest(kwargs=kwargs), self.assertRaises(ParseError):
                Options(**{"ocr": "always", "ocr_check_layout": "column", **kwargs}).validate()
        with self.assertRaisesRegex(ParseError, "ocr-check-layout"):
            parse_document(DocumentBytes(b"synthetic", ".html"), Options(ocr="auto", ocr_check_layout="column"))

    @unittest.skipUnless(importlib.util.find_spec("PIL"), "Pillow optional")
    def test_image_layout_check_shares_deadline_and_keeps_failures_partial(self):
        from PIL import Image
        path = self.root / "optical.png"
        Image.new("RGB", (200, 100), "white").save(path)
        with (patch("litsearch.document_parse.shutil.which", return_value="fake-tesseract"),
              patch("litsearch.document_parse.subprocess.Popen", side_effect=fake_engine) as run):
            doc = parse_document(path, Options(ocr="auto", ocr_layout="column", ocr_check_layout="auto"))
        self.assertEqual([c.args[0][c.args[0].index("--psm") + 1] for c in run.call_args_list], ["4", "3"])
        page, = doc["pages"]
        self.assertEqual(page["ocr"]["page_segmentation_mode"], 4)
        self.assertEqual(page["ocr_check"]["page_segmentation_mode"], 3)
        self.assertEqual(page["ocr_check"]["compared_cells"], 4)
        table, = doc["tables"]
        self.assertEqual(table["raw_matrix"][1][1], "0.4")
        self.assertEqual(doc["ai_status"], "pending")
        self.assertIsNone(doc["human_review"])

        for failure in ("timeout", "budget"):
            def read(image, number, opts, deadline):
                if opts.ocr_layout == "column" and failure == "timeout":
                    raise ParseError("timeout in comparison")
                return {"table_candidates": [{"grid": [[1]], "cells": [{}], "page": number}],
                        "quality": "confidence_only_not_validated"}

            with self.subTest(failure=failure), patch("litsearch.document_parse._ocr_image", side_effect=read) as twice:
                doc = parse_document(path, Options(ocr="always", ocr_check_layout="column", max_cells=1))
                first, second = twice.call_args_list
                self.assertEqual(first.args[3], second.args[3])
                self.assertIsNone(second.args[2].ocr_check_layout)
                self.assertEqual(len(doc["tables"]), 1)
                self.assertNotIn("ocr_check", doc["pages"][0])
                self.assertEqual(doc["errors"][0]["layer"], "ocr_check")
                self.assertIn("max_cells" if failure == "budget" else "timeout", doc["errors"][0]["error"])
                self.assertEqual(doc["status"], "partial")

    @unittest.skipUnless(importlib.util.find_spec("PIL") and importlib.util.find_spec("openpyxl"), "review extras")
    def test_second_layout_compares_images_without_inserting_extra_tables(self):
        from PIL import Image
        from openpyxl import load_workbook
        from litsearch.document_parse import _ocr_rows
        from litsearch.document_review import review_workbook
        from tests.test_ocr_layout import TABLE, words_for

        path = self.root / "frames.tiff"
        Image.new("L", (400, 180), 255).save(path, save_all=True, append_images=[Image.new("L", (400, 180), 123)])
        seen = []

        def read(image, number, opts, deadline):
            seen.append((image.getpixel((0, 0)), opts.ocr_layout))
            first = opts.ocr_layout == "auto"
            words = words_for(TABLE)
            if not first:
                next(w for w in words if w["raw_text"] == "0.3")["raw_text"] = "8.3"
            tables = [] if number == 2 and first else _ocr_rows(words, number)
            return {"table_candidates": tables, "engine": "tesseract", "image_size_pixels": list(image.size),
                    "raw_tsv": TSV, "dpi": opts.dpi, "page_segmentation_mode": 3 if first else 4,
                    "quality": "confidence_only_not_validated"}

        with patch("litsearch.document_parse._ocr_image", side_effect=read):
            doc = parse_document(path, Options(ocr="always", ocr_check_layout="column"))
        self.assertEqual(seen, [(255, "auto"), (255, "column"), (123, "auto"), (123, "column")])
        self.assertEqual([p["status"] for p in doc["pages"]], ["partial", "partial"])
        self.assertEqual(doc["pages"][0]["ocr_check"]["different_cells"], 1)
        self.assertEqual(doc["pages"][1]["ocr_check"]["unmatched_check_cells"], 15)
        table, = doc["tables"]
        self.assertEqual(table["raw_matrix"], TABLE)
        book = load_workbook(review_workbook(doc))
        self.addCleanup(book.close)
        self.assertEqual(book["逐格复核"]["P6"].value, "8.3")
        self.assertEqual(book["复查未对齐"].max_row, 16)
        info = str(list(book["来源与说明"].values))
        self.assertIn("单栏", info)
        self.assertNotIn("复查 None DPI", info)

    def test_side_check_requires_an_ocr_enabled_pdf_and_one_crop_choice(self):
        for kwargs in ({"ocr": "off"}, {"ocr_check_side": "auto"}, {"ocr_check_side": False},
                       {"ocr_check_region": True, "ocr_check_dpi": 300}):
            with self.subTest(**kwargs), self.assertRaisesRegex(ParseError, "ocr-check-side"):
                Options(**{"ocr": "auto", "ocr_check_side": "left", **kwargs}).validate()
        for suffix in (".png", ".tiff", ".html"):
            with self.subTest(suffix=suffix), self.assertRaisesRegex(ParseError, "ocr-check-side"):
                parse_document(DocumentBytes(b"synthetic", suffix), Options(ocr="always", ocr_check_side="right"))

    def test_dual_ocr_requires_explicit_ocr_pdf_and_distinct_bounded_dpi(self):
        for kwargs in ({"ocr": "off"}, {"ocr": "auto", "dpi": 300}, {"ocr": "auto", "ocr_check_dpi": 601},
                       {"ocr": "auto", "ocr_check_dpi": True}, {"ocr": "always", "ocr_check_dpi": 10}):
            options = Options(**{"ocr_check_dpi": 300, **kwargs})
            with self.subTest(kwargs=kwargs), self.assertRaises(ParseError):
                options.validate()
        for ext in (".html", ".jpg"):
            with self.assertRaisesRegex(ParseError, "PDF"):
                parse_document(DocumentBytes(b"synthetic", ext), Options(ocr="always", ocr_check_dpi=300))

    def test_cumulative_ocr_budget_excludes_rejected_page_tables(self):
        def ocr(_source, number, _opts, _deadline):
            return {"table_candidates": [{"page": number, "cells": [{}, {}], "grid": [[0, 1]]}],
                    "quality": "confidence_only_not_validated", "raw_tsv": TSV, "text": "Synthetic row",
                    "words": [{"bbox_pixels": [1, 2, 3, 4]}]}

        pdf_pages = [Mock(width=100, height=100, rotation=0, chars=[],
                          extract_text=Mock(return_value=""), find_tables=Mock(return_value=[]))
                     for _ in range(2)]
        for suffix, adapter, source in (
            (".pdf", "_ocr_pdf", SimpleNamespace(pages=pdf_pages)),
            (".tiff", "_ocr_image", Mock(n_frames=2)),
        ):
            with self.subTest(suffix=suffix):
                path = self.root / ("synthetic" + suffix)
                path.write_bytes(b"synthetic adapter input")
                dependency = SimpleNamespace(open=lambda _: nullcontext(source))
                with (
                    patch("litsearch.document_parse._dependency", return_value=dependency),
                    patch("litsearch.document_parse._pdf_text_candidates", return_value=[]),
                    patch("litsearch.document_parse." + adapter, side_effect=ocr),
                ):
                    report = parse_document(path, Options(ocr="always", max_cells=3))
                first, second = report["pages"]
                self.assertEqual(report["tables"], first["ocr"]["table_candidates"])
                self.assertEqual(len(report["tables"]), 1)
                self.assertEqual(report["tables"][0]["source_sha256"], report["source"]["sha256"])
                self.assertEqual(second["ocr"]["table_candidates"], [])
                self.assertEqual(second["ocr"]["raw_tsv"], TSV)
                self.assertEqual(second["ocr"]["text"], "Synthetic row")
                self.assertEqual(second["ocr"]["words"], [{"bbox_pixels": [1, 2, 3, 4]}])
                self.assertEqual(second["status"], "partial")
                self.assertEqual(report["status"], "partial")
                self.assertIn("Document total cell/grid count exceeds max_cells", str(report["errors"]))

    def test_local_language_folder_requires_ocr_and_a_directory(self):
        ordinary = self.root / "chi_sim.traineddata"
        ordinary.write_bytes(b"example")
        for mode, folder in (("off", self.root), ("auto", ""), ("always", ordinary),
                             ("auto", self.root / "absent")):
            with self.subTest(mode=mode, folder=folder), self.assertRaisesRegex(ParseError, "tessdata-dir"):
                Options(ocr=mode, tessdata_dir=str(folder)).validate()
        with contextlib.redirect_stderr(io.StringIO()) as err:
            code = main([str(ordinary), "--ocr", "auto", "--tessdata-dir", str(ordinary),
                         "--out-dir", str(self.root / "never")])
        self.assertEqual(code, 2)
        self.assertIn("tessdata-dir", err.getvalue())
        self.assertFalse((self.root / "never").exists())

    @unittest.skipUnless(importlib.util.find_spec("PIL"), "Pillow optional")
    def test_local_language_folder_is_private_and_used_for_both_readings(self):
        from PIL import Image

        path = self.root / "image.png"
        Image.new("L", (200, 100), 255).save(path)
        models = self.root / "private models 中文"
        models.mkdir()
        (models / "eng.traineddata").write_bytes(b"example")
        opts = Options(ocr="always", language="chi_sim+eng", tessdata_dir=str(models),
                       ocr_check_layout="column", min_ocr_confidence=0)
        with (patch.dict(os.environ, {"TESSDATA_PREFIX": "other-folder"}),
              patch("litsearch.document_parse.shutil.which", return_value="fake"),
              patch("litsearch.document_parse.subprocess.Popen", side_effect=fake_engine) as process):
            partial = parse_document(path, opts)
            process.assert_not_called()
            self.assertEqual(partial["status"], "partial")
            self.assertEqual(partial["errors"][0]["missing_languages"], ["chi_sim"])
            self.assertNotIn("private models", json.dumps(partial))
            (models / "chi_sim.traineddata").write_bytes(b"example")
            report = parse_document(path, opts)
            self.assertEqual(os.environ["TESSDATA_PREFIX"], "other-folder")
        self.assertEqual(process.call_count, 2)
        for call in process.call_args_list:
            command, = call.args
            self.assertEqual(command[command.index("--tessdata-dir") + 1], str(models))
            self.assertFalse(call.kwargs["shell"])
        self.assertNotIn("private models", json.dumps(report))
        self.assertEqual(report["options"]["language"], "chi_sim+eng")
        self.assertTrue(report["options"]["custom_tessdata"])
        self.assertEqual(opts.tessdata_dir, str(models))

    @unittest.skipUnless(importlib.util.find_spec("PIL"), "Pillow optional")
    def test_partial_language_load_rejects_successful_fallback_and_preserves_safe_diagnostics(self):
        from PIL import Image
        from litsearch.document_review import _page_overview

        path = self.root / "mixed.png"
        Image.new("L", (200, 100), 255).save(path)
        for detail in (b"Failed loading language 'chi_sim'\r\n",
                       b'failed to load language "chi_sim"\n',
                       b"Error opening data file private/chi_sim.traineddata\n"):
            with self.subTest(detail=detail):
                def engine(command, **kwargs):
                    kwargs["stderr"].write(b"private\xfe" * 365 + b"\n" + detail)
                    return fake_engine(command, **kwargs)

                with (patch("litsearch.document_parse.shutil.which", return_value="fake"),
                      patch("litsearch.document_parse.subprocess.Popen", side_effect=engine)):
                    report = parse_document(path, Options(ocr="auto", language="eng+chi_sim", min_ocr_confidence=0))
                self.assertEqual(report["status"], "partial")
                self.assertIsNone(report["pages"][0]["ocr"])
                self.assertEqual(report["tables"], [])
                self.assertEqual(report["errors"][0]["missing_languages"], ["chi_sim"])
                self.assertNotIn("private", str(report["errors"]))
                self.assertIn("chi_sim", next(_page_overview(report))[1])

    @unittest.skipUnless(importlib.util.find_spec("PIL"), "Pillow optional")
    def test_other_engine_warnings_do_not_mark_a_requested_language_missing(self):
        from PIL import Image

        def engine(command, **kwargs):
            kwargs["stderr"].write(b"Estimating resolution as 203\nFailed loading language 'osd'\n")
            return fake_engine(command, **kwargs)
        with (patch("litsearch.document_parse.shutil.which", return_value="fake"),
              patch("litsearch.document_parse.subprocess.Popen", side_effect=engine)):
            report = _ocr_image(Image.new("RGB", (200, 100)), 2, Options(ocr="always", language="eng+chi_sim"),
                                time.monotonic() + 20)
        self.assertEqual(report["language"], "eng+chi_sim")
        self.assertEqual(len(report["words"]), 4)

    @unittest.skipUnless(importlib.util.find_spec("PIL"), "Pillow optional")
    def test_ocr_missing_engine_timeout_and_failure(self):
        from PIL import Image
        image = Image.new("RGB", (200, 100), "white")
        with patch("litsearch.document_parse.shutil.which", return_value=None), self.assertRaisesRegex(
                ParseError, "Tesseract executable missing"):
            _ocr_image(image, 1, Options(), time.monotonic() + 20)
        with patch("litsearch.document_parse.shutil.which", return_value="fake"), \
             patch("litsearch.document_parse.subprocess.Popen", return_value=SimpleNamespace(
                 pid=12345, poll=lambda: None, wait=lambda timeout: 0, kill=lambda: None)), \
             patch("litsearch.document_parse._stop_tree"), \
             self.assertRaisesRegex(ParseError, "timeout"):
            _ocr_image(image, 1, Options(ocr_timeout=.001), time.monotonic() + 20)
        with patch("litsearch.document_parse.shutil.which", return_value="fake"), \
             patch("litsearch.document_parse.subprocess.Popen", return_value=SimpleNamespace(
                 pid=12345, poll=lambda: 1, wait=lambda timeout: 1)), \
             self.assertRaisesRegex(ParseError, "failed"):
            _ocr_image(image, 1, Options(), time.monotonic() + 20)
        with self.assertRaisesRegex(ParseError, "max_pixels"):
            _ocr_image(image, 1, Options(max_pixels=1), time.monotonic() + 20)

    @unittest.skipUnless(importlib.util.find_spec("PIL"), "Pillow optional")
    def test_ocr_live_output_budget_kills_process(self):
        from PIL import Image
        image = Image.new("RGB", (200, 100), "white")
        def noisy(command, **kwargs):
            kwargs["stdout"].write(b"x" * 1000)
            kwargs["stdout"].flush()
            return SimpleNamespace(pid=12345, poll=lambda: None, wait=lambda timeout: 0, kill=lambda: None)
        with patch("litsearch.document_parse.shutil.which", return_value="fake"), \
             patch("litsearch.document_parse.subprocess.Popen", side_effect=noisy), \
             patch("litsearch.document_parse._stop_tree") as stop, \
             self.assertRaisesRegex(ParseError, "max_output_bytes"):
            _ocr_image(image, 1, Options(max_output_bytes=100), time.monotonic() + 20)
        stop.assert_called_once()

    def test_ocr_workspace_retries_only_a_sharing_violation_with_time_remaining(self):
        from litsearch.document_parse import _ocr_workspace

        for number, remaining, retries in ((32, 1, 1), (32, 0.01, 1), (32, 0, 0), (5, 1, 0), (None, 1, 0)):
            denied = PermissionError("cannot remove engine output")
            if number is not None:
                denied.winerror = number
            directory = SimpleNamespace(name=str(self.root / "synthetic"), cleanup=Mock(side_effect=denied))
            with self.subTest(number=number, remaining=remaining), \
                    patch("litsearch.document_parse.tempfile.TemporaryDirectory", return_value=directory), \
                    patch("litsearch.document_parse.time.monotonic", return_value=0), \
                    patch("litsearch.document_parse.time.sleep") as pause, \
                    patch("litsearch.document_parse.shutil.rmtree") as retry:
                with self.assertRaises(ParseError if retries else PermissionError):
                    with _ocr_workspace(remaining) as path:
                        self.assertEqual(path, Path(directory.name))
                        raise ParseError("original engine failure")
                directory.cleanup.assert_called_once_with()
                self.assertEqual(pause.call_count, retries)
                self.assertEqual(retry.call_count, retries)
                if retries:
                    self.assertLessEqual(pause.call_args.args[0], min(remaining, 0.05))
                    retry.assert_called_once_with(directory.name)

    def test_ocr_workspace_reports_a_persistent_lock_after_one_retry(self):
        from litsearch.document_parse import _ocr_workspace

        denied = PermissionError("busy")
        denied.winerror = 32
        directory = SimpleNamespace(name=str(self.root / "synthetic"), cleanup=Mock(side_effect=denied))
        with patch("litsearch.document_parse.tempfile.TemporaryDirectory", return_value=directory), \
                patch("litsearch.document_parse.time.sleep"), \
                patch("litsearch.document_parse.shutil.rmtree", side_effect=denied) as retry:
            with self.assertRaises(PermissionError):
                with _ocr_workspace(time.monotonic() + 5):
                    pass
            retry.assert_called_once_with(directory.name)

    @unittest.skipUnless(importlib.util.find_spec("PIL"), "Pillow optional")
    def test_ocr_cleanup_wait_fallback_and_worker_nonleader(self):
        from PIL import Image
        from unittest.mock import Mock
        wait = Mock(side_effect=[subprocess.TimeoutExpired("engine", 5), 0])
        kill = Mock()
        engine = SimpleNamespace(pid=12345, poll=lambda: None, wait=wait, kill=kill)
        with patch("litsearch.document_parse.shutil.which", return_value="fake"), \
             patch("litsearch.document_parse.subprocess.Popen", return_value=engine) as start, \
             patch("litsearch.document_parse._IN_WORKER", True), \
             patch("litsearch.document_parse._stop_tree") as stop, \
             self.assertRaisesRegex(ParseError, "timeout"):
            _ocr_image(Image.new("RGB", (50, 50)), 1, Options(ocr_timeout=.001), time.monotonic() + 10)
        stop.assert_called_once_with(12345, kill, process_group=False)
        self.assertFalse(start.call_args.kwargs["start_new_session"])
        kill.assert_called_once_with()
        self.assertEqual(wait.call_count, 2)

    @unittest.skipUnless(importlib.util.find_spec("PIL"), "Pillow optional")
    def test_empty_ocr_is_partial_not_success(self):
        from PIL import Image
        path = self.root / "blank.png"
        Image.new("RGB", (200, 100), "white").save(path)
        def empty(command, **kwargs):
            kwargs["stdout"].write(TSV.encode())
            return SimpleNamespace(pid=12345, poll=lambda: 0, wait=lambda timeout: 0)
        with patch("litsearch.document_parse.shutil.which", return_value="fake"), \
             patch("litsearch.document_parse.subprocess.Popen", side_effect=empty):
            result = parse_document(path, Options(ocr="always"))
        self.assertEqual(result["status"], "partial")
        self.assertEqual(result["pages"][0]["ocr"]["words"], [])

    @unittest.skipUnless(importlib.util.find_spec("PIL"), "Pillow optional")
    def test_image_partial_and_multipage_selection(self):
        from PIL import Image
        image = Image.new("RGB", (200, 100), "white")
        path = self.root / "scan.tiff"
        image.save(path, save_all=True, append_images=[image])
        with patch("litsearch.document_parse.shutil.which", return_value="fake"), \
             patch("litsearch.document_parse.subprocess.Popen", side_effect=fake_engine):
            result = parse_document(path, Options(ocr="auto", pages="2"))
        self.assertEqual([p["page"] for p in result["pages"]], [2])
        with patch("litsearch.document_parse.shutil.which", return_value=None):
            result = parse_document(path, Options(ocr="auto"))
        self.assertEqual(result["status"], "partial")
        self.assertEqual(len(result["errors"]), 2)
        with self.assertRaisesRegex(ParseError, "require --ocr"):
            parse_document(path)


@unittest.skipUnless(all(importlib.util.find_spec(module) for module in
                         ("pdfplumber", "reportlab", "pypdfium2", "PIL")), "Optional PDF adapters unavailable")
class SyntheticPDFTests(unittest.TestCase):
    def setUp(self):
        __import__("pypdfium2")  # Import native dependency before mocking OCR's subprocess.
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def pdf(self, image=False, rotated=False):
        from reportlab.pdfgen import canvas
        from reportlab.lib.utils import ImageReader
        from PIL import Image, ImageDraw
        path = self.root / "synthetic.pdf"
        doc = canvas.Canvas(str(path), pagesize=(300, 300))
        if rotated:
            doc.setPageRotation(90)
        if image:
            raster = Image.new("RGB", (200, 100), "white")
            ImageDraw.Draw(raster).text((10, 10), "Dose 0.4 g", fill="black")
            doc.drawImage(ImageReader(raster), 20, 100, width=200, height=100)
        else:
            doc.drawString(20, 270, "Table S1 Yield (g/L)")
            for y in (240, 210, 180):
                doc.line(20, y, 220, y)
            for x in (20, 100, 220):
                doc.line(x, 180, x, 240)
            for x, y, text in ((25, 220, "Dose"), (105, 220, "Yield (g/L)"),
                               (25, 190, "A"), (105, 190, "0.4*")):
                doc.drawString(x, y, text)
            doc.drawString(20, 155, "* n not reported")
        doc.showPage()
        doc.drawString(20, 270, "Second page native text remains separate.")
        doc.save()
        return path

    def test_desktop_table_review_exports_one_real_page_to_a_new_folder_each_time(self):
        from litsearch.library_actions import review_table

        path = self.pdf()
        original = path.read_bytes()
        target = self.root / "核对 & 保留"
        target.mkdir()
        with self.assertRaisesRegex(ValueError, "页码超出"):
            review_table(str(path), "3", str(target))
        self.assertEqual(list(target.iterdir()), [])
        first = review_table(str(path), "1", str(target))
        self.assertFalse(first.attention)
        self.assertEqual(first.report.name, "table_review.html")
        self.assertEqual({p.name for p in first.report.parent.iterdir()},
                         {"document.json", "table_review.xlsx", "table_review.html"})
        data = json.loads(first.report.with_name("document.json").read_text(encoding="utf8"))
        self.assertEqual([p["page"] for p in data["pages"]], [1])
        self.assertEqual(data["tables"][0]["raw_matrix"][1], ["A", "0.4*"])
        self.assertEqual((data["ai_status"], data["science_approval"], data["human_review"]), ("pending", "none", None))
        self.assertNotIn("Second page", first.report.read_text(encoding="utf8"))
        second = review_table(str(path), "2", str(target))
        self.assertTrue(second.attention)
        self.assertIn("没有找到表格", second.message)
        self.assertNotEqual(first.report.parent, second.report.parent)
        self.assertTrue(first.report.exists())
        self.assertEqual(path.read_bytes(), original)

    def test_actual_pdf_table_text_footnotes_boxes(self):
        from pdfplumber.page import Page
        path = self.pdf()
        with patch.object(Page, "extract_words", autospec=True, side_effect=Page.extract_words) as words:
            result = parse_document(path, Options(pages="1"))
        self.assertEqual(sum(not call.kwargs for call in words.call_args_list), 1)
        self.assertEqual(result["status"], "extracted_pending_review")
        table = result["tables"][0]
        self.assertEqual(table["raw_matrix"], [["Dose", "Yield (g/L)"], ["A", "0.4*"]])
        self.assertTrue(table["cells"][0]["raw_characters"])
        self.assertEqual(table["cells"][0]["coordinates"], "pdf_points_top_left")
        self.assertIn("n not reported", table["notes"][0]["raw_text"])
        self.assertEqual(table["header_rows"], [])
        self.assertEqual(table["header_status"], "unresolved")

    def mixed_page(self, *, title="Table 4. Optical readings", offset=0, overlay=False,
                   gap=8, height=110, duplicate=False, cropped=False):
        from io import BytesIO
        from reportlab.lib.utils import ImageReader
        from reportlab.pdfgen.canvas import Canvas
        from PIL import Image, ImageDraw

        buf = BytesIO()
        pdf = Canvas(buf, pagesize=(600, 480), invariant=1)
        if cropped:
            pdf.setCropBox((0, 0, 580, 450))
        pdf.drawString(20, 430, "This is a searchable page with more than twenty characters.")
        pdf.drawString(315 + offset, 370, title)
        pdf.drawString(20, 290, "The other column must stay out of the OCR crop.")
        raster = Image.new("L", (500, 220), "white")
        ImageDraw.Draw(raster).text((15, 14), "Shade  Power", fill="black")
        pdf.drawImage(ImageReader(raster), 315, 370-gap-height, 250, height)
        if duplicate:
            pdf.drawImage(ImageReader(raster), 316, 368-gap-height, 250, height)
        if overlay:
            pdf.drawString(330, 333, "Existing searchable table")
        pdf.save()
        return DocumentBytes(buf.getvalue(), ".pdf")

    def test_auto_ocr_of_captioned_raster_preserves_page_positions(self):
        from litsearch.document_review import _review_rows, _page_overview
        from litsearch.table_viewer import _groups

        def engine(command, **kwargs):
            scale = int(command[command.index("--dpi") + 1]) / 144
            out = [TSV]
            for r, pair in enumerate((("Shade", "Power"), ("Blue", "58.2"), ("Gray", "66.5"))):
                for c, token in enumerate(pair):
                    box = [int(v * scale) for v in (30 + c * 180, 80 + 40 * r, 58, 14)]
                    out.append("\t".join(map(str, [5, 1, 1, 1, r+1, c+1, *box, 97, token])) + "\n")
            kwargs["stdout"].write("".join(out).encode())
            kwargs["stdout"].flush()
            return SimpleNamespace(pid=12345, poll=lambda: 0, wait=lambda timeout: 0)

        source = self.mixed_page()
        with (patch("litsearch.document_parse.shutil.which", return_value="tesseract"),
              patch("litsearch.document_parse.subprocess.Popen", side_effect=engine) as run):
            result = parse_document(source, Options(ocr="auto", dpi=144, ocr_check_dpi=288, ocr_check_region=True))
        self.assertEqual(run.call_count, 2)
        page, = result["pages"]
        self.assertIn("other column", page["native"]["text"])
        self.assertEqual(page["ocr_focus"]["caption"], "Table 4. Optical readings")
        self.assertEqual(page["ocr_check"]["compared_cells"], 6)
        self.assertEqual(page["ocr"]["region"]["page_size_pixels"], [1200, 960])
        self.assertLess(page["ocr"]["image_size_pixels"][0], 600)
        self.assertIn("图片", next(_page_overview(result))[1])
        table, = [t for t in result["tables"] if t["cells"]]
        self.assertEqual(table["raw_matrix"][-1], ["Gray", "66.5"])
        self.assertEqual(table["status"], "unresolved")
        self.assertIsNone(result["human_review"])
        word = table["cells"][0]["word_records"][0]
        self.assertEqual(word["bbox_pixels"], [30, 80, 88, 94])
        dx, dy = page["ocr"]["region"]["origin_pixels"]
        box = [30 + dx, 80 + dy, 88 + dx, 94 + dy]
        self.assertGreater(box[0], 630)
        self.assertAlmostEqual(word["bbox_pdf_points_bottom_left"][0], box[0]/2, delta=.1)
        group, = list(_groups(result))
        self.assertEqual(group["units"], [1200, 960])
        self.assertEqual(group["cells"][0]["source_box"], box)
        self.assertEqual(next(row[12] for row in _review_rows(result) if row[9] == "OCR"),
                         ", ".join(f"{v:.2f}" for v in box))

    def test_auto_ignores_unrelated_or_ambiguous_images_and_honors_off(self):
        with patch("litsearch.document_parse._ocr_pdf") as run:
            parse_document(self.mixed_page())
            parse_document(self.mixed_page(), Options(ocr="auto", min_native_chars=0))
            for kwargs in ({"title": "Table 2 shows the results."}, {"title": "Figure 4. Optical readings"},
                           {"offset": -290}, {"overlay": True}, {"gap": 80}, {"height": 10},
                           {"duplicate": True}, {"cropped": True}, {"title": "Table 1.2 reports values."},
                           {"title": "Table 2 - 4 show values."}, {"title": "Table 1 Shows the results."}):
                with self.subTest(**kwargs):
                    page, = parse_document(self.mixed_page(**kwargs), Options(ocr="auto"))["pages"]
                    self.assertNotIn("ocr_focus", page)
                    self.assertIsNone(page["ocr"])
            run.assert_not_called()

    def test_captioned_raster_supports_standalone_labels_and_localized_titles(self):
        from litsearch.document_parse import _image_title

        for text in ("Table S1", "Supplementary Table S4", "Tab. 5. Lamp positions",
                     "TABLE III: Voltage", "表 2：光学测量", "表3 光学测量", "表4"):
            self.assertTrue(_image_title(text), text)
        for text in ("Figure 1", "Table 1.2 reports results.", "Tables 1 to 3", "Table 2019",
                     "表3所示", "表 4 列出了结果。", "表 3-5 说明情况", "如表 1 所示"):
            self.assertFalse(_image_title(text), text)

        with patch("litsearch.document_parse._ocr_pdf", side_effect=ParseError("missing")) as run:
            parse_document(self.mixed_page(title="Table 4"), Options(ocr="auto"))
        self.assertEqual(run.call_count, 1)
        self.assertEqual(run.call_args.kwargs["region"]["caption"], "Table 4")

    def test_auto_raster_missing_engine_or_no_grid_does_not_appear_complete(self):
        for missing in (False, True):
            with self.subTest(missing=missing), patch(
                    "litsearch.document_parse._ocr_pdf", side_effect=ParseError("missing") if missing else None,
                    return_value={"table_candidates": [], "quality": "confidence_only_not_validated"}):
                result = parse_document(self.mixed_page(), Options(ocr="auto"))
                self.assertEqual(result["status"], "partial")
                self.assertIn("ocr" if missing else "ocr_table",
                              [e["layer"] for e in result["pages"][0]["errors"]])

    def test_missing_secondary_language_never_replaces_primary_or_native_pdf_text(self):
        def engine(command, **kwargs):
            if command[command.index("--dpi") + 1] == "300":
                kwargs["stderr"].write(b"Failed loading language 'chi_sim'\n")
            return fake_engine(command, **kwargs)

        source = self.pdf()
        with (patch("litsearch.document_parse.shutil.which", return_value="fake"),
              patch("litsearch.document_parse.subprocess.Popen", side_effect=engine)):
            report = parse_document(source, Options(ocr="always", language="chi_sim+eng",
                                                    ocr_check_dpi=300, pages="2", min_ocr_confidence=0))
        page, = report["pages"]
        self.assertEqual(page["status"], "partial")
        self.assertEqual(page["native"]["text"], "Second page native text remains separate.")
        self.assertEqual(len(page["ocr"]["words"]), 4)
        self.assertNotIn("ocr_check", page)
        self.assertEqual(page["errors"][0]["layer"], "ocr_check")
        self.assertEqual(page["errors"][0]["missing_languages"], ["chi_sim"])

    def test_memory_pdf_can_skip_character_metadata_without_changing_table_evidence(self):
        raw = self.pdf().read_bytes()
        full = parse_document(DocumentBytes(raw, ".pdf"))
        source = DocumentBytes(raw, ".pdf", keep_pdf_characters=False)
        lean = parse_document(source)
        self.assertEqual(full["tables"], lean["tables"])
        self.assertEqual(full["source"], lean["source"])
        path = self.root / "compact-input.pdf"
        path.write_bytes(raw)
        target = self.root / "compact-report"
        self.assertEqual(main([str(path), "--out-dir", str(target), "--omit-page-characters"]), 0)
        compact = json.loads((target / "document.json").read_bytes())
        self.assertTrue(compact["options"]["omit_page_characters"])
        self.assertEqual(compact["pages"], json.loads(json.dumps(lean["pages"])))
        self.assertEqual(compact["tables"], json.loads(json.dumps(full["tables"])))
        for a, b in zip(full["pages"], lean["pages"], strict=True):
            self.assertTrue(a["native"]["characters"])
            self.assertNotIn("characters", b["native"])
            self.assertEqual(a["native"]["text"], b["native"]["text"])
        with self.assertRaisesRegex(ParseError, "max_output_bytes"):
            parse_document(source, Options(max_output_bytes=1))

    def test_pdf_raster_adapter_mapping_and_separate_layer(self):
        path = self.pdf(image=True)
        with patch("litsearch.document_parse.shutil.which", return_value="fake"), \
             patch("litsearch.document_parse.subprocess.Popen", side_effect=fake_engine):
            result = parse_document(path, Options(ocr="auto"))
        self.assertEqual(result["pages"][0]["native"]["text"], "")
        word = result["pages"][0]["ocr"]["words"][0]
        self.assertIn("bbox_pdf_points_bottom_left", word)
        self.assertIsNone(result["pages"][1]["ocr"])
        self.assertEqual(result["pages"][0]["ocr"]["quality"], "noisy_or_empty")

    def test_pdf_side_check_maps_to_the_page_and_never_confuses_opposite_columns(self):
        from PIL import Image
        from litsearch.document_review import _page_overview, _unmatched_rows
        from litsearch.table_viewer import _groups
        from tests.test_ocr_layout import TABLE, words_for

        source = self.pdf(image=True)
        calls = []

        def engine(command, **kwargs):
            with Image.open(command[1]) as image:
                width, height = image.size
            mode = int(command[command.index("--psm") + 1])
            calls.append((width, height, mode))
            # The first table is on the right. Both halves have identical
            # row and column labels. Matching by indices alone would be wrong.
            offset = 450 if width == height else 0
            lines = [TSV]
            for num, word in enumerate(words_for(TABLE), 1):
                left, top, right, bottom = word["bbox_pixels"]
                box = [round(x * height / 900) for x in (offset + left, top, right - left, bottom - top)]
                fields = [5, *word["line"], num, *box, 97, word["raw_text"]]
                lines.append("\t".join(map(str, fields)) + "\n")
            kwargs["stdout"].write("".join(lines).encode())
            kwargs["stdout"].flush()
            return SimpleNamespace(pid=12345, poll=lambda: 0, wait=lambda timeout: 0)

        for side, dpi, layout in (("left", None, None), ("right", None, None), ("right", 360, "column")):
            calls.clear()
            with (self.subTest(side=side, dpi=dpi),
                  patch("litsearch.document_parse.shutil.which", return_value="fake"),
                  patch("litsearch.document_parse.subprocess.Popen", side_effect=engine)):
                doc = parse_document(source, Options(ocr="auto", dpi=216, ocr_check_side=side,
                                                     ocr_check_dpi=dpi, ocr_check_layout=layout))
                size = 1500 if dpi else 900
                self.assertEqual(calls, [(900, 900, 3), (size // 2, size, 4 if layout else 3)])
                page, native = doc["pages"]
                self.assertNotIn("ocr_check", native)
                self.assertNotIn("region", page["ocr"])
                check = page["ocr_check"]
                self.assertEqual(check["region"]["side"], side)
                start = size // 2 if side == "right" else 0
                self.assertEqual(check["region"]["bbox_pixels"], [start, 0, start + size // 2, size])
                self.assertEqual(check["compared_cells"], 15 if side == "right" else 0)
                self.assertEqual(check["unmatched_check_cells"], 0 if side == "right" else 15)
                self.assertEqual(check["raw_matrices"], [TABLE])
                self.assertEqual([t["raw_matrix"] for t in doc["tables"]], [TABLE])
                self.assertIsNone(doc["human_review"])
                note = next(_page_overview(doc))[1]
                self.assertIn("右半页" if side == "right" else "左半页", note)
                self.assertNotIn("表框附近", note)
                if side == "left":
                    primary, secondary = _groups(doc)
                    self.assertEqual(doc["status"], "partial")
                    self.assertEqual(primary["cells"][0]["source_box"][0], 460)
                    self.assertEqual(secondary["cells"][0]["source_box"][0], 10)
                    self.assertTrue(next(_unmatched_rows(doc))[5].startswith("10.00, "))

    def test_cross_column_rules_keep_a_truncated_half_table_out_of_the_comparison(self):
        from reportlab.pdfgen.canvas import Canvas
        from litsearch.document_parse import _ocr_rows
        from litsearch.document_review import _page_overview
        from tests.test_ocr_layout import TABLE, words_for

        def read(image, number, opts, deadline, *args, **kwargs):
            words = words_for(TABLE)
            return {"table_candidates": _ocr_rows(words, number), "words": words, "table_detection": {},
                    "engine": "tesseract", "image_size_pixels": list(image.size), "raw_tsv": TSV,
                    "dpi": opts.dpi, "quality": "confidence_only_not_validated"}

        path = self.root / "cross.pdf"
        pdf = Canvas(str(path), pagesize=(801, 280))
        # One header rule, two rules stopping before the gutter, unrelated
        # footer rules and a genuine crossing frame, respectively.
        for width, rows in ((780, [4]), (381, [4, 145]), (780, [201, 239]), (780, [4, 145])):
            for y in rows:
                pdf.line(4, 280 - y, width, 280 - y)
            pdf.showPage()
        pdf.save()
        with patch("litsearch.document_parse._ocr_image", side_effect=read):
            doc = parse_document(path, Options(ocr="always", dpi=72, ocr_check_side="left"))
        checks = [page["ocr_check"] for page in doc["pages"]]
        self.assertEqual([c["compared_cells"] for c in checks], [15, 15, 15, 0])
        self.assertEqual(checks[-1]["region"]["bbox_pixels"], [0, 0, 400, 280])
        self.assertEqual(checks[-1]["table_detection"]["crossed_grids"], [0])
        self.assertEqual(checks[-1]["unmatched_check_cells"], 15)
        self.assertEqual(checks[-1]["raw_matrices"], [TABLE])
        self.assertTrue(all("check_table_fragment" in c["review_flags"] for c in checks[-1]["unmatched_positions"]))
        self.assertEqual(doc["pages"][-1]["status"], "partial")
        self.assertIn("跨过页面中线", list(_page_overview(doc))[-1][1])
        self.assertFalse(any("check_reading" in c for c in doc["tables"][-1]["cells"]))

    def test_half_page_without_rules_does_not_confirm_the_left_columns_of_a_wide_table(self):
        from reportlab.pdfgen.canvas import Canvas
        from litsearch.document_parse import _ocr_rows
        from tests.test_ocr_layout import TABLE, words_for

        source = self.root / "unruled.pdf"
        pdf = Canvas(str(source), pagesize=(800, 240))
        pdf.showPage()
        pdf.save()
        wide = [row + [value] for row, value in zip(TABLE, ("Rate", "1.2", "3.4", "1.8", "5.6"))]

        def read(image, number, opts, deadline, *args, **kwargs):
            words = words_for(wide if image.width == 800 else TABLE, xs=(10, 160, 310, 490))
            return {"table_candidates": _ocr_rows(words, number), "words": words, "table_detection": {},
                    "engine": "tesseract", "image_size_pixels": list(image.size), "raw_tsv": TSV,
                    "dpi": opts.dpi, "quality": "confidence_only_not_validated"}

        with patch("litsearch.document_parse._ocr_image", side_effect=read):
            doc = parse_document(source, Options(ocr="always", dpi=72, ocr_check_side="left"))
        check = doc["pages"][0]["ocr_check"]
        self.assertEqual(check["compared_cells"], 0)
        self.assertEqual(check["unmatched_cells"], 20)
        self.assertEqual(check["unmatched_check_cells"], 15)
        self.assertEqual(check["table_detection"]["crossed_grids"], [0])
        self.assertTrue(all("check_table_fragment" in c["review_flags"] for c in check["unmatched_positions"]))
        self.assertEqual(doc["tables"][0]["raw_matrix"], wide)
        self.assertEqual(check["raw_matrices"], [TABLE])
        self.assertEqual(doc["status"], "partial")
        self.assertIn("ocr_check_split", {e["layer"] for e in doc["pages"][0]["errors"]})

    def test_half_page_only_candidate_can_warn_about_aligned_numbers_on_the_other_side(self):
        from reportlab.pdfgen.canvas import Canvas
        from litsearch.document_parse import _ocr_rows
        from litsearch.document_review import _page_overview
        from tests.test_ocr_layout import TABLE, words_for

        source = self.root / "two-sided.pdf"
        pdf = Canvas(str(source), pagesize=(800, 240))
        pdf.showPage()
        pdf.save()

        def read(image, number, opts, deadline, *args, **kwargs):
            if opts.dpi == 72:
                words = words_for([["Time"], *[["2.75", "8.2"] for _ in range(n)]], xs=(x, x + 80))
                tables = []
            else:
                words = words_for(TABLE)
                for word in words:
                    word["bbox_pixels"] = [v * 2 for v in word["bbox_pixels"]]
                tables = _ocr_rows(words, number)
            return {"table_candidates": tables, "words": words, "table_detection": {},
                    "engine": "tesseract", "image_size_pixels": list(image.size), "raw_tsv": TSV,
                    "dpi": opts.dpi, "quality": "confidence_only_not_validated"}

        for side, x, n, alert in (("left", 430, 4, True), ("right", 10, 3, True),
                                 ("left", 430, 2, False), ("right", 430, 4, False)):
            with self.subTest(side=side, x=x, n=n), patch("litsearch.document_parse._ocr_image", side_effect=read):
                doc = parse_document(source, Options(ocr="always", dpi=72, ocr_check_dpi=144, ocr_check_side=side))
                check = doc["pages"][0]["ocr_check"]
                self.assertEqual(check["raw_matrices"], [TABLE])
                self.assertFalse(doc["tables"])
                self.assertEqual(check["unmatched_check_cells"], 15)
                self.assertNotIn("crossed_grids", check["table_detection"])
                self.assertEqual(check["table_detection"].get("opposite_numeric_rows"), n if alert else None)
                self.assertEqual("并排" in next(_page_overview(doc))[1], alert)

    def test_rotated_pdf_ocr_posconv(self):
        path = self.pdf(image=True, rotated=True)
        with patch("litsearch.document_parse.shutil.which", return_value="fake"), \
             patch("litsearch.document_parse.subprocess.Popen", side_effect=fake_engine):
            result = parse_document(path, Options(ocr="always", pages="1"))
        self.assertEqual(result["pages"][0]["rotation"], 90)
        bbox = result["pages"][0]["ocr"]["words"][0]["bbox_pdf_points_bottom_left"]
        self.assertEqual(len(bbox), 4)
        self.assertTrue(all(0 <= x <= 300 for x in bbox))

    def test_ocr_failure_preserves_other_pages(self):
        path = self.pdf(image=True)
        with patch("litsearch.document_parse.shutil.which", return_value=None):
            result = parse_document(path, Options(ocr="auto"))
        self.assertEqual(result["status"], "partial")
        self.assertEqual(result["pages"][0]["status"], "partial")
        self.assertIn("Second page", result["pages"][1]["native"]["text"])

    def test_native_page_failure_can_still_ocr_and_continue(self):
        path = self.pdf(image=True)
        with patch("litsearch.document_parse._pdf_table", side_effect=RuntimeError("bad table")), \
             patch("litsearch.document_parse.shutil.which", return_value="fake"), \
             patch("litsearch.document_parse.subprocess.Popen", side_effect=fake_engine):
            # Text PDF first page causes table failure, second native page survives.
            result = parse_document(self.pdf(), Options(ocr="always"))
        self.assertEqual(result["status"], "partial")
        self.assertIsNotNone(result["pages"][0]["ocr"])
        self.assertIn("Second page", result["pages"][1]["native"]["text"])

    def test_plot_panels_and_sparse_axes_are_not_extracted_as_ruled_data(self):
        from reportlab.pdfgen import canvas

        path = self.root / "panels.pdf"
        doc = canvas.Canvas(str(path), pagesize=(430, 420))
        for rows, cols, occupied in (
                (1, 3, [(0, i) for i in range(3)]),
                (4, 3, [(0, 0), (1, 1), (3, 2)]),
                (7, 6, [(i, j) for i in (0, 1) for j in (1, 2, 3)])):
            doc.grid([30 + 60 * i for i in range(cols + 1)], [355 - 40 * i for i in range(rows + 1)])
            for r, c in occupied:
                doc.drawString(37 + 60 * c, 330 - 40 * r, f"({chr(97 + c)})")
            doc.drawString(30, 42, "Figure 3. Comparison of panels")
            doc.showPage()
        doc.save()
        result = parse_document(path)
        self.assertEqual([t["page"] for t in result["tables"]], [1, 2, 3])
        for table in result["tables"]:
            self.assertEqual(table["status"], "untrusted")
            self.assertEqual(table["failure_reason"], "insufficient_ruled_table_evidence")
            self.assertEqual(table["cells"], [])
            self.assertEqual(table["raw_matrix"], [])
            self.assertTrue(table["bbox"])

    def test_sparse_table_with_local_caption_and_empty_rows_retains_blanks(self):
        from reportlab.pdfgen import canvas

        path = self.root / "sparse.pdf"
        doc = canvas.Canvas(str(path), pagesize=(430, 420))
        doc.drawString(30, 365, "Table 3. Instrument readings")
        doc.grid([30, 150, 250, 350], [355 - 40 * i for i in range(8)])
        for x, label in zip([37, 157, 257], ["Panel", "Time (s)", "Delay (s)"]):
            doc.drawString(x, 330, label)
        doc.drawString(37, 90, "Reference")
        doc.drawString(157, 90, "0.013")
        doc.save()
        table, = parse_document(path)["tables"]
        self.assertEqual(table["status"], "extracted_pending_review")
        self.assertEqual(table["raw_matrix"][3], ["", "", ""])
        self.assertEqual(table["raw_matrix"][-1], ["Reference", "0.013", ""])

    def test_actual_merged_geometry(self):
        from reportlab.pdfgen import canvas
        path = self.root / "merged.pdf"
        doc = canvas.Canvas(str(path), pagesize=(300, 300))
        for y in (240, 210, 180):
            doc.line(20, y, 220, y)
        for x in (20, 220):
            doc.line(x, 180, x, 240)
        doc.line(100, 180, 100, 210)
        doc.drawString(30, 220, "Merged (g/L)")
        doc.drawString(30, 190, "A")
        doc.drawString(110, 190, "0.4")
        doc.save()
        result = parse_document(path)
        table = result["tables"][0]
        merged = next(c for c in table["cells"] if c["colspan"] == 2)
        self.assertEqual(merged["raw_text"], "Merged (g/L)")
        self.assertEqual(table["grid"][0][0], table["grid"][0][1])
        self.assertIsNone(table["raw_matrix"][0][1])

    def test_unruled_table_is_extracted_with_local_caption_and_without_body_text(self):
        from reportlab.pdfgen import canvas
        path = self.root / "unruled.pdf"
        doc = canvas.Canvas(str(path), pagesize=(360, 360))
        doc.drawString(30, 320, "Table 1 Strains used in this study")
        for y, values in ((290, ("Strain", "Characteristics", "Source")),
                          (265, ("D-Paol07", "D-Paol06 delta-ldhA", "This study")),
                          (240, ("D-Paol08", "D-Paol07 delta-mgsA", "This study")),
                          (215, ("D-Paol09", "D-Paol08 delta-panB", "This study"))):
            for x, value in zip((30, 130, 280), values):
                doc.drawString(x, y, value)
        doc.drawString(30, 190, "2.1 Results")
        doc.drawString(30, 170, "This body paragraph is not part of the table.")
        doc.save()
        result = parse_document(path, Options(table_strategy="text"))
        self.assertEqual(len(result["tables"]), 1)
        table = result["tables"][0]
        self.assertEqual(table["status"], "extracted_pending_review", table)
        self.assertEqual(max(map(len, table["raw_matrix"])), 3)
        self.assertIn("D-Paol07", " ".join(str(value) for row in table["raw_matrix"] for value in row))
        self.assertEqual(table["caption"]["raw_text"], "Table 1 Strains used in this study")
        self.assertNotIn("body paragraph", " ".join(str(value) for row in table["raw_matrix"] for value in row))

    def test_short_unpunctuated_two_column_prose_is_not_a_table(self):
        from reportlab.pdfgen import canvas
        path = self.root / "short-unpunctuated-prose.pdf"
        doc = canvas.Canvas(str(path), pagesize=(600, 800))
        left = ("Cells grew in minimal medium", "Samples came from overnight culture",
                "Biomass increased during incubation", "Cultures stayed below thirty degrees",
                "Replicates followed the same protocol")
        right = ("Products formed during the reaction", "Analysis used liquid chromatography",
                 "Standards covered the measured range", "Controls contained no added substrate",
                 "Results matched the previous experiment")
        for index, (left_line, right_line) in enumerate(zip(left, right)):
            y = 740 - index * 28
            doc.drawString(40, y, left_line)
            doc.drawString(325, y, right_line)
        doc.save()
        result = parse_document(path, Options(table_strategy="text"))
        self.assertFalse(any(table["status"] == "extracted_pending_review" for table in result["tables"]),
                         [(table.get("status"), table.get("failure_reason"))
                          for table in result["tables"]])
        self.assertTrue(all(table["extraction_status"] == "not_reliably_extracted"
                            and table["raw_matrix"] == [] for table in result["tables"]))

    def test_unruled_units_survive_column_alignment_and_missing_values(self):
        from reportlab.pdfgen import canvas
        rows = [["Label", "Time (s)", "Bias (mV)"], ["Amber", "2.3", "-13.2"],
                ["Blue", "3.2", "26.9"], ["Coral", "", "39.6"], ["Gold", "5.0", "52.3"],
                ["Indigo", "6.9", "65.0"], ["Pink", "7.8", "78.7"]]
        for mode in ("drawString", "drawRightString", "drawCentredString"):
            path = self.root / (mode + ".pdf")
            doc = canvas.Canvas(str(path), pagesize=(600, 510))
            doc.drawString(35, 440, "Table 1. Readings")
            for i, row in enumerate(rows):
                for j, (x, value) in enumerate(zip((48, 226, 416), row)):
                    if value:
                        getattr(doc, mode if j else "drawString")(x, 400 - i * 28, value)
            doc.save()
            with self.subTest(mode=mode):
                tables = parse_document(path, Options(table_strategy="text"))["tables"]
                self.assertEqual(len(tables), 1)
                t = tables[0]
                self.assertEqual([[v or "" for v in row] for row in t["raw_matrix"]], rows)
                self.assertIn("(mV)", t["unit_candidates"])
                self.assertEqual(t["caption"]["raw_text"], "Table 1. Readings")
                self.assertTrue(all(c["raw_characters"] for c in t["cells"] if c["raw_text"]))
                self.assertEqual(t["status"], "extracted_pending_review")

    def test_caption_must_belong_to_the_nearest_table(self):
        from reportlab.pdfgen import canvas
        path = self.root / "two.pdf"
        doc = canvas.Canvas(str(path), pagesize=(460, 700))
        for n, top in enumerate((620, 320), 1):
            doc.drawString(35, top, f"Table {n}. Measurements")
            for i, row in enumerate((("Name", "Color", "Value"), ("A", "Red", "2.4"),
                                     ("B", "Pink", "7.1"), ("C", "Gold", "3.6"))):
                for x, value in zip((35, 165, 295), row):
                    doc.drawString(x, top - 26 - i * 25, value)
        doc.save()
        tables = parse_document(path, Options(table_strategy="text"))["tables"]
        self.assertEqual([(t["caption"] or {}).get("raw_text") for t in tables],
                         ["Table 1. Measurements", "Table 2. Measurements"])

    def test_segmented_header_recovers_wrapped_labels_next_to_staggered_prose(self):
        from reportlab.pdfgen import canvas
        path = self.root / "staggered.pdf"
        doc = canvas.Canvas(str(path), pagesize=(600, 600))
        expected = [["Panel", "Signal\n(mV)", "Power\n(W)", "Area\n(cm2)"]]
        for side in (0, 300):
            doc.setFont("Helvetica", 8)
            for index in range(32):
                doc.drawString(24 + 300 - side, 558 - 14 * index,
                               "The instrument was checked using a light source.")
            doc.drawString(24 + side, 292, "Table 4")
            doc.drawString(24 + side, 282, "Calibration readings")
            for y in (278, 130):
                doc.line(24 + side, y, 274 + side, y)
            for col, header in enumerate(expected[0]):
                x = 30 + side + 62 * col
                doc.line(x, 248, x + 50, 248)
                for j, part in enumerate(header.splitlines()):
                    doc.drawString(x, 265 - 10 * j, part)
            for n, y in enumerate((235, 211, 178, 151)):
                label = "Panel\n" + ("(label-\ncase)" if n == 1 else f"(A{n})")
                values = [label, f"{20 - n}.3", f"{10 + n}.5", f"{n}.01"]
                if not side:
                    expected.append(values)
                for j, part in enumerate(label.splitlines()):
                    doc.drawString(30 + side + (4 if j else 0), y - 10 * j, part)
                for i, value in enumerate(values[1:], 1):
                    doc.drawRightString(30 + side + 62 * i + 35, y, value)
            doc.showPage()
        doc.save()
        report = parse_document(path)
        self.assertEqual([t["raw_matrix"] for t in report["tables"]], [expected, expected])
        for t in report["tables"]:
            self.assertEqual(t["caption"]["raw_text"], "Table 4\nCalibration readings")
            self.assertEqual(t["status"], "extracted_pending_review")
            self.assertTrue(all(cell["raw_characters"] for cell in t["cells"]))
            self.assertTrue(all(cell["span_evidence"] == "text_inferred" for cell in t["cells"]))
            self.assertTrue(all("check_wrapped_label" in cell.get("review_flags", [])
                                for cell in t["cells"] if cell["column"] == 0 and cell["row"]))

    def test_segmented_header_needs_local_caption_frame_and_unambiguous_data(self):
        import pdfplumber
        from reportlab.pdfgen import canvas
        from litsearch.document_parse import _underlined_grids
        from litsearch.document_review import _review_rows

        path = self.root / "controls.pdf"
        doc = canvas.Canvas(str(path), pagesize=(440, 420))
        cases = ("good", "caption", "bottom", "number", "rule", "overlap", "continued", "unclosed")
        for case in cases:
            doc.setFont("Helvetica", 9)
            doc.drawString(245 if case == "caption" else 20, 360, "Table 3. Local readings")
            doc.line(20, 350, 230, 350)
            if case != "bottom":
                doc.line(20, 200, 230, 200)
            for i, value in enumerate(("Label", "V (cid:12)", "Time")):
                x = 25 + 70 * i
                doc.drawString(x, 330, value)
                if case != "rule" or i != 2:
                    doc.line(x, 325, x + (75 if case == "overlap" else 58), 325)
                for r in range(4):
                    text = f"Group{r}" if i == 0 else f"{i}.{r}"
                    doc.drawString(x, 310 - 25 * r, "many" if case == "number" and (i, r) == (2, 2) else text)
            if case in ("continued", "unclosed"):
                doc.drawString(25, 298, "new sample" if case == "continued" else "(unclosed")
            doc.showPage()
        doc.save()
        with pdfplumber.open(path) as pdf:
            for page, case in zip(pdf.pages, cases, strict=True):
                frame = _TablePage(page)
                grids = list(_underlined_grids(frame, Options()))
                with self.subTest(case=case):
                    self.assertEqual(len(grids), int(case == "good"))
                    if case == "good":
                        table = _pdf_table(frame, grids[0], "table-1", 1, Options(), text_strategy=True)
                        flags = [c for c in table["cells"] if "check_pdf_glyph" in c.get("review_flags", [])]
                        self.assertEqual([c["raw_text"] for c in flags], ["V (cid:12)"])
                        self.assertEqual(flags[0]["status"], "unresolved")
                        marked = [r for r in _review_rows({"tables": [table]}) if r[0] == "优先核对"]
                        self.assertEqual(len(marked), 1)
                        self.assertIn("字符", marked[0][6])

    def test_pdf_text_grid_does_not_clip_an_adjacent_paragraph_into_a_column(self):
        from reportlab.pdfgen import canvas
        path = self.root / "side-column.pdf"
        doc = canvas.Canvas(str(path), pagesize=(635, 197))
        grid = [["Color", "Time (s)", "Bias (mV)"],
                ["Coral", "4.13", "6.14"], ["Blue", "4.44", "6.57"],
                ["Violet", "4.75", "7.00"], ["Silver", "5.06", "7.43"]]
        for heading, x, lines in [
                ("", 265, ["This record comes from the following section.",
                           "This sample was recorded a day later.",
                           "Most labels remain in the original position.",
                           "We compared these readings with the chart."]),
                ("Discussion", 345, ["This sample was recorded a day later.",
                                     "The display was covered for a minute.",
                                     "Most labels remain in the original position.",
                                     "The observer wrote down a second reading."])]:
            doc.setFont("Times-Bold", 10.2)
            doc.drawString(22, 156, "Table 1. Readings")
            for j, (row, phrase) in enumerate(zip(grid, [heading] + lines)):
                y = 131 - j * 21
                doc.setFont("Times-Roman" if j else "Times-Bold", 10.2)
                for left, label in zip((22, 97, 171, x), row + [phrase]):
                    doc.drawString(left, y, label)
            doc.showPage()
        doc.save()
        report = parse_document(path, Options(table_strategy="text"))
        matrices = [table["raw_matrix"] for table in report["tables"] if table["raw_matrix"]]
        self.assertEqual(matrices, [grid, grid])
        second = next(t for t in report["tables"] if t["page"] == 2 and t["cells"])
        self.assertIn("check_adjacent_prose", second["cells"][0]["review_flags"])
        self.assertEqual(second["cells"][0]["status"], "unresolved")

    def test_wide_numeric_table_is_not_split_by_a_false_prose_gutter(self):
        from reportlab.pdfgen import canvas
        path = self.root / "wide-numeric.pdf"
        doc = canvas.Canvas(str(path), pagesize=(710, 360))
        doc.setFont("Helvetica", 8.5)
        doc.drawString(25, 340, "Table 1. Readings")
        expected = []
        for i in range(14):
            values = [f"Item{j+1}" if not i else (f"R{i:03d}" if not j else f"{i+1}.{j}") for j in range(10)]
            for j, value in enumerate(values):
                doc.drawString(25 + j * 65, 318 - i * 15, value)
            expected.append(values)
        doc.save()
        report = parse_document(path, Options(table_strategy="text"))
        self.assertEqual([t["raw_matrix"] for t in report["tables"]], [expected])
        self.assertEqual(report["tables"][0]["cells"][-1]["raw_text"], expected[-1][-1])

    def test_pdf_leading_notes_must_be_inside_the_captioned_panel(self):
        from reportlab.pdfgen import canvas
        path = self.root / "leading-notes.pdf"
        doc = canvas.Canvas(str(path), pagesize=(552, 246))
        notes = ["The observer wrote down a second reading.", "Replace the label on the next visit.",
                 "This sample was recorded a day later.", "We compared these readings with the chart.",
                 "Most labels remain in the original position.", "All seats remained in the same place.",
                 "The display shows this in pale blue."]
        colors = ["Green", "Lake", "Teal", "Violet", "Navy", "Silver", "Coral"]
        rows = [["Notes", "Color", "Time (s)", "Bias (mV)"]] + [
            [s, colors[j], f"{4.39+j*.31:.2f}", f"{6.42+j*.43:.2f}"] for j, s in enumerate(notes)]
        for title_x in (26, 299):
            doc.setFont("Helvetica-Bold", 9.8)
            doc.drawString(title_x, 205, "Table 6. Sample survey")
            for j, row in enumerate(rows):
                doc.setFont("Helvetica" if j else "Helvetica-Bold", 9.8)
                for x, value in zip((26, 299, 374, 448), row):
                    doc.drawString(x, 180 - 19 * j, value)
            doc.showPage()
        doc.save()
        report = parse_document(path)
        first, = [t for t in report["tables"] if t["page"] == 1 and t["cells"]]
        self.assertEqual(first["raw_matrix"], rows)
        self.assertTrue(all("check_note_column" in c["review_flags"] and c["status"] == "unresolved"
                            for c in first["cells"] if c["column"] == 0))
        for t in report["tables"]:
            if t["page"] == 2:
                self.assertFalse(any(c["raw_text"] in notes for c in t["cells"]))

    def test_interrupted_vertical_rules_require_a_bottom_and_matching_values(self):
        from reportlab.pdfgen import canvas

        for name, last, closed in [
                ("candidate", ["L14", "10.45", "-8.0"], True),
                ("open", ["L14", "10.45", "-8.0"], False),
                ("notes", ["Note", "10.45", "-8.0"], True),
                ("prose", ["L14", "adjusted", "see text"], True)]:
            with self.subTest(name=name):
                path = self.root / (name + ".pdf")
                doc = canvas.Canvas(str(path), pagesize=(500, 380))
                doc.setFont("Helvetica", 11)
                for x in (20, 160, 300, 440):
                    doc.line(x, 330, x, 194)
                for i in range(7 if closed else 6):
                    doc.line(20, 330 - i * 25, 440, 330 - i * 25)
                rows = [["Run", "Power (W)", "Temperature (C)"]]
                rows.extend([[f"L{10+i}", f"{i}.67", f"-{i}.2"] for i in range(4)])
                for i, row in enumerate(rows + [last]):
                    for j, cell in enumerate(row):
                        doc.drawString(25 + j * 140, 313 - i * 25, cell)
                doc.save()
                table, = parse_document(path, Options())["tables"]
                self.assertEqual(table["extractor_matrix"], rows)
                self.assertEqual(table["raw_matrix"], rows + ([last] if name == "candidate" else []))
                inferred = [c for c in table["cells"] if "check_interrupted_rules" in c.get("review_flags", [])]
                if name == "candidate":
                    self.assertEqual([c["raw_text"] for c in inferred], last)
                    self.assertTrue(all(c["status"] == "unresolved" and c["raw_characters"] for c in inferred))
                else:
                    self.assertFalse(inferred)

    def test_tight_columns_preserve_header_units_and_independent_signed_values(self):
        from reportlab.pdfgen import canvas
        from litsearch.document_parse import _retains_text

        self.assertTrue(_retains_text([["Run Po", "wer ("]], [["Run", "Power (W)"]]))
        self.assertFalse(_retains_text([["Run", "Power (W)"]], [["Run", "Power (kW)"]]))
        self.assertFalse(_retains_text([["Run", "Power"], ["A", "1.2"]],
                                       [["Run", "Power"], ["A", "12"]]))
        path = self.root / "narrow.pdf"
        doc = canvas.Canvas(str(path), pagesize=(550, 400))
        doc.setFont("Courier", 12)
        doc.drawString(25, 365, "Table 4. Measurements")
        rows = [["Run", "Power (W)", "Size (cm)", "Temperature"]]
        rows.extend([[f"Test{i}", f"2{i}.01", f"+{i}.87", f"3{i}.6"] for i in range(7)])
        for i, row in enumerate(rows):
            y = 339 - i * 24
            doc.drawString(25, y, row[0])
            doc.drawRightString(205, y, row[1])
            doc.drawString(220, y, row[2])
            doc.drawString(355, y, row[3])
        doc.save()
        table, = parse_document(path, Options())["tables"]
        self.assertEqual(table["raw_matrix"], rows)

    def test_rejected_table_uses_first_matrix_only_for_shape(self):
        page = SimpleNamespace(width=100, height=100)
        found = SimpleNamespace(bbox=(0, 0, 90, 90), extract=Mock(return_value=[["value"], [" "]]))
        table = _pdf_table(page, found, "table-1", 1, Options())
        found.extract.assert_called_once_with()
        self.assertEqual((table["status"], table["candidate_shape"], table["raw_matrix"]),
                         ("untrusted", [1, 1], []))

    def test_double_column_prose_cannot_be_reported_as_a_reliable_table(self):
        from reportlab.pdfgen import canvas
        path = self.root / "two-column-prose.pdf"
        doc = canvas.Canvas(str(path), pagesize=(600, 800))
        left = ("Cells grew in minimal medium", "Samples came from overnight culture",
                "Biomass increased during incubation", "Cultures stayed below thirty degrees",
                "Replicates followed the same protocol")
        right = ("Products formed during the reaction", "Analysis used liquid chromatography",
                 "Standards covered the measured range", "Controls contained no added substrate",
                 "Results matched the previous experiment")
        for index, (left_line, right_line) in enumerate(zip(left, right)):
            y = 740 - index * 28
            doc.drawString(40, y, left_line)
            doc.drawString(325, y, right_line)
        doc.save()
        result = parse_document(path, Options(table_strategy="text"))
        self.assertFalse(any(table["status"] == "extracted_pending_review" for table in result["tables"]),
                         result["tables"])
        for table in result["tables"]:
            self.assertEqual(table["status"], "untrusted")
            self.assertEqual(table["extraction_status"], "not_reliably_extracted")
            self.assertEqual(table["raw_matrix"], [])

    def test_repeated_single_column_prose_and_table_reference_are_not_tables(self):
        from reportlab.pdfgen import canvas
        path = self.root / "repeated-prose.pdf"
        doc = canvas.Canvas(str(path), pagesize=(600, 800))
        doc.drawString(40, 760, "Table 1 shows the experiments discussed below.")
        for index in range(8):
            doc.drawString(40, 720 - index * 28,
                           "The repeated sentence describes the measured strain under controlled conditions.")
        doc.save()
        result = parse_document(path, Options(table_strategy="text"))
        self.assertFalse(any(table["status"] == "extracted_pending_review" for table in result["tables"]),
                         result["tables"])
        self.assertTrue(all(table["extraction_status"] == "not_reliably_extracted"
                            for table in result["tables"]))

    def test_wide_heading_does_not_bridge_two_column_gutter(self):
        import pdfplumber
        from reportlab.pdfgen import canvas
        path = self.root / "two-column-heading-bridge.pdf"
        doc = canvas.Canvas(str(path), pagesize=(900, 800))
        doc.setFont("Helvetica", 20)
        doc.drawString(35, 770, "A full-width section heading bridging the page center across both columns")
        doc.setFont("Helvetica", 10)
        left = ("The engineered strain was cultivated in minimal medium.",
                "Samples were collected during exponential growth.",
                "Cell density was measured using optical absorbance.",
                "Each experiment was performed in biological triplicate.",
                "The resulting cultures were stored at low temperature.")
        right = ("The reaction was analyzed with high-performance liquid chromatography.",
                 "The mobile phase was maintained at a constant flow rate.",
                 "A standard curve was generated from authentic compounds.",
                 "All measurements were corrected with blank controls.",
                 "Statistical analyses used the reported replicate values.")
        for index, (left_line, right_line) in enumerate(zip(left, right)):
            y = 730 - index * 28
            doc.drawString(40, y, left_line)
            doc.drawString(500, y, right_line)
        doc.save()
        with pdfplumber.open(path) as pdf:
            _, _, gutter = _TablePage(pdf.pages[0]).table_layout
            self.assertIsNotNone(gutter)
        result = parse_document(path, Options(table_strategy="text"))
        self.assertFalse(any(table["status"] == "extracted_pending_review" for table in result["tables"]),
                         [(table.get("status"), table.get("failure_reason"), table.get("bbox"))
                          for table in result["tables"]])

    def test_short_caption_keeps_all_columns_and_does_not_clip_long_table(self):
        import pdfplumber
        from reportlab.pdfgen import canvas
        path = self.root / "long-unruled-table.pdf"
        doc = canvas.Canvas(str(path), pagesize=(360, 1000))
        doc.drawString(30, 970, "Table 1. Long strain screen")
        rows = [("Strain", "Index", "Description")]
        rows.extend((f"S{index:02d}", str(index), f"Variant{index:02d}")
                    for index in range(25))
        for index, values in enumerate(rows):
            y = 942 - index * 24
            for x, value in zip((30, 130, 280), values):
                doc.drawString(x, y, value)
        doc.drawString(30, 285, "2.1 Results")
        doc.save()
        with pdfplumber.open(path) as pdf:
            _, _, gutter = _TablePage(pdf.pages[0]).table_layout
            self.assertIsNone(gutter, "table column gaps must not masquerade as a gutter")
        result = parse_document(path, Options(table_strategy="text"))
        self.assertEqual(len(result["tables"]), 1)
        table = result["tables"][0]
        self.assertEqual(table["status"], "extracted_pending_review", table)
        self.assertEqual(len(table["raw_matrix"]), 26)
        self.assertTrue(all(len(row) == 3 for row in table["raw_matrix"]))
        identifiers = [row[0] for row in table["raw_matrix"][1:] if row and row[0]]
        self.assertEqual(len([value for value in identifiers if str(value).startswith("S")]), 25)
        self.assertEqual([str(row[1]) for row in table["raw_matrix"][1:]],
                         [str(index) for index in range(25)])
        self.assertEqual([str(row[2]) for row in table["raw_matrix"][1:]],
                         [f"Variant{index:02d}" for index in range(25)])
        self.assertEqual({cell["span_evidence"] for cell in table["cells"]}, {"text_inferred"})

    @unittest.skipUnless(os.environ.get("LITSEARCH_DPANTHENOL_PDF"),
                         "Set LITSEARCH_DPANTHENOL_PDF to run the actual page-3 regression")
    def test_actual_dpanthenol_pdf_page3_table_integrity(self):
        path = Path(os.environ["LITSEARCH_DPANTHENOL_PDF"])
        self.assertTrue(path.is_file(), "configured actual PDF does not exist")
        result = parse_document(path, Options(pages="3", table_strategy="text"))
        self.assertEqual(result["status"], "extracted_pending_review")
        self.assertEqual(len(result["tables"]), 1)
        table = result["tables"][0]
        self.assertEqual(table["status"], "extracted_pending_review")
        self.assertEqual(max(map(len, table["raw_matrix"])), 3)
        self.assertEqual(len(table["raw_matrix"]), 9)  # header + eight strain records
        unreadable = [(cell["row"], cell["column"], cell["status"]) for cell in table["cells"]
                      if "check_pdf_glyph" in cell.get("review_flags", ())]
        self.assertEqual(unreadable, [(8, 1, "unresolved")])
        self.assertEqual(table["raw_matrix"], [
            ["Strains", "Characteristics", "Sources"],
            ["E. coli\nATCC9637", "Escherichia coli sub sp. ATCC9637", "Laboratory\nstored"],
            ["D-Paol06", "ATCC9637-ΔackA-pta\nΔadhEΔfrdABCDΔtdcDEΔpflBΔpoxB", "This study"],
            ["D-Paol07", "D-Paol06 ΔldhA", "This study"],
            ["D-Paol08", "D-Paol07 ΔmgsA::PJ23119-alsSB.subtilis", "This study"],
            ["D-Paol09", "D-Paol08 ΔykgH_betA::PJ23119-ilvD", "This study"],
            ["D-Paol10", "D-Paol09 ΔtolR::PJ23119-panB-PJ23119-panE", "This study"],
            ["D-Paol11", "D-Paol10 ΔfrwC_frwA::PJ23119-thrA*", "This study"],
            ["D-PAOH", "D-Paol11 pET-28a-MtpanC-\nEfTyrDCS126M(cid:0)N100A(cid:0)E299A", "This study"],
        ])
        records = table["raw_matrix"][1:]
        self.assertTrue(all(len(row) == 3 for row in records))
        ids = [str(row[0]).strip() for row in records if row and row[0]]
        expected = ["ATCC9637", "D-Paol06", "D-Paol07", "D-Paol08", "D-Paol09",
                    "D-Paol10", "D-Paol11", "D-PAOH"]
        for identifier in expected:
            self.assertEqual(sum(identifier in value for value in ids), 1, identifier)
        characteristics = {str(row[0]): str(row[1] or "") for row in records if row and row[0]}
        for strain, parent in (("D-Paol07", "D-Paol06"), ("D-Paol08", "D-Paol07"),
                               ("D-Paol09", "D-Paol08"), ("D-Paol10", "D-Paol09")):
            self.assertTrue(characteristics[strain].startswith(parent + " "), strain)
        self.assertEqual({row[2] for row in records[1:]}, {"This study"})
        self.assertEqual({cell["span_evidence"] for cell in table["cells"]}, {"text_inferred"})
        flattened = " ".join(str(value or "") for row in table["raw_matrix"] for value in row)
        for contamination in ("P. Zheng", "Antechamber", "The plasmids", "2.2.",
                              "Metabolic Engineering"):
            self.assertNotIn(contamination.lower(), flattened.lower())
        self.assertEqual(table["caption"]["raw_text"], "Table 1\nThe key strains used in this study.")
        self.assertLess(table["bbox"][2], 300)
        self.assertEqual(result["source"]["sha256"], hashlib.sha256(path.read_bytes()).hexdigest())
        self.assertTrue(result["pages"][0]["native"]["characters"])

    @unittest.skipUnless(shutil.which("tesseract"), "Tesseract binary is not installed")
    def test_real_tesseract_on_synthetic_image(self):
        from PIL import Image, ImageDraw, ImageFont
        path = self.root / "real-ocr.png"
        image = Image.new("RGB", (800, 200), "white")
        ImageDraw.Draw(image).text((30, 50), "SYNTHETIC DOSE 0.4 g", font=ImageFont.load_default(size=40), fill="black")
        image.save(path)
        result = parse_document(path, Options(ocr="always"))
        self.assertEqual(result["status"], "extracted_pending_review")
        ocr = result["pages"][0]["ocr"]
        self.assertEqual(ocr["engine"], "tesseract")
        self.assertEqual([word["raw_text"] for word in ocr["words"]],
                         ["SYNTHETIC", "DOSE", "0.4", "g"])
        self.assertEqual(ocr["text"], "SYNTHETIC DOSE 0.4 g")
        # The engine may return code 0 and the same words when only English
        # loaded. The application must not accept that as a bilingual result.
        missing = "litsearch_nonexistent_test_model"
        partial = parse_document(path, Options(ocr="always", language="eng+" + missing))
        self.assertEqual(partial["status"], "partial")
        self.assertIsNone(partial["pages"][0]["ocr"])
        self.assertEqual(partial["errors"][0]["missing_languages"], [missing])


if __name__ == "__main__":
    unittest.main()
