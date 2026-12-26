"""Selection provenance, crop boundaries, and one-page table reviews."""
from __future__ import annotations

import base64
import hashlib
import importlib.util
import io
import json
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from litsearch import document_parse as dp
from litsearch.table_area import AreaError, area_edges, area_from_drag, area_pixels
from tests.test_table_viewer import payload


class SelectionTests(unittest.TestCase):
    def test_cut_warning_still_points_to_second_pass_readings(self):
        from litsearch.library_actions import _table_message

        report = {"errors": [], "selection": {"possible_cuts": ["bottom"]},
                  "pages": [{"ocr_check": {"unmatched_check_cells": 15}}]}
        summary = {"tables_with_cells": 0}
        message, caution = _table_message(report, summary, "1")
        self.assertTrue(caution)
        for phrase in ("选框边缘", "截断", "复查未对齐", "15 格"):
            self.assertIn(phrase, message)
        report["pages"][0].clear()
        message, caution = _table_message(report, summary, "1")
        self.assertTrue(caution)
        self.assertIn("截断", message)
        self.assertNotIn("复查未对齐", message)

    def test_desktop_can_deskew_the_second_pass_without_changing_the_selected_area(self):
        from litsearch.library_actions import TableSelection, review_table

        with tempfile.TemporaryDirectory() as tmp, patch("litsearch.library_actions._export_review") as export:
            for ext in (".pdf", ".png"):
                path = Path(tmp) / ("page" + ext)
                path.write_bytes(b"preview")
                for repeat, deskew in ((False, False), (True, False), (True, True)):
                    with self.subTest(ext=ext, repeat=repeat, deskew=deskew):
                        chosen = TableSelection(1, "f" * 64, "4,8,49,91", repeat=repeat, deskew=deskew)
                        review_table(str(path), "1", tmp, mode="area", selection=chosen)
                        options = export.call_args.args[1]
                        self.assertEqual((options.pages, options.table_area, options.source_sha256),
                                         ("1", chosen.area, chosen.sha256))
                        self.assertEqual((options.ocr, options.ocr_layout, options.dpi), ("auto", "column", 290))
                        self.assertEqual(options.ocr_check_layout, "auto" if repeat else None)
                        self.assertEqual(options.ocr_check_dpi, 210 if repeat and ext == ".pdf" else None)
                        self.assertIs(options.ocr_check_deskew, deskew)
                export.reset_mock()
                with self.assertRaisesRegex(ValueError, "复查"):
                    review_table(str(path), "1", tmp, mode="area",
                                 selection=TableSelection(1, "f" * 64, "4,8,49,91", deskew=True))
                export.assert_not_called()

    def test_coordinates_are_relative_to_the_displayed_page(self):
        spec = area_from_drag((957, 723), (88, 50), (1200, 800))
        self.assertEqual(area_pixels(spec, (1200, 800)), (88, 50, 957, 723))
        self.assertEqual(area_pixels(spec, (2400, 1600)), (176, 100, 1914, 1446))
        self.assertEqual(area_edges(area_from_drag((-40, 900), (500, 35), (1000, 700))),
                         (0, 500, 5000, 10000))
        with self.assertRaises(AreaError):
            area_pixels("1,2,1.01,3", (150, 150))

    def test_invalid_or_ambiguous_ranges_never_fall_back_to_a_whole_page(self):
        for value in ("", True, [1, 2, 3, 4], "4,5,0,8", "1,2,3", "1,2,3,101", "0,2,5,2",
                      "-1,2,3,4", "1,2,3.141,9", "nan,0,8,9", "2e5,2,3,4", "1,2,3,4,5"):
            with self.subTest(value=value), self.assertRaises(dp.ParseError):
                dp.Options(pages="1", table_area=value).validate()
        for options in ({}, {"pages": "2-3"}, {"pages": "0"}, {"pages": "1,3"},
                        {"pages": "1", "ocr": "always", "ocr_check_side": "left"},
                        {"pages": "1", "ocr": "always", "ocr_check_dpi": 300, "ocr_check_region": True}):
            with self.subTest(options=options), self.assertRaises(dp.ParseError):
                dp.Options(table_area="3,1,47,95", **options).validate()
        with self.assertRaisesRegex(dp.ParseError, "PDF or image"):
            dp.parse_document(dp.DocumentBytes(b"<p>Hello</p>", ".html"),
                              dp.Options(pages="1", table_area="0,0,50,90"))

    def test_reject_changed_input_before_opening_a_parser(self):
        with self.assertRaises(dp.ParseError):
            dp.Options(source_sha256="*").validate()
        with self.assertRaisesRegex(dp.ParseError, "Source changed"):
            dp.parse_document(dp.DocumentBytes(b"changed", ".pdf"),
                              dp.Options(pages="1", table_area="5,5,80,90", source_sha256="a" * 64))


