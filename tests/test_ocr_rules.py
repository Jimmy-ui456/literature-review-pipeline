"""Synthetic word boxes and grayscale rules. No PDF text or OCR engine required."""
from __future__ import annotations

import copy
import importlib.util
import math
import unittest
from collections import Counter
from unittest.mock import Mock, patch

from litsearch.document_parse import Options, ParseError, _ocr_pdf, _ocr_rows
from litsearch.document_review import _review_rows, _unmatched_rows
from litsearch.ocr_rules import ruled_candidates
from tests.test_ocr_layout import words_for


def sample(*, segmented=True, x=30, label="Table 12", bottom=True, row_rules=False, first_rule=True):
    image = Mock(width=790, height=258)
    raster = bytearray([255]) * (image.width * image.height)

    def rule(y, start=0, stop=340):
        for b in range(y, y+2):
            a = b * image.width + x
            raster[a + start:a + stop] = bytes(stop - start)

    def line(y, *values):
        return words_for([values], top=y, xs=(x+8, x+100, x+248), split=True)

    words = line(10, label) + line(27, "Summary of the measurements")
    rule(45)
    words += line(53, "Item", "Size", "Zone")
    if segmented:
        words += line(70, "", "(mm)", "(cm)")
        for start, stop in ((6, 87), (99, 235), (247, 333)):
            rule(87, start, stop)
    else:
        rule(75)
    for r, name in enumerate(("Blue", "Gray", "Rose", "Jade")):
        y = 97 + 38*r
        if segmented:
            words += line(y, name, f"+{r}.17", f"{r}.01") + line(y+16, "(old)")
            if (first_rule and r == 0) or (row_rules and r < 3):
                rule(y+30)
        else:
            words += line(y, name, "Comparison method", "North")
            words += words_for([["matte"]], top=y+16, xs=(x+15,))
    if bottom:
        rule(245)
    # Right or left column has independent line breaks and unrelated content.
    other = 410 if x < 354 else 30
    words += words_for([["This is ordinary running text about the apparatus."]] * 10, xs=(other,))
    image.convert.return_value.tobytes.return_value = bytes(raster)
    return words, image


def sloping_sample(degrees, *, left=30, first_rule=True):
    """Render only the strokes. Token boxes are in the tilted page's coordinates."""
    from PIL import Image
    words, mock = sample(x=left, first_rule=first_rule)
    image = Image.frombytes("L", (mock.width, mock.height), mock.convert.return_value.tobytes.return_value)
    for y in ((45, 87, 127, 245) if first_rule else (45, 87, 245)):
        words.append({"raw_text": " ", "bbox_pixels": [left, y, left + 340, y + 2],
                      "line": [1, 3, 1, y], "confidence": 95})
    a = math.radians(degrees)
    cx, cy = image.width / 2, image.height / 2
    for w in words:
        x0, y0, x1, y1 = w["bbox_pixels"]
        corners = [(x - cx, y - cy) for x in (x0, x1) for y in (y0, y1)]
        xs = [cx + x * math.cos(a) - y * math.sin(a) for x, y in corners]
        ys = [cy + y * math.cos(a) + x * math.sin(a) for x, y in corners]
        w["bbox_pixels"] = [round(min(xs)), round(min(ys)), round(max(xs)), round(max(ys))]
    return words, image.rotate(-degrees, resample=Image.Resampling.BILINEAR, fillcolor=255)


