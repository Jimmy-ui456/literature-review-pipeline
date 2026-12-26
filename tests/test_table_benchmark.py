import importlib.util
import io
import json
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from scripts.benchmark_tables import evaluate, main, score


class TableBenchmarkTests(unittest.TestCase):
    def test_chinese_corpus_requires_a_font_and_one_pass_image_ocr(self):
        with patch("scripts.benchmark_tables.evaluate") as run, redirect_stderr(io.StringIO()):
            base = ["--corpus", "chinese", "--cjk-font", "local.ttf"]
            for args in (base, ["--corpus", "chinese", "--ocr-layout", "auto"],
                         [*base, "--ocr-layout", "auto", "--compare-ocr"],
                         [*base, "--ocr-layout", "auto", "--scan-angle", "0"],
                         ["--cjk-font", "font.ttf", "--ocr-layout", "auto"],
                         ["--language", "chi_sim"], ["--tessdata-dir", "my models"]):
                with self.subTest(args=args), self.assertRaises(SystemExit):
                    main(args)
            run.assert_not_called()

    def test_han_labels_and_numbers_have_separate_denominators(self):
        expected = [["名称", "读数 (V)"], ["触点", "4.00"], ["玻璃", "5.00"]]
        stats = score(expected, [{"cells": [{"row": 1, "column": 1}],
                                  "raw_matrix": [expected[0], ["触 点", "4.00"]]}])
        self.assertEqual((stats["han_cells"], stats["han_correct"]), (4, 2))
        self.assertEqual((stats["numeric_cells"], stats["numeric_correct"]), (2, 1))
        self.assertEqual(stats["exact_pages"], 0)

    @unittest.skipUnless(importlib.util.find_spec("PIL") and importlib.util.find_spec("reportlab"),
                         "Optional test fonts missing")
    def test_chinese_benchmark_rejects_an_unsupported_font_before_ocr(self):
        import reportlab
        font = Path(reportlab.__file__).parent / "fonts" / "Vera.ttf"
        with patch("scripts.benchmark_tables.parse_document") as parse, redirect_stderr(io.StringIO()) as stderr:
            self.assertEqual(main(["--corpus", "chinese", "--ocr-layout", "auto", "--cjk-font", str(font)]), 2)
        self.assertIn("Han", stderr.getvalue())
        parse.assert_not_called()

    def test_chinese_benchmark_keeps_font_path_private_and_scores_all_pages(self):
        def sample(label, seed, repetition, *, font):
            self.assertEqual(font, b"test-font-data")
            return b"mock-scan", [["名称", "长度"], ["玻璃", "12.09"]] if label == "units" else [], 200

        def process(document, opts):
            self.assertEqual(document.suffix, ".png")
            self.assertEqual(opts.language, "chi_sim+eng")
            self.assertEqual(opts.tessdata_dir, "private models")
            self.assertEqual(opts.ocr, "always")
            return {"pages": [{"ocr": {"quality": "noisy_or_empty", "table_candidates": []}}], "errors": []}

        with (patch("scripts.chinese_pages.read_font", return_value=b"test-font-data"),
              patch("scripts.chinese_pages.example", side_effect=sample),
              patch("scripts.benchmark_tables.version", return_value="test"),
              patch("scripts.benchmark_tables.parse_document", side_effect=process)):
            report = evaluate(78, 2, ["auto"], "tesseract", corpus="chinese", cjk_font=Path("private.ttf"),
                              tessdata_dir="private models")
        self.assertEqual(report["pages"], 24)
        self.assertNotIn("private.ttf", json.dumps(report))
        self.assertNotIn("private models", json.dumps(report))
        self.assertEqual(len(report["font_sha256"]), 64)
        self.assertEqual(report["language"], "chi_sim+eng")
        self.assertEqual(list(report["totals"]), ["auto"])
        self.assertEqual(report["totals"]["auto"]["numeric_missing"], 2)
        self.assertEqual(report["totals"]["auto"]["han_cells"], 6)

    def test_numbered_sample_is_distinct_from_its_measurements(self):
        gold = [["ID", "Time"], ["A10", "1.7"], ["A11", "2.6"], ["A12", "2.1"]]
        table = {"raw_matrix": [gold[0], gold[1], ["All", "2.6"], [None, "2.1"]],
                 "cells": [{"row": 2, "column": 0, "review_flags": ["check_label_digits"]},
                           {"row": 1, "column": 0, "review_flags": ["low_confidence"]}]}
        result = score(gold, [table])
        self.assertEqual([result[key] for key in ("row_labels", "row_labels_correct", "row_labels_missing",
                                                  "row_labels_wrong", "row_labels_wrong_flagged",
                                                  "row_labels_correct_flagged")], [3, 1, 1, 1, 1, 1])
        self.assertEqual((result["numeric_correct"], result["numeric_cells"]), (3, 3))
        self.assertEqual(score(gold, [])["row_labels_missing"], 3)

    def test_spacing_breakdown_never_relaxes_the_exact_cell_score(self):
        gold = [["ID", "Reading"]] + [[str(i), s] for i, s in enumerate((
            "33.77 V", "4.00 ± 0.1", "42.3 cm", "-17.2", "4.00 ± 0.1",
            "32 mV", "123", "2.4", "3.0", "5.0", "11.0 W"))]
        got = ["33.77V", "4.00±0.1", "42.3\u00a0cm", "17.2", "4.00 + 0.1",
               "32 MV", "1 23", "2. 4", "3", "5.0", ""]
        cells = [{"row": i, "column": 1, "review_flags": ["check_ocr_warning"] if i < 3 else []}
                 for i in range(1, len(gold))]
        candidate = {"raw_matrix": [gold[0], *[[str(i), v] for i, v in enumerate(got)]], "cells": cells}
        first = score(gold, [candidate], include_comparison=False)
        checked = score(gold, [candidate])
        self.assertEqual(checked["numeric_cells"], 11)
        self.assertEqual(checked["numeric_correct"], 1)
        self.assertEqual(checked["numeric_missing"], 1)
        self.assertEqual(checked["numeric_wrong"], 9)
        self.assertEqual(checked["numeric_spacing_only"], 3)
        self.assertEqual(checked["numeric_spacing_only_flagged"], 2)
        self.assertEqual(first["numeric_spacing_only_flagged"], 0)
        self.assertEqual(first["numeric_wrong_flagged"], 0)
        self.assertEqual(first["exact_pages"], 0)

    def test_mixed_pdf_requires_ocr_layout_but_preserves_the_text_layer(self):
        with patch("scripts.benchmark_tables.evaluate") as run, redirect_stderr(io.StringIO()):
            for args in ([], ["--ocr-layout", "auto", "--scan-angle", "0"]):
                with self.assertRaises(SystemExit):
                    main(["--corpus", "mixed", *args])
            run.assert_not_called()

    @unittest.skipUnless(all(importlib.util.find_spec(name) for name in
                             ("reportlab", "pdfplumber", "PIL", "pypdfium2")), "Optional OCR dependencies missing")
    def test_mixed_pdf_scores_automatic_skips_as_missing(self):
        from litsearch.document_parse import parse_document

        def skipped(source, opts):
            self.assertEqual((opts.ocr, source.suffix), ("auto", ".pdf"))
            self.assertIsNotNone(opts.ocr_check_dpi)
            return parse_document(source)

        with (patch("scripts.benchmark_tables.parse_document", side_effect=skipped),
              patch("scripts.benchmark_tables.TABLES", ("signed",)),
              patch("scripts.benchmark_tables.CONTROLS", ("body",))):
            report = evaluate(1602, 1, ["auto"], "tesseract", corpus="mixed", compare_ocr=True)
        self.assertEqual(report["pages"], 2)
        self.assertEqual(report["totals"]["native"]["detected_pages"], 0)
        for key in ("auto", "auto_checked"):
            counts = report["totals"][key]
            self.assertEqual(counts["skipped_pages"], 2)
            self.assertGreater(counts["numeric_cells"], 0)
            self.assertEqual(counts["numeric_missing"], counts["numeric_cells"])

    def test_simulated_scan_requires_one_pass_ocr_and_a_bounded_angle(self):
        with patch("scripts.benchmark_tables.evaluate") as run, redirect_stderr(io.StringIO()):
            for argv in ([], ["--ocr-layout", "auto", "--compare-ocr"]):
                with self.assertRaises(SystemExit):
                    main(["--scan-angle", "0.5", *argv])
            for angle in ("-1", "NaN", "inf", "3.6"):
                with self.assertRaises(SystemExit):
                    main(["--scan-angle", angle, "--ocr-layout", "auto"])
            run.assert_not_called()

    @unittest.skipUnless(all(importlib.util.find_spec(name) for name in
                             ("reportlab", "pdfplumber", "PIL", "pypdfium2")), "Optional OCR dependencies missing")
    def test_scan_trial_uses_only_image_bytes_and_reports_the_actual_angle(self):
        from scripts import two_column_pages

        scans = []

        def check_scan(document, opts):
            self.assertEqual(document.suffix, ".png")
            self.assertTrue(document.raw.startswith(b"\x89PNG"))
            self.assertEqual(opts.ocr, "always")
            scans.append(document.raw)
            return {"pages": [{"ocr": {"quality": "noisy_or_empty", "table_candidates": []},
                               "native": None}], "tables": [], "errors": []}

        with patch("scripts.benchmark_tables.parse_document", side_effect=check_scan), \
                patch.object(two_column_pages, "TABLES", ("wrap",)), \
                patch.object(two_column_pages, "CONTROLS", ()):
            reports = [evaluate(975522, 1, ["auto"], "tesseract", corpus="two-column", scan_angle=angle)
                       for angle in (.5, .5, 0)]
        self.assertEqual(reports[0], reports[1])
        self.assertEqual(scans[0], scans[1])
        self.assertNotEqual(scans[0], scans[2])
        self.assertNotEqual(reports[0]["corpus_sha256"], reports[2]["corpus_sha256"])
        self.assertEqual(abs(reports[0]["cases"][0]["rotation_degrees_ccw"]), .5)
        self.assertEqual(reports[2]["cases"][0]["rotation_degrees_ccw"], 0)
        self.assertNotIn("native", reports[0]["totals"])
        self.assertEqual(reports[0]["totals"]["auto"]["noisy_pages"], 1)

    def test_correct_shape_cannot_hide_wrong_values_or_competing_tables(self):
        gold = [["A", "B"], ["North", "17"]]
        grid = {"raw_matrix": [["A", "B"], ["North", "71"]],
                "cells": [{"row": 1, "column": 1}]}
        scored = score(gold, [grid])
        self.assertEqual(scored["dimensions_ok"], 1)
        self.assertEqual(scored["exact_pages"], 0)
        self.assertEqual(scored["numeric_wrong"], 1)
        self.assertEqual(score(gold, [grid, grid])["dimensions_ok"], 0)
        self.assertEqual(score(gold, [dict(grid, raw_matrix=[["A"], ["N", "17"]])])["dimensions_ok"], 0)

    @unittest.skipUnless(importlib.util.find_spec("reportlab") and importlib.util.find_spec("pdfplumber"),
                         "Optional PDF test dependencies missing")
    def test_two_column_corpus_does_not_replace_original_samples(self):
        with patch("subprocess.Popen", side_effect=AssertionError()), \
                patch("socket.create_connection", side_effect=AssertionError()):
            report = evaluate(390831, 1, [], "tesseract", corpus="two-column")
            self.assertEqual(report["pages"], 12)
            self.assertEqual(report["corpus"], "two-column")
            stats = report["totals"]["native"]
            self.assertEqual((stats["positive_pages"], stats["negative_pages"]), (6, 6))
            self.assertEqual(stats["numeric_cells"], 82)
            self.assertLessEqual(stats["exact_pages"], stats["dimensions_ok"])
            self.assertEqual(stats["numeric_correct"], stats["numeric_cells"])
            self.assertEqual((stats["exact_pages"], stats["false_positive_pages"]), (6, 0))

    @unittest.skipUnless(importlib.util.find_spec("reportlab") and importlib.util.find_spec("pdfplumber"),
                         "Optional PDF test dependencies missing")
    def test_two_column_native_preserves_words_characters_and_wrapped_labels(self):
        from litsearch.document_parse import DocumentBytes, parse_document
        from scripts.two_column_pages import example

        examples = (("catalog_wrap", 390831, 0), ("rowlines", 390831, 0),
                    ("catalog", 728519, 7), ("catalog_wrap", 728519, 19))
        for layout, seed, repeat in examples:
            with self.subTest(layout=layout, seed=seed, repeat=repeat):
                pdf, expected, _ = example(layout, seed, repeat)
                report = parse_document(DocumentBytes(pdf, ".pdf", keep_pdf_characters=False))
                table, = [t for t in report["tables"] if t["cells"]]
                self.assertEqual(table["raw_matrix"], expected)
                self.assertEqual(table["status"], "extracted_pending_review")
                self.assertIsNone(report["human_review"])
                seen = set()
                for cell in table["cells"]:
                    chars = cell["raw_characters"]
                    self.assertTrue(chars)
                    self.assertFalse(seen.intersection(map(id, chars)))
                    seen.update(map(id, chars))
                    text = "".join(c["text"] for c in chars)
                    self.assertEqual("".join(text.split()), "".join(cell["raw_text"].split()))
                    if not cell["column"] and "\n" in cell["raw_text"]:
                        self.assertIn("check_wrapped_label", cell["review_flags"])

    def test_comparison_reports_extra_work_and_mistakes_without_changing_values(self):
        gold = [["Name", "Time", "Size"], ["Red", "1.5", "3"]]
        candidate = {"raw_matrix": [gold[0], ["Red", "15", "3"]], "method": "ocr_test", "cells": [
            {"row": 1, "column": 1, "review_flags": ["check_ocr_difference"]},
            {"row": 1, "column": 2, "review_flags": ["check_ocr_alignment"]},
        ]}
        page = {"native": {"text": "title"}, "errors": [], "ocr_check": {"compared_cells": 1},
                "ocr": {"quality": "confidence_only_not_validated", "table_candidates": [candidate]}}
        with (patch("scripts.benchmark_tables.example", return_value=(b"mock", gold, 300)),
              patch("scripts.benchmark_tables.version", return_value="test"),
              patch("scripts.benchmark_tables.parse_document", return_value={
                  "pages": [page], "tables": [candidate]}) as parse):
            result = evaluate(42, 1, ["auto"], "tesseract", compare_ocr=True)
            self.assertEqual(parse.call_args.args[1].ocr_check_dpi, 400)
            first = result["totals"]["auto"]
            checked = result["totals"]["auto_checked"]
            self.assertEqual(first["numeric_wrong"], checked["numeric_wrong"])
            self.assertEqual(first["numeric_wrong_flagged"], 0)
            self.assertEqual(checked["numeric_wrong_flagged"], 12)
            self.assertEqual(checked["numeric_correct_flagged"], 12)
            self.assertEqual(result["cases"][0]["check_dpi"], 400)
            del page["ocr_check"]
            with self.assertRaisesRegex(RuntimeError, "comparison"):
                evaluate(42, 1, ["auto"], "tesseract", compare_ocr=True)

    def test_comparison_requires_ocr_layout(self):
        with patch("scripts.benchmark_tables.evaluate") as run, redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit):
                main(["--compare-ocr"])
            run.assert_not_called()

    def test_same_numbers_in_the_wrong_cells_are_wrong_and_gaps_are_counted(self):
        gold = [["Item", "Power", "Length"], ["A", "+0.40", "12"], ["B", "3", ""]]
        table = {"raw_matrix": [["Item", "Power", "Length"], ["A", "12", "+0.40"], ["B", None, "0"]],
                 "cells": [{"row": 1, "column": 1, "review_flags": ["low_confidence"]}]}
        stats = score(gold, [table])
        self.assertEqual(stats["numeric_cells"], 3)
        self.assertEqual(stats["numeric_wrong"], 2)
        self.assertEqual(stats["numeric_wrong_flagged"], 1)
        self.assertEqual(stats["numeric_missing"], 1)
        self.assertEqual(stats["numeric_correct"], 0)
        self.assertEqual(stats["extra_filled_cells"], 1)
        self.assertEqual(score([], [table])["false_positive_pages"], 1)
        self.assertEqual(score([], [{"cells": [], "raw_matrix": []}])["false_positive_pages"], 0)

    def test_existing_report_is_rejected_before_evaluation(self):
        with tempfile.TemporaryDirectory() as folder, patch("scripts.benchmark_tables.evaluate") as run:
            path = Path(folder) / "report.json"
            path.write_bytes(b"previous")
            with self.assertRaises(SystemExit), redirect_stderr(io.StringIO()):
                main(["--output", str(path)])
            run.assert_not_called()
            self.assertEqual(path.read_bytes(), b"previous")

    @unittest.skipUnless(importlib.util.find_spec("reportlab") and importlib.util.find_spec("pdfplumber"),
                         "Optional PDF test dependencies missing")
    def test_generated_default_set_and_counts_are_reproducible_without_network_or_ocr(self):
        with tempfile.TemporaryDirectory() as folder, patch("subprocess.Popen", side_effect=AssertionError()), \
                patch("socket.create_connection", side_effect=AssertionError()), redirect_stdout(io.StringIO()):
            reports = []
            for i in range(2):
                path = Path(folder) / f"run-{i}.json"
                self.assertEqual(main(["--output", str(path)]), 0)
                reports.append(json.loads(path.read_bytes()))
        self.assertEqual(*reports)
        stats = reports[0]["totals"]["native"]
        self.assertEqual((stats["positive_pages"], stats["negative_pages"]), (8, 4))
        self.assertEqual(stats["false_positive_pages"], 0)
        self.assertEqual(stats["numeric_cells"],
                         stats["numeric_correct"] + stats["numeric_missing"] + stats["numeric_wrong"])
