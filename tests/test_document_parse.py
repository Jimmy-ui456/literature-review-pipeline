from __future__ import annotations

import hashlib
import importlib.util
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
                                      _merge_pdf_wrapped_rows, _pdf_column_gutter, _pdf_text_extension,
                                      _stop_tree, main, parse_bounded,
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
        with patch("litsearch.document_parse.parse_bounded") as extract:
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

    def test_memory_pdf_can_skip_character_metadata_without_changing_table_evidence(self):
        raw = self.pdf().read_bytes()
        full = parse_document(DocumentBytes(raw, ".pdf"))
        source = DocumentBytes(raw, ".pdf", keep_pdf_characters=False)
        lean = parse_document(source)
        self.assertEqual(full["tables"], lean["tables"])
        self.assertEqual(full["source"], lean["source"])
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
            self.assertIsNotNone(_pdf_column_gutter(pdf.pages[0]))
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
            self.assertIsNone(_pdf_column_gutter(pdf.pages[0]), "table column gaps must not masquerade as a gutter")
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


if __name__ == "__main__":
    unittest.main()