@unittest.skipUnless(importlib.util.find_spec("PIL"), "Pillow not installed")
class UnassignedInkTests(unittest.TestCase):
    def test_short_unit_requires_a_printed_unit_and_repeated_aligned_ink(self):
        from PIL import Image, ImageDraw
        rows = [["Name", "Power (W)", "Value"], ["A", "21.1 W", "7.9"],
                ["B", "14.2", "5.6"], ["C", "15.3", "7.2"], ["D", "17.1", "8.2"]]
        for kind in ("unit", "blank", "single", "rule", "header", "other"):
            values = copy.deepcopy(rows)
            if kind == "header":
                values[0][1] = "Power"
            if kind == "other":
                values[1][1] = "21.1 V"
            with self.subTest(kind=kind), Image.new("L", (390, 145), 255) as image:
                pen = ImageDraw.Draw(image)
                for row in (2, 3, 4):
                    y = 10 + 25 * row
                    if kind == "rule":
                        pen.line((191, y, 191, y+9), fill=0, width=2)
                    elif kind != "blank" and (kind != "single" or row == 3):
                        pen.line([(190, y), (191, y+8), (193, y+5), (194, y+8), (195, y)], fill=0)
                diag = {}
                grid, = _ocr_rows(words_for(values), 1, diagnostics=diag, image=image)
                flagged = [c["row"] for c in grid["cells"] if "check_reading_tail" in c["review_flags"]]
                self.assertEqual(grid["raw_matrix"], values)
                self.assertEqual(flagged, [2, 3, 4] if kind == "unit" else [])
                if kind == "unit":
                    for gap in diag["unassigned_ink"]:
                        self.assertEqual(gap["bbox"][::2], [190, 196])

    def test_extra_visible_row_is_flagged_without_inventing_a_placeholder_or_a_reading(self):
        from PIL import Image, ImageDraw
        from litsearch.table_viewer import _gap_boxes
        from tests.test_ocr_layout import TABLE

        words = words_for([*TABLE[:2], [], *TABLE[2:]])
        for kind in ("space", "rule", "isolated", "readings"):
            with self.subTest(kind=kind), Image.new("L", (390, 166), 255) as image:
                draw = ImageDraw.Draw(image)
                if kind == "rule":
                    draw.line((4, 65, 369, 65), fill=0, width=3)
                if kind in ("isolated", "readings"):
                    for x in ((10, 160, 310) if kind == "readings" else (160,)):
                        for offset in (0, 6, 12):
                            draw.rectangle((x + offset, 60, x + offset + 3, 69), outline=0)
                diag = {}
                grid, = _ocr_rows(words, 1, diagnostics=diag, image=image)
                self.assertEqual(grid["raw_matrix"], TABLE)
                flagged = {c["row"] for c in grid["cells"] if "check_row_gap" in c["review_flags"]}
                if kind != "readings":
                    self.assertNotIn("unassigned_rows", diag)
                    self.assertFalse(flagged)
                    continue
                self.assertEqual(flagged, {2, 3, 4})
                gap, = diag["unassigned_rows"]
                self.assertEqual((gap["before_row"], gap["support_columns"]), (2, [0, 1, 2]))
                self.assertEqual(_gap_boxes({"table_detection": diag})[0], [gap["bbox"]])
                self.assertIn("漏行", next(r[6] for r in _review_rows({"tables": [grid]}) if r[5] == "Blue"))

    def test_marks_under_a_long_heading_point_only_to_the_shortened_readings(self):
        from PIL import Image, ImageDraw
        from tests.test_ocr_layout import TABLE

        data = copy.deepcopy(TABLE)
        data[0][1] = "Observed span (s)"
        words = words_for(data)
        with Image.new("L", (390, 155), 254) as image:
            draw = ImageDraw.Draw(image)
            for row in (1, 2, 4):
                y = 10 + row * 25
                for x in (188, 197, 206):
                    draw.rectangle((x, y, x + 5, y + 8), outline=0)
                diag = {}
                table, = _ocr_rows(words, 1, image=image, diagnostics=diag)
                if row != 4:
                    self.assertNotIn("unassigned_ink", diag)
        self.assertEqual(table["raw_matrix"], data)
        self.assertEqual([(c["row"], c["column"]) for c in table["cells"]
                          if "check_reading_tail" in c["review_flags"]], [(1, 1), (2, 1), (4, 1)])
        self.assertEqual([r["support_rows"] for r in diag["unassigned_ink"]], [[1], [2], [4]])
        self.assertTrue(all(r["bbox"][2] < 310 and r["before_column"] == 2 and r["after_reading"]
                            for r in diag["unassigned_ink"]))
        self.assertIn("误差", next(r[6] for r in _review_rows({"tables": [table]}) if r[5] == "0.3"))

    def test_nearby_ocr_text_is_not_evidence_of_an_unread_column(self):
        from litsearch.ocr_layout import Span
        from litsearch.ocr_rules import unassigned_gaps
        from tests.test_ocr_layout import TABLE
        words = words_for(TABLE, xs=(95, 240, 385))
        spans = [[Span.from_words([w]) for w in words if w["line"][-1] == i] for i in range(1, 6)]
        neighbours = words_for([["Left"]] * 5, xs=(24,))
        image = self.edge_scan("left")
        self.assertTrue(unassigned_gaps(image, spans, page_words=words))
        self.assertEqual(unassigned_gaps(image, spans, page_words=words + neighbours), [])

    def test_leading_decimal_fraction_needs_local_ink_before_warning(self):
        from PIL import Image, ImageDraw
        from tests.test_ocr_layout import TABLE
        data = copy.deepcopy(TABLE)
        data[1][1] = data[2][1] = data[3][1] = ".95"
        image = Image.new("L", (420, 160), 255)
        pen = ImageDraw.Draw(image)
        pen.rectangle((152, 35, 157, 44), outline=0)
        pen.line((155, 60, 155, 69), fill=0)
        for source, expected in ((image, {1}), (None, set())):
            table, = _ocr_rows(words_for(data), 1, image=source)
            self.assertEqual(table["raw_matrix"], data)
            marked = {c["row"] for c in table["cells"] if "check_leading_ink" in c["review_flags"]}
            self.assertEqual(marked, expected)

    @staticmethod
    def edge_scan(side, *, count=4, drift=0, marks="text"):
        from PIL import Image, ImageDraw
        image = Image.new("L", (565, 150), 255)
        pen = ImageDraw.Draw(image)
        for i in range(count):
            y = 35 + 25 * i
            start = (24 if side == "left" else 462) + i * drift
            if marks == "text":
                for x in (start, start + 9, start + 19):
                    pen.rectangle((x, y, x + 5, y + 8), outline=0)
            elif marks == "rule":
                pen.line((start, y, start + 40, y), fill=0, width=3)
        return image

    def test_omitted_outer_columns_keep_readings_and_warn_about_column_positions(self):
        from tests.test_ocr_layout import TABLE
        for edge, pos in (("left", 0), ("right", 3)):
            with self.subTest(edge=edge):
                diag = {}
                words = words_for(TABLE, xs=(95, 240, 385))
                original = copy.deepcopy(words)
                table, = _ocr_rows(words, 1, image=self.edge_scan(edge), diagnostics=diag)
                self.assertEqual(words, original)
                self.assertEqual(table["raw_matrix"], TABLE)
                region, = diag["unassigned_ink"]
                self.assertEqual((region["edge"], region["before_column"]), (edge, pos))
                self.assertEqual(region["support_rows"], [1, 2, 3, 4])
                x, _, r, _ = region["bbox"]
                self.assertTrue(r < 95 if pos == 0 else x > 439)
                for c in table["cells"]:
                    self.assertNotIn("check_unassigned_ink", c["review_flags"])
                    self.assertEqual("check_" + edge + "_edge" in c["review_flags"],
                                     pos == 0 or c["column"] == 2)

    def test_irregular_or_sparse_margin_marks_are_not_table_columns(self):
        from tests.test_ocr_layout import TABLE
        for opts in ({"count": 2}, {"drift": 12}, {"marks": "rule"}):
            with self.subTest(options=opts):
                diag = {}
                _ocr_rows(words_for(TABLE, xs=(95, 240, 385)), 1,
                          image=self.edge_scan("left", **opts), diagnostics=diag)
                self.assertNotIn("unassigned_ink", diag)

    @staticmethod
    def scan(kind, repetitions=4):
        from PIL import Image, ImageDraw
        image = Image.new("L", (380, 150), 255)
        draw = ImageDraw.Draw(image)
        for i in range(repetitions):
            y = 35 + 25 * i
            if kind == "text":
                for x in (85, 94, 106):
                    draw.rectangle((x, y, x + 5, y + 8), outline=0)
            elif kind == "shading":
                draw.rectangle((65, y, 140, y + 9), fill=120)
            elif kind == "lines":
                draw.line((60, y + 5, 148, y + 5), fill=0, width=1)
        if kind == "lines":
            draw.line((97, 0, 97, 149), fill=0, width=2)
        return image

    def test_repeated_ink_warns_about_missing_information_without_shifting_or_inventing_cells(self):
        from tests.test_ocr_layout import TABLE
        words = words_for(TABLE)
        diag = {}
        table, = _ocr_rows(words, 1, image=self.scan("text"), diagnostics=diag)
        self.assertEqual(table["raw_matrix"], TABLE)
        self.assertEqual(table["status"], "unresolved")
        self.assertEqual(diag["unassigned_ink"][0]["matrix"], 0)
        region, = diag["unassigned_ink"]
        self.assertEqual(region["before_column"], 1)
        self.assertEqual(region["support_rows"], [1, 2, 3, 4])
        self.assertLessEqual(region["bbox"][0], 85)
        self.assertGreaterEqual(region["bbox"][2], 111)
        self.assertEqual(table["review_summary"]["by_reason"]["check_unassigned_ink"], 10)
        for cell in table["cells"]:
            self.assertEqual("check_unassigned_ink" in cell["review_flags"], cell["column"] < 2)
        records = list(_review_rows({"tables": [table]}))
        self.assertIn("漏列", records[1][6])
        self.assertEqual(records[2][6], "")

    def test_borders_flat_shading_whitespace_and_isolated_marks_are_insufficient(self):
        from tests.test_ocr_layout import TABLE
        for kind, count in (("lines", 4), ("shading", 4), ("blank", 4), ("text", 2)):
            with self.subTest(kind=kind):
                diag = {}
                table, = _ocr_rows(words_for(TABLE), 1, image=self.scan(kind, count), diagnostics=diag)
                self.assertNotIn("unassigned_ink", diag)
                self.assertNotIn("check_unassigned_ink", table["review_summary"]["by_reason"])