def sample_pdf():
    from reportlab.pdfgen import canvas

    data = io.BytesIO()
    document = canvas.Canvas(data, pagesize=(600, 300))
    document.drawString(30, 269, "First page not selected.")
    document.showPage()
    grid = [["Item", "Time (s)", "Voltage (V)"], ["A", "1.80", "-5.56"],
            ["B", "2.65", "6.00"], ["C", "3.12", "7.04"], ["D", "4.21", "8.05"]]
    document.setFont("Helvetica-Bold", 11)
    document.drawString(320, 266, "Table 2. Calibration")
    for i, row in enumerate(grid):
        document.setFont("Helvetica" if i else "Helvetica-Bold", 10)
        y = 236 - 29 * i
        document.drawString(20, y, "Other column contains an unrelated sentence.")
        for x, value in zip((320, 406, 495), row):
            document.drawString(x, y, value)
    document.showPage()
    document.save()
    return data.getvalue(), grid


@unittest.skipUnless(all(importlib.util.find_spec(m) for m in
                         ("reportlab", "pdfplumber", "pypdfium2", "PIL", "openpyxl")), "parsing dependencies")
class AreaDocumentTests(unittest.TestCase):
    def test_deskew_request_still_uses_a_selected_text_table_without_ocr(self):
        raw, _ = sample_pdf()
        source = dp.DocumentBytes(raw, ".pdf")
        with patch.object(dp, "_ocr_pdf", side_effect=AssertionError("unexpected OCR")):
            doc = dp.parse_document(source, dp.Options(
                table_area="50,4,98,71", pages="2", ocr="auto", ocr_layout="column", dpi=290,
                ocr_check_layout="auto", ocr_check_dpi=210, ocr_check_deskew=True))
        table, = doc["tables"]
        self.assertTrue(table["cells"])
        self.assertTrue(table["method"].startswith("pdfplumber_"))
        self.assertFalse(doc["pages"][0].get("ocr_check"))
        self.assertIsNone(doc["human_review"])

    def test_desktop_selection_is_bound_to_the_page_and_exact_file_previewed(self):
        from litsearch.library_actions import TableSelection, preview_table, review_table

        raw, _ = sample_pdf()
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "preview.pdf"
            path.write_bytes(raw)
            preview = preview_table(str(path), "02", tmp)
            selection = TableSelection(2, preview.sha256, "50,4,98,71")
            self.assertEqual(list(Path(tmp).iterdir()), [path])
            with self.assertRaisesRegex(ValueError, "重新框选"):
                review_table(str(path), "1", tmp, mode="area", selection=selection)
            with self.assertRaisesRegex(ValueError, "重新框选"):
                review_table(str(path), "2", tmp, mode="area")
            path.write_bytes(raw + b"\n")
            with self.assertRaisesRegex(ValueError, "文件内容已变"):
                review_table(str(path), "2", tmp, mode="area", selection=selection)
            self.assertEqual(list(Path(tmp).iterdir()), [path])

    def test_page_preview_is_bounded_and_uses_selected_source_and_page(self):
        from PIL import Image

        raw, _ = sample_pdf()
        source = dp.DocumentBytes(raw, ".pdf")
        preview = dp.preview_page(source, 2)
        self.assertEqual(preview.page, 2)
        self.assertEqual(preview.sha256, hashlib.sha256(raw).hexdigest())
        w, h = preview.size
        self.assertEqual(w, h * 2)
        self.assertLessEqual(w, 1800)
        self.assertEqual(len(preview.rgb), w * h * 3)
        self.assertNotEqual(min(preview.rgb), 255)
        with self.assertRaisesRegex(dp.ParseError, "page range"):
            dp.preview_page(source, 3)
        with io.BytesIO() as buf, Image.new("RGBA", (2400, 120), (255, 0, 0, 0)) as image:
            image.save(buf, "PNG")
            preview = dp.preview_page(dp.DocumentBytes(buf.getvalue(), ".png"), 1)
            self.assertEqual(preview.size, (1800, 90))
            self.assertEqual(min(preview.rgb), 255)

    def test_selected_native_cells_keep_original_coordinates_and_pending_status(self):
        raw, grid = sample_pdf()
        preview = io.BytesIO()
        with patch.object(dp, "_ocr_pdf", side_effect=AssertionError("unexpected OCR")) as ocr:
            obj = dp.parse_document(dp.DocumentBytes(raw, ".pdf"),
                                    dp.Options(table_area="50,4,98,71", pages="2", ocr="auto"), html_review=preview)
            ocr.assert_not_called()
        table, = obj["tables"]
        page, = obj["pages"]
        self.assertEqual(obj["selection"]["bbox"], [50, 4, 98, 71])
        self.assertEqual(page["page"], 2)
        self.assertEqual(obj["total_pages"], 2)
        self.assertEqual(table["raw_matrix"], grid)
        self.assertEqual(table["source_sha256"], hashlib.sha256(raw).hexdigest())
        self.assertNotIn("Other column", json.dumps(obj))
        self.assertNotIn("First page", json.dumps(obj))
        self.assertTrue(all(c["bbox"][0] >= 300 for c in table["cells"]))
        self.assertTrue(all(c["x0"] >= 300 for c in page["native"]["characters"]))
        self.assertEqual(table["cells"][0]["status"], "unresolved")
        self.assertIn("check_selected_area", table["cells"][0]["review_flags"])
        self.assertIsNone(obj["human_review"])
        self.assertEqual((obj["ai_status"], obj["science_approval"]), ("pending", "none"))
        html = payload(preview.getvalue())
        self.assertIn("仅识别第 2 页框选区域", html["selection"])
        self.assertTrue(html["groups"][0].get("png"))

    def test_native_word_cut_is_refused_before_ocr_and_before_output(self):
        raw, _ = sample_pdf()
        with tempfile.TemporaryDirectory() as tmp:
            src, out = Path(tmp) / "sample.pdf", Path(tmp) / "report"
            src.write_bytes(raw)
            with self.assertRaisesRegex(dp.ParseError, "cuts through PDF text"):
                dp.export_document(src, dp.Options(table_area="50,4,84,71", pages="2", ocr="always"), out)
            self.assertFalse(out.exists())
            self.assertEqual(src.read_bytes(), raw)

    def test_cli_records_selection_in_every_report(self):
        from openpyxl import load_workbook

        raw, _ = sample_pdf()
        with tempfile.TemporaryDirectory() as tmp:
            src, out = Path(tmp) / "source.pdf", Path(tmp) / "output"
            src.write_bytes(raw)
            errors = io.StringIO()
            with redirect_stderr(errors), redirect_stdout(io.StringIO()):
                result = dp.main([str(src), "--out-dir", str(out), "--pages", "2", "--table-area",
                                  "49,2,98,74", "--source-sha256", hashlib.sha256(raw).hexdigest().upper(),
                                  "--review-xlsx", "--review-html"])
            self.assertEqual(result, 0, errors.getvalue())
            self.assertEqual(json.loads((out / "document.json").read_bytes())["selection"]["page"], 2)
            self.assertIn("框选", payload((out / "table_review.html").read_bytes())["selection"])
            book = load_workbook(out / "table_review.xlsx", read_only=True)
            try:
                self.assertIn("框选区域", book["来源与说明"]["B2"].value)
            finally:
                book.close()

    def test_review_padding_never_samples_the_excluded_column(self):
        from PIL import Image
        from litsearch.table_viewer import _clip

        group = {"units": [200, 100], "native": False, "cells": [{"source_box": [100, 25, 140, 55]}]}
        with Image.new("RGB", (200, 100), "white") as im:
            im.paste((255, 0, 0), (0, 0, 100, 100))
            _clip(group, im, None, 20000, area="50,0,100,100")
        with Image.open(io.BytesIO(base64.b64decode(group["png"]))) as cropped:
            self.assertEqual(cropped.getextrema(), ((255, 255),) * 3)
        self.assertEqual(group["cells"][0]["box"][0], 0)

    def test_ink_on_a_new_edge_is_visible_in_both_readings_and_reviews(self):
        from PIL import Image
        from litsearch.document_review import _page_overview
        from litsearch.table_area import ink_at_edges

        def read(image, number, opts, deadline, mapper=None):
            self.assertEqual(image.size, (160, 60))
            return dict(engine="test", table_candidates=[], quality="confidence_only_not_validated",
                        table_detection={}, image_size_pixels=list(image.size), words=[])

        with io.BytesIO() as src, Image.new("RGBA", (200, 100), (0, 0, 0, 0)) as im:
            self.assertEqual(ink_at_edges(im, (5, 10, 205, 110), (230, 120)), [])
            im.paste((0, 0, 0, 255), (175, 50, 190, 52))
            im.paste((0, 0, 0, 255), (32, 75, 34, 86))
            im.save(src, "PNG")
            preview = io.BytesIO()
            with patch.object(dp, "_ocr_image", side_effect=read):
                obj = dp.parse_document(dp.DocumentBytes(src.getvalue(), ".png"), dp.Options(
                    ocr="auto", pages="1", table_area="10,20,90,80", ocr_check_layout="column"),
                    html_review=preview)
        self.assertEqual(obj["status"], "partial")
        self.assertEqual(obj["selection"]["possible_cuts"], ["bottom", "right"])
        page = obj["pages"][0]
        self.assertEqual(page["ocr"]["region"], page["ocr_check"]["region"])
        self.assertEqual(page["ocr"]["region"]["origin_pixels"], [20, 20])
        self.assertIn("右、下", payload(preview.getvalue())["selection"])
        self.assertIn("选框边缘", next(_page_overview(obj))[1])

    def test_crop_does_not_bypass_full_image_pixel_limit(self):
        from PIL import Image

        with io.BytesIO() as src, Image.new("RGB", (400, 200), "white") as im:
            im.save(src, "PNG")
            with patch.object(dp, "_ocr_image") as engine:
                obj = dp.parse_document(dp.DocumentBytes(src.getvalue(), ".png"), dp.Options(
                    ocr="auto", max_pixels=70000, pages="1", table_area="10,10,50,80"))
                engine.assert_not_called()
        self.assertIn("max_pixels", str(obj["errors"]))