@unittest.skipUnless(importlib.util.find_spec("PIL"), "Pillow not installed")
class TiltedScanTests(unittest.TestCase):
    def test_crossing_rule_uses_the_full_stroke_not_only_its_thinner_leading_edge(self):
        from PIL import Image, ImageDraw
        from litsearch.ocr_rules import split_frames

        with Image.new("L", (401, 300), 255) as image:
            draw = ImageDraw.Draw(image)
            for top in (40, 166):
                draw.line((201, top, 335, top), fill=156)
                draw.line((30, top + 1, 335, top + 1), fill=45)
            # A wide shaded section must not provide a second, spurious frame.
            draw.rectangle((30, 251, 335, 280), fill=100)
            boxes = [(14, 60, 177, 150), (16, 180, 172, 242)]
            self.assertEqual(split_frames(image, boxes, 12), [0])
            for top in (40, 166):
                draw.line((30, top + 1, 201, top + 1), fill=255)
            self.assertEqual(split_frames(image, boxes, 12), [])

    def test_unreadable_tilted_grid_is_located_in_original_pixels_only(self):
        for degrees, left in ((1.4, 30), (-1.4, 410)):
            with self.subTest(degrees=degrees, left=left):
                words, image = sloping_sample(degrees, left=left, first_rule=False)
                for word in words:
                    if word["raw_text"] in ("+1.17", "1.01"):
                        word["raw_text"] = "il?"
                before = copy.deepcopy(words)
                diag = {}
                self.assertFalse(_ocr_rows(words, 8, image=image, diagnostics=diag))
                area, = diag["regions_to_review"]
                self.assertEqual(area["label"], "Table 12")
                self.assertEqual(area["status"], "located_only")
                self.assertEqual(area["coordinates"], "image_pixels_top_left")
                self.assertNotIn("cells", area)
                self.assertNotIn("region_hint", diag)
                x, y, r, b = area["bbox"]
                ink = image.point(lambda n: 255 if n < 128 else 0).getbbox()
                for edge, observed in zip(ink, (x, y, r, b)):
                    self.assertAlmostEqual(edge, observed, delta=3)
                self.assertEqual(words, before)

    def test_tilt_changes_grouping_but_not_the_original_word_coordinates(self):
        for degrees, left in ((1.4, 30), (-1.4, 410), (.6, 410), (-.6, 30)):
            with self.subTest(degrees=degrees, left=left):
                words, image = sloping_sample(degrees, left=left)
                before = copy.deepcopy(words)
                table, = _ocr_rows(words, 8, image=image)
                self.assertEqual(table["method"], "ocr_captioned_rules")
                self.assertEqual(table["status"], "unresolved")
                self.assertEqual(table["raw_matrix"][0], ["Item", "Size\n(mm)", "Zone\n(cm)"])
                self.assertEqual([row[1:] for row in table["raw_matrix"][1:]],
                                 [[f"+{r}.17", f"{r}.01"] for r in range(4)])
                evidence = table["rule_evidence"]
                self.assertEqual(evidence["coordinates"], "deskewed_image_pixels_top_left")
                self.assertAlmostEqual(evidence["layout_rotation_degrees_ccw"], degrees, delta=.10)
                self.assertEqual(evidence["rotation_center_pixels"], [395, 129])
                self.assertIs(evidence["caption_words"][0], words[0])
                self.assertEqual(words, before)
                ids = {id(w) for w in words}
                for cell in table["cells"]:
                    self.assertEqual(cell["coordinates"], "image_pixels_top_left")
                    boxes = [w["bbox_pixels"] for w in cell["word_records"]]
                    self.assertTrue(all(id(w) in ids for w in cell["word_records"]))
                    self.assertEqual(cell["bbox"], [fn(b[i] for b in boxes)
                                                   for i, fn in enumerate((min, min, max, max))])

    def test_word_boxes_alone_cannot_create_table_rules(self):
        words, image = sloping_sample(1.4)
        image.paste(255, (0, 0, image.width, image.height))
        self.assertEqual(_ocr_rows(words, 4, image=image), [])

    def test_one_stroke_and_its_duplicates_cannot_establish_a_slope(self):
        words, image = sloping_sample(-1.4)
        words = [w for w in words if w["raw_text"].strip()] + [words[-1]] * 5
        self.assertEqual(_ocr_rows(words, 4, image=image), [])


class ScannedAreaTests(unittest.TestCase):
    def locate(self, *, label="Table 1. Optical readings", titles=1, gap=0, continued=False,
               bars=(0, 30, 66), prose=False, offset=0):
        image = Mock(width=740, height=520)
        raster = bytearray([255]) * (image.width * image.height)
        words = []
        for n in range(titles):
            y = 8 + n * 220
            words.extend(words_for([[label.replace("1", str(n + 1))]], top=y, xs=(20 + offset,)))
            if continued:
                for i in range(20, gap + 1, 20):
                    words.extend(words_for([["further details"]], top=y + i, xs=(20 + offset,)))
            top = y + gap + 25
            for dy in bars:
                a = (top + dy) * image.width + 90
                raster[a:a+550] = bytes(550)
            if prose:
                rows = [["Text in the left column", "Text in another column"]] * 2
                words.extend(words_for(rows, top=top + 10, xs=(122, 322)))
            else:
                words.extend(words_for([["Colour", "Size", "Flux"]], top=top + 10, xs=(122, 322, 526)))
                words.extend(words_for([["Green", "14.7", "28.6"]], top=top + 35, xs=(136, 295, 542)))
        image.convert.return_value.tobytes.return_value = bytes(raster)
        diag = {}
        self.assertFalse(_ocr_rows(words, 1, diagnostics=diag, image=image))
        self.assertNotIn("region_hint", diag)
        self.assertEqual(diag["provisional_grids"], 0)
        image.convert.assert_called_once_with("L")
        return diag.get("regions_to_review", [])

    def test_margin_titles_can_locate_separate_tables_but_cannot_create_cells(self):
        first, second = self.locate(titles=2)
        self.assertEqual([first["label"], second["label"]], ["Table 1", "Table 2"])
        self.assertEqual(first["bbox"], [90, 33, 640, 99])
        self.assertEqual(second["bbox"], [90, 253, 640, 319])
        self.assertEqual(first["status"], "located_only")
        self.assertNotIn("cells", first)
        self.assertEqual(self.locate(label="表 1：仪器")[0]["label"], "表 1")

    def test_distant_title_needs_visible_continuation_in_the_same_column(self):
        self.assertFalse(self.locate(gap=120))
        area, = self.locate(gap=120, continued=True)
        self.assertEqual(area["bbox"], [90, 153, 640, 219])

    def test_prose_incomplete_borders_and_cross_references_are_insufficient(self):
        for case in (dict(label="Table 1 shows the results."), dict(bars=(0, 66)),
                     dict(bars=(0, 30, 34)), dict(bars=(0, 30, 240)), dict(prose=True), dict(offset=625)):
            with self.subTest(case=case):
                self.assertFalse(self.locate(**case))

    def test_a_complete_grid_already_covers_the_region(self):
        words, image = sample()
        diag = {}
        self.assertEqual(len(_ocr_rows(words, 1, diagnostics=diag, image=image)), 1)
        self.assertNotIn("regions_to_review", diag)

    @unittest.skipUnless(importlib.util.find_spec("PIL"), "Pillow missing")
    def test_fragment_keeps_its_original_readings_and_warns_about_missing_columns(self):
        from PIL import Image, ImageDraw
        data = [["Colour", "Size", "Flux"], ["Green", "14.7", "28.6"], ["Blue", "12.2", "24.6"]]
        words = words_for([["Table 7. Optical readings"]], top=8, xs=(20,))
        words += words_for(data, top=43, xs=(130, 265, 390))
        with Image.new("L", (740, 180), 255) as page:
            draw = ImageDraw.Draw(page)
            for y in (33, 63, 122):
                draw.line((90, y, 639, y), fill=0)
            diag = {}
            table, = _ocr_rows(words, 1, diagnostics=diag, image=page)
        self.assertEqual(table["raw_matrix"], data)
        self.assertEqual(table["partial_region"], "Table 7")
        self.assertEqual(diag["partial_grids"], [0])
        self.assertEqual(diag["regions_to_review"][0]["label"], "Table 7")
        self.assertEqual(table["review_summary"]["by_reason"]["check_table_fragment"], 9)


class DamagedScanTests(unittest.TestCase):
    def test_unit_row_strokes_and_intrusive_symbols_get_a_check_without_cleaning_the_text(self):
        from litsearch.document_review import _review_rows
        from litsearch.table_viewer import _groups

        for value in ("(mV) _", "(cd) ~—", "[dB] —", "(dB) =", "(@B)", "(m@)"):
            with self.subTest(value=value):
                words, image = self.sheet({})
                unit = next(w for w in words if w["raw_text"] == "(cm)")
                unit["raw_text"] = value
                table, = _ocr_rows(words, 1, image=image)
                cell = table["cells"][2]
                self.assertEqual(cell["raw_text"], "Size\n" + value)
                self.assertIs(cell["word_records"][-1], unit)
                self.assertIn("check_unit_noise", cell["review_flags"])
                report = {"pages": [{"page": 1, "ocr": {"image_size_pixels": [740, 235]}}], "tables": [table]}
                self.assertEqual(next(_groups(report))["cells"][2]["order"], 0)
                self.assertIn("单位", list(_review_rows(report))[2][6])
        for value in ("(dB)", "(m/s)", "(cm²)", "(1/s)", "(mV) *", "(@ 25 °C)", "(A) control"):
            words, image = self.sheet({})
            next(w for w in words if w["raw_text"] == "(cm)")["raw_text"] = value
            table, = _ocr_rows(words, 1, image=image)
            self.assertNotIn("check_unit_noise", table["review_summary"]["by_reason"], value)

    @staticmethod
    def sheet(changes, *, labels=True):
        """Four complete rows under separately underlined columns."""
        image = Mock(width=740, height=235)
        pixels = bytearray([255]) * (image.width * image.height)
        xs = (34, 119, 204, 289, 374, 459)
        for y in (45, 206):
            a = y * image.width + 24
            pixels[a:a+510] = bytes(510)
        for start in xs:
            a = 90 * image.width + start - 6
            pixels[a:a+74] = bytes(74)
        image.convert.return_value.tobytes.return_value = bytes(pixels)
        words = words_for([["Table 8"]], xs=(24,))
        words.extend(words_for([["Mark", "Depth", "Size", "Time", "Mass", "Width"]], top=53, xs=xs))
        if labels:
            words.extend(words_for([["", "(mm)", "(cm)", "(ms)", "(g)", "(mm)"]], top=70, xs=xs))
        for row, name in enumerate(("Blue", "Gold", "Frost", "Rose"), 1):
            values = [name] + [changes.get((row, col), f"{row*3}.{col}1") for col in range(1, 6)]
            words.extend(words_for([values], top=76 + 26 * row, xs=xs, split=True))
        return words, image

    def test_digit_in_a_ruled_unit_row_requires_review_without_guessing_a_letter(self):
        from litsearch.document_review import _review_rows
        from litsearch.table_viewer import _groups

        for value, warn in (("(4B)", True), ("(8)", True), ("[3g]", True),
                            ("(dB)", False), ("(cm2)", False), ("(1/s)", False), ("(10 h)", False)):
            with self.subTest(value=value):
                words, image = self.sheet({})
                unit = next(w for w in words if w["raw_text"] == "(cm)")
                unit["raw_text"] = value
                table, = _ocr_rows(words, 1, image=image)
                cell = table["cells"][2]
                self.assertEqual(table["raw_matrix"][0][2], "Size\n" + value)
                self.assertIs(cell["word_records"][-1], unit)
                self.assertEqual("check_unit_shape" in cell["review_flags"], warn)
                if warn:
                    report = {"pages": [{"page": 1, "ocr": {"image_size_pixels": [740, 235]}}],
                              "tables": [table]}
                    row = list(_review_rows(report))[2]
                    self.assertTrue(row[6].startswith("重点"))
                    self.assertIn("单位", row[6])
                    view = next(_groups(report))["cells"][2]
                    self.assertEqual(view["order"], 0)
                    self.assertEqual(view["value"], "Size\n" + value)
        words, image = self.sheet({})
        for word in words:
            if word["raw_text"] in {"(cm)", "(mm)", "(g)"}:
                word["raw_text"] = "(3)"
        table, = _ocr_rows(words, 1, image=image)
        self.assertNotIn("check_unit_shape", table["review_summary"]["by_reason"])

    def test_independently_located_damaged_tokens_stay_visible_and_unresolved(self):
        from litsearch.document_parse import _ocr_issues
        changes = {(2, 2): "lS]", (4, 1): "2.1 =", (4, 2): "Wg |"}
        words, image = self.sheet(changes)
        original = copy.deepcopy(words)
        diag = {}
        table, = _ocr_rows(words, 1, image=image, diagnostics=diag)
        self.assertEqual(table["method"], "ocr_captioned_rules")
        self.assertEqual(table["status"], "unresolved")
        self.assertEqual(table["raw_matrix"][4], ["Rose", "2.1 =", "Wg |", "12.31", "12.41", "12.51"])
        self.assertEqual(table["raw_matrix"][2][2], "lS]")
        cells = {(c["row"], c["column"]): c["raw_text"] for c in table["cells"]
                 if "check_numeric_reading" in c["review_flags"]}
        self.assertEqual(cells, changes)
        self.assertEqual(table["review_summary"]["by_reason"]["check_numeric_reading"], 3)
        self.assertEqual(diag["uncertain_readings"],
                         [{"matrix": 0, "row": r, "column": c} for r, c in changes])
        self.assertEqual(table["rule_evidence"]["uncertain_readings"],
                         [{"row": r, "column": c} for r, c in changes])
        self.assertNotIn("uncertain_reading", table["rule_evidence"])
        self.assertEqual([issue["layer"] for issue in _ocr_issues(
            {"quality": "confidence_only_not_validated", "table_detection": diag})], ["ocr_reading"])
        self.assertEqual(words, original)
        ids = [id(w) for cell in table["cells"] for w in cell["word_records"]]
        self.assertEqual(len(ids), len(set(ids)))
        self.assertEqual(set(ids), set(map(id, words[2:])))

    def test_refuse_missing_slots_poor_support_or_unclear_headers(self):
        cases = [
            {(1, 2): "aa", (2, 2): "bb", (3, 2): "cc"},  # just one intact peer
            {(1, 2): "aa", (1, 3): "bb", (1, 4): "cc"},  # only two numbers left on this row
            {(1, 2): "aa", (2, 4): "bb", (3, 1): "cc", (4, 5): "dd"},
            {(1, 2): "aa", (2, 4): "bb", (3, 4): ""},
            {(1, 2): "aa", (2, 4): "a long note"},
        ]
        for changes in cases:
            with self.subTest(changes=changes):
                words, image = self.sheet(changes)
                # An independent, whitespace-based candidate may remain.
                self.assertFalse(list(ruled_candidates(image, words, Counter())))
        words, image = self.sheet({(1, 2): "aa", (2, 4): "bb"}, labels=False)
        self.assertFalse(list(ruled_candidates(image, words, Counter())))

    def test_multiple_unclear_readings_require_their_own_support(self):
        for defect in ("misaligned", "missing_unit", "crossing", "header_overlap"):
            with self.subTest(defect=defect):
                words, image = self.sheet({(1, 2): "aa", (2, 4): "bb"})
                if defect == "missing_unit":
                    words.remove(next(w for w in words if w["raw_text"] == "(cm)"))
                elif defect == "header_overlap":
                    next(w for w in words if w["raw_text"] == "(ms)")["bbox_pixels"][2] = 392
                else:
                    next(w for w in words if w["raw_text"] == "aa")["bbox_pixels"] = (
                        [246, 102, 258, 112] if defect == "misaligned" else [245, 102, 300, 112])
                self.assertFalse(list(ruled_candidates(image, words, Counter())))


class CaptionedScanTests(unittest.TestCase):
    def test_extended_labels_only_anchor_verified_rules(self):
        for label in ("Table IX", "TABLE VIII", "Table 4A", "Table4", "Table A.3",
                      "Supplementary Table S4", "Table S4B", "表 S2B", "Tab. B.12", "表 A.7"):
            with self.subTest(label=label):
                words, image = sample(label=label)
                original = copy.deepcopy(words)
                table, = _ocr_rows(words, 1, image=image)
                self.assertEqual(table["method"], "ocr_captioned_rules")
                self.assertEqual(table["raw_matrix"][2], ["Gray\n(old)", "+1.17", "1.01"])
                self.assertEqual(table["status"], "unresolved")
                caption = table["rule_evidence"]["caption_words"]
                self.assertEqual(" ".join(w["raw_text"] for w in caption), label)
                self.assertTrue(all(a is b for a, b in zip(caption, words)))
                self.assertEqual(words, original)
                self.assertFalse(_ocr_rows(words, 1))
                incomplete, image = sample(label=label, bottom=False, first_rule=False)
                self.assertFalse(_ocr_rows(incomplete, 1, image=image))

    def test_extended_labels_do_not_promote_running_references_or_arbitrary_tokens(self):
        for label in ("See Table IX", "Table IV shows an example.", "Figure IV", "Table VIX",
                      "Table II.3", "Table A.3 shows our results.", "Table A.3.4", "Table A.z",
                      "Table S5B lists the readings.", "Table of Contents",
                      "Supplementary Table A2 describes a route.", "Table X axis", "Table4A1"):
            with self.subTest(label=label):
                words, image = sample(label=label)
                diag = {}
                self.assertFalse(_ocr_rows(words, 1, image=image, diagnostics=diag))
                self.assertNotIn("regions_to_review", diag)

    @staticmethod
    def staggered_caption(left=30):
        words, image = sample(x=left)
        # An unrelated baseline 5 px above the label captures "Table" but
        # leaves its number just beyond the page-wide 6.5 px line tolerance.
        words[0]["line"] = words[1]["line"] = [1, 7, 1, 1]
        words[1]["bbox_pixels"][1::2] = [12, 22]
        other = 410 if left == 30 else 30
        words.extend(words_for([["A paragraph in another column."]], top=5, xs=(other,)))
        return words, image

    def test_other_column_cannot_hide_a_caption_confirmed_by_the_engine(self):
        for left in (30, 410):
            with self.subTest(left=left):
                words, image = self.staggered_caption(left)
                before = copy.deepcopy(words)
                grid, = _ocr_rows(words, 1, image=image)
                self.assertEqual(grid["raw_matrix"][-1], ["Jade\n(old)", "+3.17", "3.01"])
                title = grid["rule_evidence"]["caption_words"]
                self.assertEqual(title, words[:2])
                self.assertIs(title[1], words[1])
                self.assertEqual(words, before)

    def test_staggered_title_requires_an_intact_unambiguous_local_line(self):
        for case in ("different-block", "distant-number", "offset-number", "reference", "preceding-text"):
            with self.subTest(case=case):
                words, image = self.staggered_caption()
                if case == "different-block":
                    words[1]["line"] = [1, 8, 1, 1]
                elif case == "distant-number":
                    words[1]["bbox_pixels"][::2] = [289, 301]
                elif case == "offset-number":
                    words[1]["bbox_pixels"][1::2] = [17, 27]
                else:
                    note = words_for([["shows results" if case == "reference" else "See"]],
                                     top=12, xs=(93 if case == "reference" else 3,))
                    for w in note:
                        w["line"] = words[0]["line"]
                    words.extend(note)
                diag = {}
                self.assertFalse(_ocr_rows(words, 1, image=image, diagnostics=diag))
                self.assertNotIn("regions_to_review", diag)

    def test_missing_readings_keep_the_frame_but_never_create_cells(self):
        for side in (30, 410):
            with self.subTest(left=side):
                words, image = sample(x=side, first_rule=False)
                words = [w for w in words if w["raw_text"] != "+2.17"]
                diag = {}
                self.assertFalse(_ocr_rows(words, 2, image=image, diagnostics=diag))
                area, = diag["regions_to_review"]
                self.assertEqual(area["bbox"], [side, 45, side + 340, 245])
                self.assertEqual(area["status"], "located_only")
                self.assertEqual(area["label"], "Table 12")
                self.assertNotIn("cells", area)
                self.assertNotIn("region_hint", diag)

    def test_segmented_rules_alone_do_not_locate_a_numeric_table(self):
        for label, numeric_columns in (("Table 12", 0), ("Table 12", 1),
                                       ("Figure 12", 2), ("Table 12 shows the results.", 2)):
            with self.subTest(label=label, columns=numeric_columns):
                words, image = sample(label=label, first_rule=False)
                for w in words:
                    if "." in w["raw_text"] and w["raw_text"][:1] in "+0123":
                        if numeric_columns == 0 or (numeric_columns == 1 and w["raw_text"][0] == "+"):
                            w["raw_text"] = "text"
                words = [w for w in words if w["raw_text"] != "+2.17"]
                diag = {}
                self.assertFalse(_ocr_rows(words, 2, image=image, diagnostics=diag))
                self.assertNotIn("regions_to_review", diag)

    def test_isolated_damaged_reading_keeps_raw_text_and_partial_status(self):
        from litsearch.document_parse import _ocr_issues
        # One corrupted token does not invalidate all other complete readings.
        # The questionable token must be locatable even with a high OCR score.
        for text in ("TAL", "3.18 =", "O.3]"):
            words, image = sample()
            broken = next(w for w in words if w["raw_text"] == "+2.17")
            broken["raw_text"] = text
            original = copy.deepcopy(words)
            diag = {}
            table, = _ocr_rows(words, 2, image=image, diagnostics=diag)
            self.assertEqual(table["status"], "unresolved")
            self.assertEqual(table["raw_matrix"][3], ["Rose\n(old)", text, "2.01"])
            self.assertEqual(table["raw_matrix"][4][1], "+3.17")
            cell = table["cells"][10]
            self.assertIn("check_numeric_reading", cell["review_flags"])
            self.assertIs(cell["word_records"][0], broken)
            self.assertEqual(diag["uncertain_readings"], [{"matrix": 0, "row": 3, "column": 1}])
            self.assertEqual(table["rule_evidence"]["uncertain_reading"], {"row": 3, "column": 1})
            self.assertNotIn("uncertain_readings", table["rule_evidence"])
            self.assertEqual(words, original)
            issues = list(_ocr_issues({"quality": "confidence_only_not_validated", "table_detection": diag}))
            self.assertEqual([issue["layer"] for issue in issues], ["ocr_reading"])
            entry = list(_review_rows({"tables": [table]}))[10]
            self.assertEqual((entry[0], entry[5]), ("优先核对", text))
            self.assertIn("数值", entry[6])

    def test_partial_frame_requires_independent_numeric_support_and_clean_boundaries(self):
        for changes in ({"+0.17": "first", "+3.17": "last"},
                        {"+0.17": "first", "0.01": "last"}, {"+1.17": "long descriptive sentence"},
                        {"1.01": "see the following note"}):
            words, image = sample()
            for word in words:
                word["raw_text"] = changes.get(word["raw_text"], word["raw_text"])
            self.assertEqual(_ocr_rows(words, 1, image=image), [])

    def test_old_layout_cannot_assign_the_wrapped_labels_and_headers(self):
        words, _ = sample()
        self.assertEqual(_ocr_rows(words, 7), [])

    def test_segmented_header_and_adjacent_prose(self):
        for left in (30, 410):
            with self.subTest(left=left):
                words, image = sample(x=left)
                before = copy.deepcopy(words)
                diagnostics = {}
                table, = _ocr_rows(words, 7, image=image, diagnostics=diagnostics)
                self.assertEqual(diagnostics["provisional_grids"], 1)
                self.assertEqual(table["method"], "ocr_captioned_rules")
                self.assertEqual(table["status"], "unresolved")
                self.assertEqual(table["raw_matrix"][0], ["Item", "Size\n(mm)", "Zone\n(cm)"])
                self.assertEqual(table["raw_matrix"][1], ["Blue\n(old)", "+0.17", "0.01"])
                self.assertEqual(table["raw_matrix"][-1], ["Jade\n(old)", "+3.17", "3.01"])
                self.assertEqual(len(table["cells"]), 15)
                self.assertEqual(len(table["cells"][3]["word_records"]), 2)
                self.assertIn("check_wrapped_label", table["cells"][3]["review_flags"])
                self.assertEqual(words, before)
                used = [id(w) for c in table["cells"] for w in c["word_records"]]
                self.assertEqual(len(used), len(set(used)))
                self.assertLessEqual(set(used), set(map(id, words)))
                self.assertTrue(all(c["span_evidence"] == "unresolved" for c in table["cells"]))

    def test_full_rule_and_repeated_text_anchors(self):
        words, image = sample(segmented=False)
        table, = _ocr_rows(words, 7, image=image)
        self.assertEqual(len(table["grid"]), 5)
        self.assertEqual(table["raw_matrix"][1], ["Blue\nmatte", "Comparison method", "North"])
        self.assertEqual(table["raw_matrix"][-1][0], "Jade\nmatte")

    def test_partial_structures_cannot_borrow_values_from_another_row(self):
        for opts in ({"bottom": False}, {"label": "Figure 12"}, {"label": "See Table 12"}):
            with self.subTest(opts=opts):
                words, image = sample(**opts)
                self.assertEqual(_ocr_rows(words, 1, image=image), [])
        words, image = sample()
        words = [w for w in words if w["raw_text"] != "+2.17"]
        self.assertEqual(_ocr_rows(words, 1, image=image), [])

    def test_no_image_scan_when_caption_is_absent(self):
        words, image = sample(label="Chart 7")
        _ocr_rows(words, 7, image=image)
        image.convert.assert_not_called()

    def test_do_not_truncate_an_incomplete_last_row_at_an_internal_rule(self):
        words, image = sample(row_rules=True)
        words = [w for w in words if w["raw_text"] != "+3.17"]
        self.assertEqual(_ocr_rows(words, 1, image=image), [])

    def test_pixel_rules_reunite_a_header_and_its_units_without_duplicates(self):
        words, image = sample()
        words = [w for w in words if w["bbox_pixels"][0] < 400]
        table, = _ocr_rows(words, 1, image=image)
        self.assertEqual(table["raw_matrix"][0], ["Item", "Size\n(mm)", "Zone\n(cm)"])
        self.assertEqual(len(table["grid"]), 5)
        self.assertEqual(table["raw_matrix"][1][1], "+0.17")

    def test_contents_with_chapter_and_page_numbers_are_not_data(self):
        words = words_for([["Contents"], ["12", "Instrument diagram", "17"],
                           ["13", "System design", "23"], ["14", "Summary", "34"]])
        diagnostics = {}
        self.assertEqual(_ocr_rows(words, 1, diagnostics=diagnostics), [])
        self.assertEqual(diagnostics["rejected_groups"]["possible_table_of_contents"], 1)
        words[-1]["raw_text"] = "3A"
        next(w for w in words if w["raw_text"] == "13")["raw_text"] = "I3"
        words += words_for([["15", "Check list", "54"]], top=112)
        self.assertEqual(_ocr_rows(words, 1), [])
        words[0]["raw_text"] = "Readings"
        self.assertEqual(len(_ocr_rows(words, 1)), 1)

    def test_merged_header_token_is_preserved_without_guessing_its_column(self):
        words, image = sample()
        joined = next(w for w in words if w["raw_text"] == "(mm)")
        joined["raw_text"] = "(mm)(cm)"
        joined["bbox_pixels"][2] = 302
        words = [w for w in words if w["raw_text"] != "(cm)"]
        table, = _ocr_rows(words, 1, image=image)
        self.assertEqual(table["raw_matrix"][0], ["Item", "Size", "Zone"])
        self.assertEqual(table["raw_matrix"][-1][1:], ["+3.17", "3.01"])
        self.assertEqual(table["rule_evidence"]["unassigned_header"],
                         [{"columns": [1, 2], "word": joined}])
        flagged = [c["column"] for c in table["cells"] if "check_header_overlap" in c["review_flags"]]
        self.assertEqual(flagged, [1, 2])
        rows = list(_review_rows({"tables": [table]}))
        for row in rows[1:3]:
            self.assertEqual(row[0], "优先核对")
            self.assertIn("跨列", row[6])
            self.assertIn(joined["raw_text"], row[14])

    def test_overlap_in_a_measurement_cannot_be_treated_as_an_unassigned_header(self):
        words, image = sample()
        next(w for w in words if w["raw_text"] == "+1.17")["bbox_pixels"][2] = 302
        self.assertEqual(_ocr_rows(words, 1, image=image), [])

    def test_region_requires_a_second_reading_and_a_single_missing_grid(self):
        with self.assertRaises(ParseError):
            Options(ocr="auto", ocr_check_region=True).validate()
        with self.assertRaises(ParseError):
            Options(ocr="auto", ocr_check_dpi=300, ocr_check_region="yes").validate()
        words, image = sample(x=410)
        diagnostics = {}
        self.assertEqual(len(_ocr_rows(words, 3, diagnostics=diagnostics, image=image,
                                       propose_region=True)), 1)
        self.assertNotIn("region_hint", diagnostics)
        del words[next(i for i, w in enumerate(words) if w["raw_text"] == "+2.17")]
        self.assertEqual(_ocr_rows(words, 3, diagnostics=diagnostics, image=image), [])
        self.assertNotIn("region_hint", diagnostics)
        self.assertEqual(_ocr_rows(words, 3, diagnostics=diagnostics, image=image, propose_region=True), [])
        hint = diagnostics["region_hint"]
        self.assertEqual(hint["image_size_pixels"], [790, 258])
        x, y, right, bottom = hint["bbox_pixels"]
        self.assertTrue(390 < x <= 410 and 0 <= y <= 10 and 750 <= right < 790 and 245 <= bottom <= 258)
        two_titles = [w for w in words if w["bbox_pixels"][0] >= 400] + words_for([["Table 9"]], xs=(8,))
        no_values = [w for w in words if not any(c.isdigit() for c in w["raw_text"])
                     or w["raw_text"] == "12"]
        for other in (two_titles, no_values):
            diagnostics = {}
            _ocr_rows(other, 3, diagnostics=diagnostics, image=image, propose_region=True)
            self.assertNotIn("region_hint", diagnostics)

    @unittest.skipUnless(all(importlib.util.find_spec(name) for name in ("pypdfium2", "reportlab", "PIL")),
                         "Optional PDF dependencies missing")
    def test_region_maps_the_second_reading_back_to_page_pixels_and_pdf_points(self):
        from scripts.two_column_pages import example
        raw = example("wrap", 390831, 3)[0]
        opts = Options(ocr="always", dpi=144)
        hint = {"bbox_pixels": [300, 26, 596, 223], "padding_pixels": 10, "image_size_pixels": [616, 354]}
        observed = []

        def record(image, number, opts, deadline, mapper, *, raster_top=0):
            self.assertEqual(raster_top, 0)
            observed.append((image.size, mapper(20, 20)))
            return {}

        with patch("litsearch.document_parse._ocr_image", side_effect=record):
            check = _ocr_pdf(raw, 1, opts, float("inf"), region=hint)
        self.assertEqual(len(observed), 1)
        self.assertEqual(observed[0][0], (632, 434))
        self.assertEqual(observed[0][1], (300, 328))
        self.assertEqual(check["region"]["origin_pixels"], [580, 32])
        self.assertEqual(check["region"]["page_size_pixels"], [1232, 708])
        check.update(raw_matrices=[[["3.07"]]], unmatched_positions=[{
            "matrix": 0, "row": 0, "column": 0, "review_flags": [], "minimum_word_confidence": 93,
            "bbox": [20, 20, 75, 41],
        }])
        row, = _unmatched_rows({"pages": [{"page": 2, "ocr_check": check}]})
        self.assertEqual(row[5], "600.00, 52.00, 655.00, 73.00")
