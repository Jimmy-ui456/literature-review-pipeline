"""Synthetic spatial tests use real OCR word fields, without an OCR dependency."""
from __future__ import annotations

import copy
import math
import unittest
from types import SimpleNamespace
from unittest.mock import Mock

from litsearch.document_parse import Options, _ocr_rows, _pdf_table
from litsearch.ocr_layout import compare_ocr_grids


def words_for(rows, *, split=False, top=10, align="left", xs=(10, 160, 310, 460)):
    words = []
    for row, values in enumerate(rows):
        y = top + 25 * row
        for col, text in enumerate(values):
            if not text:
                continue
            x = xs[col] - (len(text) * 6 if col and align == "right" else 0)
            for token in text.split():
                words.append({
                    "raw_text": token, "bbox_pixels": [x, y, x + len(token) * 6, y + 10],
                    "confidence": 97, "line": [1, col + 1 if split else 1, 1, row + 1],
                })
                x += len(token) * 6 + 6
    return words


TABLE = [["Shade", "Time (s)", "Bias (mV)"], ["Amber", "0.3", "-13.2"],
         ["Blue", "2.7", "+10.0"], ["Coral", "3.1", "8.7"], ["Indigo", "4.8", "1.2"]]


class TiltedGridTests(unittest.TestCase):
    def page(self, slope, *, title="Table 3. Measurements", body=TABLE, xs=(22, 315, 711)):
        try:
            from PIL import Image, ImageDraw
        except ImportError:
            self.skipTest("Pillow is optional")
        image = Image.new("L", (820, max(240, 100 + 25 * len(body))), "white")
        draw = ImageDraw.Draw(image)
        words = words_for([[title], *body], top=30, xs=xs)
        for word in words:
            left, top, right, bottom = word["bbox_pixels"]
            for x in range(left, right, 3):
                y = round(top + slope * x)
                draw.rectangle((x, y, x + 1, y + 9), fill=0)
            delta = round(slope * (left + right) / 2)
            word["bbox_pixels"] = [left, top + delta, right, bottom + delta]
        return image, words

    def test_project_only_for_layout_never_for_the_review_coordinates(self):
        from litsearch.document_review import _page_overview, _review_rows

        for slope in (-.031, .02):
            with self.subTest(slope=slope):
                image, words = self.page(slope)
                before = copy.deepcopy(words)
                grid, = _ocr_rows(words, 1, image=image)
                self.assertEqual(grid["raw_matrix"], TABLE)
                self.assertAlmostEqual(grid["layout_rotation_degrees_ccw"], slope * 57.3, delta=.2)
                self.assertEqual(words, before)
                for cell in grid["cells"]:
                    self.assertEqual(cell["status"], "unresolved")
                    self.assertEqual(cell["coordinates"], "image_pixels_top_left")
                    for word in cell["word_records"]:
                        self.assertTrue(any(word is w for w in words))
                        self.assertNotIn("_original", word)
                    if len(cell["word_records"]) == 1:
                        self.assertEqual(cell["bbox"], cell["word_records"][0]["bbox_pixels"])
                report = {"tables": [grid], "pages": [{"page": 1}]}
                self.assertIn("倾斜", next(_page_overview(report))[1])
                self.assertIn("倾斜", next(_review_rows(report))[6])

    def test_flat_or_unlabelled_pages_cannot_trigger_projection(self):
        from litsearch.ocr_skew import tilted_grid

        for slope, label in ((0, "Table 5."), (.026, "Overview"), (.08, "Table 1.")):
            with self.subTest(slope=slope, label=label):
                image, words = self.page(slope, title=label)
                self.assertIsNone(tilted_grid(image, words, []))

    def test_rotated_check_positions_point_to_the_original_crop_in_both_directions(self):
        from litsearch.ocr_layout import page_box, page_size
        from litsearch.table_viewer import _groups

        try:
            from PIL import Image, ImageDraw
        except ImportError:
            self.skipTest("Pillow is optional")
        for angle in (4.15, -3.85):
            with self.subTest(angle=angle):
                crop = Image.new("L", (601, 460))
                ImageDraw.Draw(crop).rectangle((499, 31, 531, 47), fill=255)
                turned = crop.rotate(angle, expand=True)
                box = list(turned.getbbox())
                check = {"image_size_pixels": list(turned.size),
                         "deskew": {"status": "applied", "source_size_pixels": list(crop.size),
                                    "degrees_ccw": angle},
                         "region": {"origin_pixels": [160, 40], "page_size_pixels": [840, 900]},
                         "unmatched_positions": [{"bbox": box, "matrix": 0, "row": 0, "column": 0}],
                         "raw_matrices": [[["12.04"]]]}
                before = copy.deepcopy(check)
                self.assertEqual(page_size(check), [840, 900])
                a, b, c, d = page_box(box, check)
                self.assertTrue(655 <= a <= 660 and 67 <= b <= 72)
                self.assertTrue(691 <= c <= 696 and 87 <= d <= 92)
                view, = _groups({"pages": [{"page": 1, "ocr_check": check}], "tables": []})
                self.assertEqual(view["units"], [840, 900])
                self.assertEqual(view["cells"][0]["source_box"], [a, b, c, d])
                self.assertEqual(check, before)

    def test_shift_by_a_whole_row_despite_high_confidence(self):
        for slope, columns in ((.044, (22, 315, 711)), (.05, (22, 425, 663))):
            with self.subTest(slope=slope):
                image, words = self.page(slope, xs=columns)
                original = copy.deepcopy(words)
                grid, = _ocr_rows(words, 1, image=image)
                self.assertEqual(grid["raw_matrix"], TABLE)
                self.assertEqual(words, original)
                self.assertTrue(all(c["status"] == "unresolved" for c in grid["cells"]))
                self.assertCountEqual([id(w) for c in grid["cells"] for w in c["word_records"]],
                                      [id(w) for w in words if w["line"][-1] > 1])

    def test_missing_caption_can_extend_two_measurements_only_without_reassigning_them(self):
        from litsearch.ocr_skew import tilted_grid

        image, words = self.page(.025, title="Overview", xs=(22, 450, 590))
        self.assertIsNone(tilted_grid(image, words, []))
        grid, = _ocr_rows(words, 1, image=image)
        self.assertEqual(grid["raw_matrix"], TABLE)
        self.assertNotIn("preceding_words", grid)
        plain = [["Shade", "Time", "Bias"], *TABLE[1:]]
        image, words = self.page(.025, title="Overview", body=plain, xs=(22, 450, 590))
        self.assertFalse(any("layout_rotation_degrees_ccw" in t for t in _ocr_rows(words, 1, image=image)))

    def test_steep_grid_with_contradictory_rows_does_not_pair_the_wrong_samples(self):
        from litsearch.document_parse import _ocr_issues
        from litsearch.document_review import _page_overview

        image, words = self.page(.069)
        diagnostics = {}
        self.assertEqual(_ocr_rows(words, 1, image=image, diagnostics=diagnostics), [])
        self.assertEqual(_ocr_rows(words, 1, image=image), [])
        self.assertEqual(diagnostics["rejected_groups"]["tilted_row_conflict"], 1)
        reading = {"table_detection": diagnostics, "quality": "usable"}
        for second in (False, True):
            report = {"pages": [{"page": 1}], "tables": [],
                      "errors": [{"page": 1, "errors": list(_ocr_issues(reading, second=second))}]}
            self.assertIn("倾斜", str(next(_page_overview(report))))

    def test_tilted_contents_with_an_unreadable_folio_cannot_become_a_header(self):
        entries = [["Light", "16"], ["Blue glass", "fe]"], ["Lenses", "22"],
                   ["Amber", "25"], ["Rose glass", "28"], ["Signals", "31"]]
        image, words = self.page(-.036, title="", body=entries, xs=(22, 711))
        for word in words:
            if word["raw_text"] == "fe]":
                word["confidence"] = 13
        # Both loose ends survive in the original OCR, even without the image.
        self.assertEqual(_ocr_rows(words, 1), [])
        self.assertEqual(_ocr_rows(words, 1, image=image), [])
        for missing in ("16", "Signals"):
            preserved, = _ocr_rows([w for w in words if w["raw_text"] != missing], 1)
            self.assertEqual(preserved["raw_matrix"][0], ["Light", "fe]"])
        # Genuine ordered measurements on the same wide page remain intact.
        actual = [["Shade", "Count"], *entries[2:]]
        image, words = self.page(0, title="", body=actual, xs=(22, 711))
        kept, = _ocr_rows(words, 1, image=image)
        self.assertEqual(kept["raw_matrix"], actual)

    def multiline(self, slope, *, rules=True, damage=False):
        rows = [["Shade", "Elapsed", "Output"], ["", "time", "bias"], ["", "(s)", "(mV)"], *TABLE[1:]]
        image, words = self.page(0, body=rows)
        from PIL import Image, ImageDraw

        if damage:
            unit = next(w for w in words if w["raw_text"] == "(mV)")
            unit["bbox_pixels"][3] += 11  # A token straddles the physical divider.
        if rules:
            draw = ImageDraw.Draw(image)
            for y, strokes in ((47, [(18, 800)]), (120, [(18, 285), (300, 675), (690, 800)]),
                               (225, [(18, 800)])):
                for x, end in strokes:
                    draw.line((x, y, end, y), width=3, fill=0)
        if slope:
            angle = math.atan(slope)
            image = image.rotate(-math.degrees(angle), resample=Image.Resampling.BICUBIC, fillcolor=255)
            for word in words:
                a, b, c, d = word["bbox_pixels"]
                x, y = (a + c - image.width) / 2, (b + d - image.height) / 2
                left = round(image.width / 2 + x * math.cos(angle) - y * math.sin(angle) - (c - a) / 2)
                top = round(image.height / 2 + y * math.cos(angle) + x * math.sin(angle) - (d - b) / 2)
                word["bbox_pixels"] = [left, top, left + c - a, top + d - b]
        return image, words

    def test_segmented_strokes_resolve_wrapped_titles_even_without_tsv_rule_boxes(self):
        from litsearch.document_review import _page_overview, _review_rows

        for slope in (-.031, 0, .024):
            with self.subTest(slope=slope):
                image, words = self.multiline(slope)
                grid, = _ocr_rows(words, 1, image=image)
                self.assertEqual(grid["method"], "ocr_captioned_rules")
                self.assertEqual(grid["raw_matrix"][0], ["Shade", "Elapsed\ntime\n(s)", "Output\nbias\n(mV)"])
                self.assertEqual(grid["raw_matrix"][1:], TABLE[1:])
                self.assertNotIn("_original", str(grid))
                report = {"tables": [grid], "pages": [{"page": 1}]}
                self.assertEqual("倾斜" in next(_page_overview(report))[1], bool(slope))
                self.assertEqual("倾斜" in next(_review_rows(report))[6], bool(slope))
                self.assertCountEqual([id(w) for c in grid["cells"] for w in c["word_records"]],
                                      [id(w) for w in words if w["line"][-1] > 1])

    def test_tilt_alone_cannot_turn_wrapped_titles_into_data(self):
        from litsearch.ocr_skew import tilted_grid

        image, words = self.multiline(.024, rules=False)
        layout = tilted_grid(image, words, [])
        self.assertIsNotNone(layout)
        self.assertIsNone(layout.rows)
        self.assertEqual(_ocr_rows(words, 1, image=image), [])

    def test_divider_through_ambiguous_header_retains_region_instead_of_shifted_values(self):
        for slope in (0, .024):
            with self.subTest(slope=slope):
                image, words = self.multiline(slope, damage=True)
                diagnostics = {}
                self.assertEqual(_ocr_rows(words, 1, image=image, diagnostics=diagnostics), [])
                self.assertEqual(_ocr_rows(words, 1, image=image), [])
                region, = diagnostics["regions_to_review"]
                self.assertEqual(region["status"], "located_only")

    def test_two_columns_with_years_under_a_table_reference_are_still_prose(self):
        rows = [[f"{2001 + i} marked a change.", f"Results appear in Table {i + 2}."] for i in range(6)]
        for slope in (-.032, .023):
            image, words = self.page(slope, body=rows)
            self.assertEqual(_ocr_rows(words, 1, image=image), [])

    def test_first_reference_without_its_year_is_not_a_table_heading(self):
        rows = [["[1]", "A. Example. Measurements of the sky.", ""]]
        rows.extend([[f"[{i}]", "Lee and Gray", str(2000 + i)] for i in range(2, 7)])
        diagnostics = {}
        self.assertEqual(_ocr_rows(words_for(rows, xs=(15, 90, 480)), 1, diagnostics=diagnostics), [])
        self.assertIn("possible_reference_list", diagnostics["rejected_groups"])
        rows[0] = ["Ref", "Author", "Year"]
        table, = _ocr_rows(words_for(rows, xs=(15, 90, 480)), 1)
        self.assertEqual(table["raw_matrix"], rows)

    def test_interleaved_title_fragments_beside_bracketed_numbers_and_years(self):
        # OCR on a slanted page can put the end of each sentence on its
        # own line between an index and the year of the previous citation.
        def locate(caption=False, tails=True, years=True, code=False, far=False):
            xs = (12, 102, 530)
            words = words_for([["Table 4. Summary"]]) if caption else []
            for i in range(7):
                label = f"{i + 8}]" if not code else f"S{i + 8}"
                if not code and i == 4:
                    label = "Il"
                row = [label, "Jenkins and", str(1990 + i) if years else f"{119 + i}.5"]
                if i == 0:
                    row[2] = ""
                words += words_for([row], top=45 + i * 32, xs=xs)
                if tails:
                    words += words_for([["Po. A different view of the valley."]],
                                       top=54 + i * 32, xs=(650 if far else 180,))
            return _ocr_rows(words, 1)

        self.assertFalse(locate())
        for opt in (dict(caption=True), dict(tails=False), dict(code=True), dict(years=False), dict(far=True)):
            self.assertTrue(locate(**opt), opt)

    def test_damaged_first_year_is_not_a_column_header_for_author_sentences(self):
        for bracket in (True, False):
            with self.subTest(bracket=bracket):
                lines = []
                for i in range(6):
                    parts = ([f"[{i + 1}]", "J. Tully. Notes on dark matter."] if bracket
                             else ["Rao and Lin. Notes on", "dark matter."])
                    lines.append([*parts, "L997" if not i else str(1997 + i)])
                xs = (12, 212, 610)
                self.assertFalse(_ocr_rows(words_for(lines, xs=xs), 1))
                lines[0] = ["Ref", "Description", "Year"]
                self.assertTrue(_ocr_rows(words_for(lines, xs=xs), 1))
                lines[0] = ["Order", "Properties", "L997"]
                self.assertTrue(_ocr_rows(words_for(lines, xs=xs), 1))


class NoteColumnTests(unittest.TestCase):
    notes = ["Notes", "This reading has a second label.", "The next item was checked again.",
             "Each sample was put in a glass case.", "Only two sets were compared."]

    def page(self, *, left=False, header="Notes", at=408, offset=0, caption=True, measured=True):
        words = words_for([["Table 3. Field measurements"]]) if caption else []
        cols = (310, 410, 510) if left else (10, 137, 283)
        matrix = TABLE if measured else [["No.", "Location", "Page"],
                                          *[[str(i), r[0], str(i + 4)] for i, r in enumerate(TABLE[1:], 1)]]
        words += words_for(matrix, xs=cols, top=35)
        for i, txt in enumerate([header] + self.notes[1:]):
            words += words_for([[txt]], xs=(10 if left else at,), top=35 + i*25 + (offset if i else 0))
        return words

    def test_aligned_long_notes_need_measurements_and_a_label(self):
        from litsearch.document_review import _reading_notes
        for left in (False, True):
            words = self.page(left=left)
            original = copy.deepcopy(words)
            table, = _ocr_rows(words, 1)
            self.assertEqual(table["raw_matrix"], [
                [note] + row if left else row + [note] for row, note in zip(TABLE, self.notes)])
            cells = [c for c in table["cells"] if "check_note_column" in c["review_flags"]]
            self.assertEqual([c["raw_text"] for c in cells], self.notes)
            self.assertTrue(all(c["status"] == "unresolved" for c in cells))
            self.assertIn("备注", _reading_notes(cells[0]["review_flags"])[0])
            self.assertEqual(words, original)

    def test_adjacent_paragraphs_cannot_use_a_numeric_table_as_their_anchor(self):
        for config in ({"header": None}, {"header": "Discussion"}, {"at": 650},
                       {"offset": 5}, {"caption": False}, {"measured": False}):
            with self.subTest(config=config):
                for table in _ocr_rows(self.page(**config), 1):
                    self.assertTrue(all(c["raw_text"] not in self.notes[1:] for c in table["cells"]))

    def test_wide_leading_remarks_need_a_caption_over_the_remarks(self):
        words = self.page(left=True, caption=False)
        for w in words:
            if w["bbox_pixels"][0] >= 310:
                w["bbox_pixels"][0] += 90
                w["bbox_pixels"][2] += 90
        for x in (10, 400):
            tables = _ocr_rows(words_for([["Table 4. Samples"]], xs=(x,)) + words, 1)
            if x == 10:
                self.assertEqual([t["raw_matrix"] for t in tables],
                                 [[[s] + row for s, row in zip(self.notes, TABLE)]])
            else:
                self.assertFalse(any(c["raw_text"] in self.notes for t in tables for c in t["cells"]))

    def test_continued_note_and_intermittent_prose_are_not_partial_columns(self):
        extra = words_for([["This sentence continues the paragraph."]], xs=(408,), top=160)
        diagnostics = {}
        self.assertEqual(_ocr_rows(self.page() + extra, 1, diagnostics=diagnostics), [])
        self.assertEqual(diagnostics["rejected_groups"]["ambiguous_note_continuation"], 1)
        for heading in ("Discussion", "结论"):
            with self.subTest(heading=heading):
                words = self.page(header=heading, at=475)
                # A short, unpunctuated line could look like a single cell.
                words = [w for w in words if not (w["bbox_pixels"][0] >= 475
                                                   and w["bbox_pixels"][1] == 85)]
                words += words_for([["Average temperature over all days"]], xs=(475,), top=85)
                grid, = _ocr_rows(words, 1)
                self.assertEqual(grid["raw_matrix"], TABLE)
                self.assertIn("check_adjacent_prose", grid["cells"][0]["review_flags"])
                self.assertEqual(grid["cells"][0]["status"], "unresolved")

    def test_isolated_letters_in_a_decimal_column_need_a_manual_reading(self):
        for token in ("Lot", "TOT", "ND"):
            rows = copy.deepcopy(TABLE)
            rows[3][-1] = token
            table, = _ocr_rows(words_for(rows), 1)
            by_pos = {(c["row"], c["column"]): c for c in table["cells"]}
            self.assertIn("check_numeric_reading", by_pos[3, 2]["review_flags"])
            self.assertEqual(table["raw_matrix"], rows)
            self.assertNotIn("check_numeric_reading", by_pos[3, 0]["review_flags"])
            self.assertEqual(table["review_summary"]["by_reason"]["check_numeric_reading"], 1)


class NumberedLabelTests(unittest.TestCase):
    def table(self, labels):
        rows = [["Sample", "Time (s)", "Bias (mV)"]] + [
            [name, f"{i + 1}.36", f"{i + 2}.72"] for i, name in enumerate(labels)]
        table, = _ocr_rows(words_for(rows), 1)
        self.assertEqual(table["raw_matrix"], rows)
        return table

    def test_numbered_labels_are_flagged_without_rewriting_the_reading(self):
        from litsearch.document_review import _review_rows

        for labels, suspects in (
                (["A10", "All", "Al2", "A13", "A14"], ["All", "Al2"]),
                (["SET-04", "SET-03", "SET-O2", "SET-01"], ["SET-O2"]),
                (["Runl0", "Runll", "Run12", "Runl3", "Runl4"], ["Runl0", "Runll", "Runl3", "Runl4"]),
                (["B08", "B09", "B1O", "B11", "B12"], ["B1O"])):
            with self.subTest(labels=labels):
                t = self.table(labels)
                flags = [c for c in t["cells"] if "check_label_digits" in c["review_flags"]]
                self.assertEqual([c["raw_text"] for c in flags], suspects)
                self.assertTrue(all(c["column"] == 0 and c["row"] for c in flags))
                self.assertEqual(t["review_summary"]["by_reason"]["check_label_digits"], len(suspects))
                warnings = [r for r in _review_rows({"tables": [t]}) if "编号" in r[6]]
                self.assertEqual([r[0] for r in warnings], ["优先核对"] * len(suspects))

    def test_numbers_and_letters_alone_are_not_evidence_of_a_misread(self):
        for labels in (["Cell0", "Cell1", "Cell2", "Cell3"], ["Oil0", "Oil1", "Oil2", "Oil3"],
                       ["A10", "All", "N12", "A15"], ["A10", "A11", "A12", "All"],
                       ["G1", "G2", "G3", "G4"], ["A1", "B2", "C3", "D4"]):
            with self.subTest(labels=labels):
                self.assertNotIn("check_label_digits", self.table(labels)["review_summary"]["by_reason"])

    def test_split_plus_minus_between_decimal_numbers_is_not_cleared(self):
        for value in ("9.54 + 上 0.9", "5.03 士 + 0.1", "1.38 + 土0.2"):
            rows = copy.deepcopy(TABLE)
            rows[1][1] = value
            table, = _ocr_rows(words_for(rows), 1)
            self.assertEqual(table["raw_matrix"], rows)
            suspect = next(c for c in table["cells"] if c["raw_text"] == value)
            self.assertIn("check_number_pair", suspect["review_flags"])


class MeasurementHeaderTests(unittest.TestCase):
    headings = ["Sample", "Time (s)", "Bias (mV)", "Count"]
    rows = [[f"L{i}", f"{i}.25", f"{i}.37", f"22{i}"] for i in range(6)]

    def sheet(self, *, title="Table 2. Device readings", labels=None, body=None,
              starts=(10, 187, 382, 493)):
        return (words_for([[title]], xs=(10,)) +
                words_for([labels or self.headings], top=35, xs=(10, 150, 340, 510)) +
                words_for(body or self.rows, top=60, xs=starts))

    def test_captioned_numeric_columns_can_use_different_alignment_from_their_headings(self):
        words = self.sheet()
        original = copy.deepcopy(words)
        diag = {}
        table, = _ocr_rows(words, 1, diagnostics=diag)
        self.assertEqual(table["raw_matrix"], [self.headings, *self.rows])
        self.assertEqual(diag["uncertain_headers"], [0])
        flagged = [(c["row"], c["column"]) for c in table["cells"] if "check_header_alignment" in c["review_flags"]]
        self.assertEqual(flagged, [(0, 1), (0, 2), (0, 3)])
        self.assertTrue(all(c["status"] == "unresolved" for c in table["cells"]))
        self.assertEqual([w for c in table["cells"] for w in c["word_records"]], words[4:])
        self.assertEqual(original, words)
        ordinary, = _ocr_rows(self.sheet(starts=(10, 150, 340, 510)), 1)
        self.assertNotIn("check_header_alignment", ordinary["review_summary"]["by_reason"])

    def test_ambiguous_headings_incomplete_data_and_prose_stay_out(self):
        for case in (
            {"title": "Contents"}, {"title": "Chapter 3"},
            {"starts": (10, 241, 382, 493)}, {"body": self.rows[:2]},
            {"labels": ["Name", "Distance", "Title", "Page"]},
            {"labels": ["Name", "Time (s)", "Group", "Note"]},
            {"body": [self.rows[0][:-1], *self.rows[1:]]},
            {"body": [[r[0], r[1], "some text", r[-1]] for r in self.rows]},
            {"body": [["Left", "first example", "other words", "right"] for _ in range(5)]},
        ):
            with self.subTest(case=case):
                self.assertEqual(_ocr_rows(self.sheet(**case), 1), [])
        shifted = self.sheet()
        shifted.extend(words_for([["L8", "3.33", "2.45", "222"]], top=210, xs=(10, 235, 382, 493)))
        self.assertEqual(_ocr_rows(shifted, 1), [])


class AdjacentCaptionTests(unittest.TestCase):
    right = [["Band", "Length", "Index"], ["Pink", "2.3", "45"],
             ["Violet", "1.09", "8"], ["Red", "0.5", "-22"], ["Tan", "3.1", "7"]]

    def sheet(self, caption="Table 2. Lengths", offset=0, right=None, x=530):
        return (words_for([["Table 1. Readings"]]) + words_for(TABLE, top=45)
                + words_for([[caption]], top=10 + offset, xs=(x,))
                + words_for(self.right if right is None else right, top=45 + offset,
                            xs=(x, x + 150, x + 300)))

    def test_nearby_distinct_captions_separate_grids_left_to_right(self):
        for caption, offset in (("Table 2. Lengths", 0), ("Tab. S2: Lengths", -8), ("表 2：长度", 12)):
            with self.subTest(caption=caption):
                words = self.sheet(caption, offset)
                left, right = _ocr_rows(list(reversed(words)), 1)
                self.assertEqual((left["raw_matrix"], right["raw_matrix"]), (TABLE, self.right))
                for table, name in ((left, "Table 1. Readings"), (right, caption)):
                    self.assertEqual(" ".join(w["raw_text"] for w in table["preceding_words"]), name)
                self.assertNotEqual(left["id"], right["id"])

    def test_blank_gutter_or_repeated_label_does_not_prove_two_tables(self):
        for label in ("", "Notes", "Table 2 shows the results.", "Table 1 (continued)",
                      "Tab. 01. Readings", "表 1：续表"):
            with self.subTest(label=label):
                table, = _ocr_rows(self.sheet(label), 1)
                self.assertEqual(table["raw_matrix"], [a + b for a, b in zip(TABLE, self.right)])

    def test_do_not_silently_discard_other_columns_or_intervening_words(self):
        # Even two captions cannot justify cutting through a heading, a unit or an extra reading.
        for extra in (words_for([["Sample measurements"]], top=28, xs=(455,)),
                      words_for([["42"]], top=82, xs=(450,))):
            self.assertFalse(any(t.get("preceding_words") for t in _ocr_rows(self.sheet() + extra, 1)))
        text_only = [self.right[0]] + [[row[0], "Short", "Long"] for row in self.right[1:]]
        table, = _ocr_rows(self.sheet(right=text_only), 1)
        self.assertEqual(len(table["raw_matrix"][0]), 6)

    def test_units_under_one_heading_stay_with_their_own_table(self):
        units = [self.right[0], ["", "(m)", "(s)"], *self.right[1:]]
        left, right = _ocr_rows(self.sheet(right=units), 1)
        self.assertEqual(left["raw_matrix"], TABLE)
        self.assertEqual(right["raw_matrix"], [["Band", "Length\n(m)", "Index\n(s)"], *self.right[1:]])

    def test_unclear_unit_line_can_stay_separate_without_fusing_the_tables(self):
        for fragment in ("Q)", "()", "[", "(9)", "—)"):
            with self.subTest(fragment=fragment):
                units = [self.right[0], ["", "(m)", fragment], *self.right[1:]]
                diag = {}
                left, right = _ocr_rows(self.sheet(right=units), 1, diagnostics=diag)
                self.assertEqual(left["raw_matrix"], TABLE)
                self.assertEqual(right["raw_matrix"][1], [None, "(m)", fragment])
                self.assertEqual(right["raw_matrix"][2:], self.right[1:])
                self.assertTrue(all("check_row_origin" in c["review_flags"] for c in right["cells"]))
                self.assertEqual(diag["uncertain_headers"], [1])
        for entry in ("31.4", "May", "6 kV"):
            values = [self.right[0], ["", "(m)", entry], *self.right[1:]]
            table, = _ocr_rows(words_for(values), 1)
            self.assertNotIn("check_row_origin", table["review_summary"]["by_reason"])

    def test_two_captions_do_not_join_independently_numbered_sentences(self):
        xs = (10, 90, 510, 590)
        titles = words_for([["Table S1. Scenes", "Table 2. Instructions"]], xs=(10, 510))
        texts = [[f"{i}.", "The team left that morning.", f"{i}.", "Choose the nearest town."]
                 for i in range(1, 7)]
        diag = {}
        self.assertFalse(_ocr_rows(titles + words_for(texts, xs=xs, top=45), 1, diagnostics=diag))
        self.assertEqual(diag["rejected_groups"]["possible_numbered_prose"], 1)
        labelled = [["ID", "Prompt", "No.", "Response"], *texts]
        measured = copy.deepcopy(texts)
        measured[2] = ["3.", "2.5", "3.", "3.5"]
        for records in (labelled, measured):
            table, = _ocr_rows(titles + words_for(records, xs=xs, top=45), 1)
            self.assertEqual(table["raw_matrix"], records)
        table, = _ocr_rows(words_for([["Table 2. Matched responses"]])
                            + words_for(texts, xs=xs, top=45), 1)
        self.assertEqual(table["raw_matrix"], texts)

    def paired(self):
        first = {"table_candidates": _ocr_rows(self.sheet(), 1), "image_size_pixels": [1000, 200], "dpi": 150}
        second = {"table_candidates": _ocr_rows(words_for(self.right, top=45, xs=(30, 180, 330)), 1),
                  "image_size_pixels": [1000, 400], "dpi": 300,
                  "region": {"side": "right", "origin_pixels": [1000, 0],
                             "bbox_pixels": [1000, 0, 2000, 400], "page_size_pixels": [2000, 400]}}
        for cell in second["table_candidates"][0]["cells"]:
            cell["bbox"] = [2 * x for x in cell["bbox"]]
        return first, second

    def test_right_crop_can_check_the_second_grid_without_shifting_a_row(self):
        first, second = self.paired()
        secondary = second["table_candidates"][0]
        secondary["raw_matrix"][1][1] = secondary["cells"][4]["raw_text"] = "2.8"
        secondary["cells"][7]["bbox"] = [2, 4, 12, 10]
        saved = copy.deepcopy(second)
        extra = []
        stats = compare_ocr_grids(first, second, unmatched_positions=extra)
        self.assertEqual(stats, {"compared_cells": 14, "different_cells": 1,
                                 "unmatched_cells": 16, "unmatched_check_cells": 1})
        self.assertEqual([(x["matrix"], x["row"], x["column"]) for x in extra], [(0, 2, 1)])
        self.assertEqual(second, saved)
        left, right = first["table_candidates"]
        self.assertFalse(any("check_reading" in cell for cell in left["cells"]))
        self.assertEqual(right["raw_matrix"], self.right)
        changed = right["cells"][4]
        self.assertEqual(changed["check_reading"]["matrix"], 0)
        self.assertEqual(changed["check_reading"]["raw_text"], "2.8")
        self.assertIn("check_ocr_difference", changed["review_flags"])

    def test_no_reassignment_for_ambiguous_crossing_or_unrelated_grids(self):
        for problem in ("fragment", "both_right", "over_cut", "partial_header", "no_side"):
            first, second = self.paired()
            left, right = first["table_candidates"]
            if problem == "fragment":
                second["table_detection"] = {"crossed_grids": [0]}
            elif problem == "both_right":
                left["cells"][0]["bbox"] = [550, 20, 560, 30]
            elif problem == "over_cut":
                right["cells"][0]["bbox"][0] = 480
            elif problem == "partial_header":
                del second["table_candidates"][0]["raw_matrix"][0]
            else:
                del second["region"]["side"]
            extra = []
            self.assertEqual(compare_ocr_grids(first, second, unmatched_positions=extra)["compared_cells"],
                             0, problem)
            self.assertEqual(len(extra), 15)


class IndependentTextColumnTests(unittest.TestCase):
    def test_facing_notes_with_a_partly_lost_margin_are_not_a_table(self):
        texts = ["We left the station on time.", "They travelled on the next train."]
        numbers = ["11)", "12)", "13)", "= 4 )", "dU a )", "= )", "17)", "18 )", "1 Ke} )", "20 )"]
        rows = [[f"{texts[i % 2]} ({1990+i}).", marker, f"{texts[1-i % 2]} ({2000+i})."]
                for i, marker in enumerate(numbers)]
        xs = (10, 360, 452)
        diag = {}
        self.assertEqual(_ocr_rows(words_for(rows, xs=xs), 1, diagnostics=diag), [])
        self.assertIn("possible_numbered_prose", diag["rejected_groups"])
        for altered in ("header", "reading", "few", "nonconsecutive", "margin"):
            candidate = copy.deepcopy(rows)
            if altered == "header":
                candidate.insert(0, ["Comment", "ID", "Statement"])
            elif altered == "reading":
                candidate[1][1] = "20.15 V"
            elif altered == "few":
                candidate = candidate[:5]
            elif altered == "margin":
                candidate[4][1] = "0.28)"
            else:
                for i, row in enumerate(candidate):
                    row[1] = f"{i * 3})"
            with self.subTest(altered=altered):
                table, = _ocr_rows(words_for(candidate, xs=xs), 1)
                self.assertEqual(table["raw_matrix"], candidate)

    def test_duplicate_section_titles_above_parallel_notes_allow_a_page_header(self):
        xs = (10, 96, 475, 570)
        heading = [["Newsletter", None, None, "Vol. 3 pp. 41-45"], ["Notes", None, "Notes", None]]
        rows = [[f"{i})", "The morning air was cold.", f"{10+i})" if i in (1, 6) else ")",
                 "We measured again at noon."] for i in range(1, 11)]
        for head in (heading, heading[1:]):
            self.assertFalse(_ocr_rows(words_for(head + rows, xs=xs), 1))
        for head in ([["Group A", None, "Group B", None]],
                     [["ID", "Comment", "Rank", "Statement"]]):
            table, = _ocr_rows(words_for(head + rows, xs=xs), 1)
            self.assertEqual(table["raw_matrix"], head + rows)

    def test_parenthesized_steps_are_list_markers_but_measurements_are_not(self):
        xs = (10, 84, 475)
        for marker in ("{})", "({})", "（{}）"):
            data = [["Procedure 2. Choose a station", "", "The sky was clear on arrival."]]
            data += [[marker.format(i), "Read the time on the sign.",
                      "" if i % 3 == 1 else "Several people were already waiting."] for i in range(1, 7)]
            self.assertFalse(_ocr_rows(words_for(data, xs=xs), 1))
            for row in data[1:]:
                row[2] = "44.7"
            self.assertTrue(_ocr_rows(words_for(data, xs=xs), 1))

    def test_two_numbered_lists_with_a_shared_heading_line(self):
        for swapped in (False, True):
            rows = [["Algorithm 3. Open the door", None, "We met early that morning.", None]]
            rows += [[f"{i}.", "Pick the right key.", f"{i})", "The weather was nice."] for i in range(1, 7)]
            if swapped:
                rows = [row[2:] + row[:2] for row in rows]
            xs = (10, 90, 350, 435)
            self.assertFalse(_ocr_rows(words_for(rows, xs=xs), 1))
            rows[0] = ["Rank", "Statement", "No.", "Comment"]
            self.assertTrue(_ocr_rows(words_for(rows, xs=xs), 1))
            rows[0] = ["Group A", None, "Group B", None]
            self.assertTrue(_ocr_rows(words_for(rows, xs=xs), 1))

    def test_unlabelled_list_heading_opposite_an_entire_sentence(self):
        for swapped in (False, True):
            data = [["Finding the town", None, "The park closed before noon."]]
            data += [[f"{i}.", "Follow the first path uphill.", "The team turned left again."]
                     for i in range(1, 7)]
            if swapped:
                data = [row[2:] + row[:2] for row in data]
            xs = (10, 425, 500) if swapped else (10, 85, 500)
            self.assertFalse(_ocr_rows(words_for(data, xs=xs), 1))
            # A caption, header or data column establishes independent evidence.
            self.assertTrue(_ocr_rows(words_for([["Table 4. Responses"]])
                                      + words_for(data, top=40, xs=xs), 1))
            data[0][0 if swapped else 2] = "Comments"
            self.assertTrue(_ocr_rows(words_for(data, xs=xs), 1))

    def test_a_single_sloped_title_cannot_form_two_rows(self):
        # An unrelated line farther up in the opposite column acts as the
        # first line anchor. The five words on the left share a baseline.
        words = words_for([["4.", "Lines", "of", "the report", "The lamps went out in the rain."]],
                          xs=(20, 36, 73, 92, 500))
        for word in words:
            x, y, right, bottom = word["bbox_pixels"]
            shift = -7 if x >= 500 else -2 if x == 36 or 92 <= x < 500 else 0
            word["bbox_pixels"] = [x, y + shift, right, bottom + shift]
        diag = {}
        self.assertEqual(_ocr_rows(words, 1, diagnostics=diag), [])
        self.assertEqual(diag["rejected_groups"]["overlapping_rows"], 1)
        # The same strings on distinct baselines are still eligible.
        for word in words[:5]:
            if word["raw_text"] in ("4.", "of"):
                word["bbox_pixels"][1] += 12
                word["bbox_pixels"][3] += 12
        table, = _ocr_rows(words, 1)
        self.assertEqual(table["raw_matrix"], [["Lines", "the report"], ["4.", "of"]])

    def test_damaged_list_is_missing_a_step_beside_a_paragraph_fragment(self):
        labels = ["Ns", "2", "3;", "4.", "Ds", "6."]
        steps = ["Read the sign above the gate."] * 3 + [None] + ["Check the time on your watch."] * 2
        notes = ["These were recorded on the same day.", None, "Few people were present.",
                 "From the street we", None, "The room became quiet again."]
        data = [list(row) for row in zip(notes, labels, steps)]
        xs = (10, 400, 475)
        diag = {}
        self.assertEqual(_ocr_rows(words_for(data, xs=xs), 1, diagnostics=diag), [])
        self.assertEqual(diag["rejected_groups"]["possible_numbered_prose"], 1)
        data[3][0] = "From the 12.4 mm interval"
        table, = _ocr_rows(words_for(data, xs=xs), 1)
        self.assertEqual(table["raw_matrix"], data)

    def test_list_title_sharing_a_line_with_unrelated_prose(self):
        steps = ["Read both notices at each station.", "Find a place to put your notes.",
                 "Record the time of the last train.", "Count the people leaving the platform.",
                 "Wait until the rain has stopped.", "Put the cards in the final box."]
        notes = ["Heavy traffic blocked this street.", None, "Damage was found in several places.",
                 "The lane became very narrow.", None, "Nobody left a note below the sign.",
                 "The light changed during the night."]
        for right, title in ((False, "Algorithm 3. Count visitors"), (True, "Procedure 2: Read the sign")):
            xs = (10, 400, 475) if right else (10, 80, 475)
            labels = [title, "1.", "2;", "3.", "4.", "5.", "6."]
            rows = [[note, label, step] if right else [label, step, note]
                    for note, label, step in zip(notes, labels, [None, *steps])]
            if right:
                rows[0][0] = "Traffic blocked the road near the"
            diag = {}
            self.assertEqual(_ocr_rows(words_for(rows, xs=xs), 1, diagnostics=diag), [])
            self.assertEqual(diag["rejected_groups"]["possible_numbered_prose"], 1)
            # Preserve labelled comparisons, a full notes column and measurements.
            for field in ("heading", "complete", "reading"):
                data = copy.deepcopy(rows)
                if field == "heading":
                    data[0] = ["Comments", "No.", "Steps"] if right else ["No.", "Steps", "Comments"]
                elif field == "complete":
                    for row in data:
                        row[0 if right else 2] = row[0 if right else 2] or "The sign appeared twice."
                else:
                    data[2][1 if right else 2] = "8.75"
                table, = _ocr_rows(words_for(data, xs=xs), 1)
                self.assertEqual(table["raw_matrix"], data)

    def test_aligned_reference_numbers_years_and_pages_do_not_become_five_columns(self):
        rows = [[f"[{i}]", "Leon, M.", "Optical measurements.", str(2010 + i), f"{i}: {11 + i}."]
                for i in range(5, 11)]
        rows[2][4] = "illegible"
        rows[0][0] = "x"
        words = words_for(rows, xs=(10, 87, 196, 405, 523))
        before = copy.deepcopy(words)
        self.assertFalse(_ocr_rows(words, 1))
        self.assertEqual(before, words)
        labelled = words_for([["Table 1. Prior studies"]]) + words_for(rows, top=40, xs=(10, 87, 196, 405, 523))
        self.assertEqual(_ocr_rows(labelled, 1)[0]["raw_matrix"], rows)
        data = [[r[0], "Light", "Trap", r[3], "10.32"] for r in rows]
        self.assertEqual(_ocr_rows(words_for(data, xs=(10, 90, 170, 280, 410)), 1)[0]["raw_matrix"], data)

    def test_two_lists_with_separate_numbering_and_damaged_margins(self):
        rows = [[f"{i}.", f"A total of {i} trials.", f"{i+1}.", "The sky remained clear."]
                for i in range(1, 9)]
        rows[0][0], rows[1][0], rows[3][0], rows[4][0] = "a", "Py", "", ""
        xs = (12, 82, 293, 368)
        self.assertFalse(_ocr_rows(words_for(rows, xs=xs), 1))
        rows[0][2] = "De"
        self.assertFalse(_ocr_rows(words_for(rows, xs=xs), 1))
        rows[0][2] = "2."
        numbered = [[r[0], "Hall", r[2], "Bridge"] for r in rows]
        self.assertTrue(_ocr_rows(words_for(numbered, xs=xs), 1))
        with_headers = [["ID", "Message", "Rank", "Comment"], *rows]
        self.assertTrue(_ocr_rows(words_for(with_headers, xs=xs), 1))

    def test_bibliography_with_damaged_page_locators_needs_a_nearby_heading(self):
        rows = [[f"{i}]", "Lane, T.", "Title of work.", str(2008 + i), "p?"] for i in range(1, 7)]
        data = words_for(rows, top=38, xs=(10, 82, 192, 402, 477))
        self.assertFalse(_ocr_rows(words_for([["Literature cited"]]) + data, 1))
        self.assertTrue(_ocr_rows(words_for([["Measurements"]]) + data, 1))
        self.assertTrue(_ocr_rows(words_for([["References"]]) + words_for([["Table 3"]], top=24) + data, 1))

    def test_plot_ticks_and_page_index_need_a_heading_and_corresponding_sequences(self):
        axes = [[str(i), "+", str(2 * i)] for i in range(60, 0, -10)]
        index = [[label, value] for label, value in zip(
            ("Map", "Mountain", "North", "River", "Storm", "West"), ("aS", "14", "22", "27", "36", "45"))]
        for tag, rows in (("Figure 4. Positions", axes), ("Index", index)):
            with self.subTest(tag=tag):
                heading = words_for([[tag]])
                self.assertFalse(_ocr_rows(heading + words_for(rows, top=38), 1))
                self.assertTrue(_ocr_rows(heading + words_for(rows, top=205), 1))
                self.assertTrue(_ocr_rows(words_for([["Table 8"]]) + words_for(rows, top=38), 1))
                readings = copy.deepcopy(rows)
                readings[2][-1] = "32.5"
                self.assertTrue(_ocr_rows(heading + words_for(readings, top=38), 1))

    def test_contents_heading_aligned_with_adjacent_prose_requires_a_page_sequence(self):
        prose = "The instrument was checked at every location."
        data = [[str(i), title, str(11 + 4 * i) if i > 1 else ""] for i, title in enumerate(
            ("Introduction", "Basics", "Records", "Methods", "Notes"), 1)]
        for a, b, x in (("Contents", prose, 10), (prose, "Table of Contents", 700)):
            with self.subTest(title=b):
                heading = words_for([[a, b]], xs=(10, 700))
                layout = dict(top=75, xs=(x, x + 110, x + 420))
                self.assertFalse(_ocr_rows(heading + words_for(data, **layout), 1))
                rows = copy.deepcopy(data)
                rows[-1][-1] = "5.8"
                self.assertTrue(_ocr_rows(heading + words_for(rows, **layout), 1))
                self.assertTrue(_ocr_rows(words_for(data, **layout), 1))

    def test_weak_outline_beside_prose_needs_independent_section_and_page_sequences(self):
        def extract(title, *, confidence=42, damage=False, last="43", prose=True):
            words = words_for([[title]])
            words[0]["confidence"] = confidence
            for i, page in enumerate(("7", "18", "28", "32", last)):
                section = str(i + 21)
                if damage and i in (0, 2):
                    page = "g" if i == 0 else "a"
                    if i == 2:
                        section = "3"
                row = [section, "Optical summary", page]
                if prose:
                    row.append("The instrument was checked on each visit.")
                pieces = words_for([row], top=45 + i * 25, xs=(10, 125, 475, 730))
                for part in pieces:
                    if part["raw_text"] in {"3", "g", "a"}:
                        part["confidence"] = confidence
                words.extend(pieces)
            return _ocr_rows(words, 1)

        for title, damage in (("C0ntents", False), ("Gontents", False), ("Contents", True)):
            with self.subTest(title=title):
                self.assertFalse(extract(title, damage=damage))
                for override in ({"last": "38.6"}, {"last": "46 V"}, {"last": "29"},
                                 {"confidence": 93}, {"prose": False}):
                    self.assertTrue(extract(title, damage=damage, **override), override)
        self.assertTrue(extract("Contests"))
        self.assertTrue(extract("Gontents", damage=True))

    def test_unreadable_single_heading_needs_rules_prose_and_both_margins(self):
        def page(*, ruled=True, heading=12, first="i", weak=29, end="72", repeated=True, opposite=True):
            words = words_for([["Summary"]], top=30)
            words[0]["confidence"] = heading
            if ruled:
                for y in (18, 49):
                    words.append({"raw_text": " ", "confidence": 92, "bbox_pixels": [5, y, 430, y + 2],
                                  "line": [1, 1, 1, 1]})
            for i, value in enumerate((first, "22", "37", "51", end)):
                label = "Preparation notes" if repeated else f"Sample {chr(65 + i)}"
                line = [str(i + 8), label, value]
                if opposite:
                    line.append("The next reading was logged on paper.")
                parts = words_for([line], top=64 + i * 25, xs=(12, 99, 352, 564))
                for part in parts:
                    if part["raw_text"] == first:
                        part["confidence"] = weak
                words.extend(parts)
            return _ocr_rows(words, 1)

        self.assertFalse(page())
        for option in ({"ruled": False}, {"opposite": False}, {"heading": 91}, {"weak": 95},
                       {"first": "mV"}, {"end": "12"}, {"end": "50.7"}, {"end": "68 mV"}, {"repeated": False}):
            self.assertTrue(page(**option), option)

    def test_figure_caption_does_not_discard_an_additional_reading_or_a_decimal(self):
        title = words_for([["Figure 3. Panel comparison"]])
        axes = [[str(i), "+", str(i * 2), "+"] for i in range(80, 0, -10)]
        axes[1][0], axes[3][0] = "78", "58"
        self.assertFalse(_ocr_rows(title + words_for(axes, top=42), 1))
        for j, value in ((3, "5"), (0, "1.7"), (1, "East")):
            values = copy.deepcopy(axes)
            values[2][j] = value
            found, = _ocr_rows(title + words_for(values, top=42), 1)
            self.assertEqual(found["raw_matrix"], values)

    def test_fragmented_neighbour_does_not_hide_a_contents_heading(self):
        heading = words_for([["Visitors", "used", "the printed map.", "Contents"]], xs=(10, 145, 245, 650))
        outline = [[str(i) + ")", name, str(10 * i)] for i, name in enumerate(
            ("Map", "North", "South", "East", "West"), 1)]
        self.assertFalse(_ocr_rows(heading + words_for(outline, top=72, xs=(650, 740, 1100)), 1))
        self.assertTrue(_ocr_rows(heading + words_for(outline, top=72, xs=(10, 95, 435)), 1))

    def page(self, *, right=False, caption="Table 6. Timing", data=TABLE, offset=True):
        x, paragraph = (405, 10) if right else (10, 405)
        grid = words_for([[caption]], top=10, xs=(x,)) + words_for(data, top=50, xs=(x, x + 94, x + 190))
        prose = []
        for y in ([52, 65, 87, 116, 138, 151] if offset else [50, 75, 125, 150]):
            prose += words_for([["Several more estimates are reported here."]], top=y, xs=(paragraph,))
        # A line split across OCR blocks has lost its middle words.
        prose += words_for([["The authors", "another estimate."]], top=100, xs=(paragraph, paragraph + 140))
        return grid + prose

    def test_captioned_readings_survive_broken_prose_in_the_other_column(self):
        for right, caption in ((False, "Table 6. Timing"), (True, "表 9 光学读数")):
            with self.subTest(right=right):
                words = self.page(right=right, caption=caption)
                original = copy.deepcopy(words)
                table, = _ocr_rows(words, 1)
                self.assertEqual(table["raw_matrix"], TABLE)
                self.assertTrue(all(c["status"] == "unresolved" for c in table["cells"]))
                kept = [w for cell in table["cells"] for w in cell["word_records"]]
                self.assertEqual(kept, words_for(TABLE, top=50, xs=(405, 499, 595) if right else (10, 104, 200)))
                self.assertEqual(words, original)

    def test_no_slicing_through_values_aligned_notes_or_a_second_caption(self):
        for page in (self.page(caption="Summary of results"), self.page(offset=False),
                     self.page() + words_for([["4.21"]], top=75, xs=(535,)),
                     self.page() + words_for([["Table 4. Background"]], top=10, xs=(405,)),
                     self.page() + words_for([["This crosses the gutter"]], top=181, xs=(248,))):
            with self.subTest(last=page[-1]):
                self.assertEqual(_ocr_rows(page, 1), [])

    def test_running_text_with_line_numbers_or_a_list_of_pages_is_not_data(self):
        index = [["Section", "Heading", "Page"], ["1", "Tests", "4"], ["2", "Timing", "16"],
                 ["3", "Comparison", "27"], ["4", "References", "33"]]
        self.assertEqual(_ocr_rows(self.page(data=index), 1), [])
        text = [["The next study", "examined", "the display."]] * 5
        self.assertEqual(_ocr_rows(self.page(data=text), 1), [])

    def test_detached_row_labels_must_not_silently_shift_measurements_to_the_left(self):
        for right in (False, True):
            x, paragraph = (450, 10) if right else (10, 450)
            caption = words_for([["Table 2. Light readings"]], top=10, xs=(x,))
            values = [["Time", "Bias", "Gain"], ["(s)", "(mV)", "(cd)"],
                      ["2.14", "3.15", "4.72"], ["0.20", "4.16", "0.33"], ["7.12", "8.52", "1.77"]]
            numbers = words_for(values, top=50, xs=(x + 75, x + 160, x + 245))
            labels = words_for([["Tile"], [""], ["Red"], ["Amber"], ["Blue"]], top=59, xs=(x,))
            prose = sum((words_for([["The operator repeated all of these measurements."]],
                                   top=y, xs=(paragraph,)) for y in range(50, 165, 14)), [])
            prose.extend(words_for([["This", "sample"]], top=75, xs=(paragraph, paragraph + 130)))
            with self.subTest(right=right):
                self.assertEqual(_ocr_rows(caption + numbers + labels + prose, 1), [])


class DigitShapeTests(unittest.TestCase):
    def test_broken_pairs_and_joined_measurements_keep_original_readings(self):
        from litsearch.ocr_symbols import check_symbols
        for text in ("11.2640.3", "11.26+£0.3", "26. 39 I+", "64.43W 37.69", "5213W 41.12",
                     "1.000.000", "12.0411", "64.43 W", "1.2 ± 0.3", "2.5 × 10", "10:20:30"):
            with self.subTest(text=text):
                cell = {"row": 1, "column": 1, "raw_text": text, "review_flags": [],
                        "word_records": [{"raw_text": text, "bbox_pixels": [0, 0, 40, 10]}]}
                check_symbols(cell, None)
                self.assertEqual(cell["raw_text"], text)
                self.assertEqual("check_number_pair" in cell["review_flags"],
                                 text in {"11.2640.3", "11.26+£0.3", "26. 39 I+", "64.43W 37.69", "5213W 41.12"})

    def _read(self, numbers, *, printed=None, joined=False):
        try:
            from PIL import Image, ImageDraw
        except ImportError:
            self.skipTest("Pillow is required for optical checks")
        rows = [["Shade", "Length", "Area"]] + [
            [f"Test{i}", text, str(i * 8)] for i, text in enumerate(numbers, 1)
        ]
        words = words_for(rows)
        before = copy.deepcopy(words)
        with Image.new("L", (450, 300), 255) as image:
            draw = ImageDraw.Draw(image)
            for word in words:
                x, y, _, _ = word["bbox_pixels"]
                if x != 160 or y == 10:
                    continue
                actual = (printed or numbers)[(y - 10) // 25 - 1]
                for digit in actual:
                    if digit == "1":
                        draw.line((x+2, y, x+2, y+9), fill=10)
                        draw.line((x, y+9, x+4, y+9), fill=10)
                    elif digit == "4":
                        draw.rectangle((x+3, y, x+4, y+9), fill=10)
                        draw.rectangle((x, y+4, x+4, y+5), fill=10)
                        draw.line((x, y, x, y+4), fill=10)
                    elif digit in ".,":
                        draw.rectangle((x, y+8, x+1, y+9), fill=10)
                    else:
                        draw.rectangle((x, y, x+4, y+9), outline=10)
                    if joined:
                        draw.line((x, y+8, x+5, y+8), fill=10)
                    x += 6
            table, = _ocr_rows(words, 1, image=image)
        self.assertEqual(words, before)
        self.assertEqual(table["raw_matrix"], rows)
        self.assertTrue(all(c["status"] == "unresolved" for c in table["cells"]))
        return [c["row"] for c in table["cells"] if "check_digit_shape" in c["review_flags"]]

    def test_strong_digit_disagreement_is_highlighted_even_at_high_confidence(self):
        from litsearch.document_review import _reading_notes, _review_order
        readings = ["10.0", "01.0", "40.0", "40.1", "00.4"]
        self.assertEqual(self._read(readings, printed=["10.0", "01.0", "10.0", "40.1", "00.4"]), [3])
        self.assertEqual(self._read(readings), [])
        self.assertEqual(_review_order(1, 1, ["check_digit_shape"]), 0)
        self.assertIn("字形", _reading_notes(["check_digit_shape"])[0])

    def test_one_other_cell_or_unseparated_marks_are_insufficient(self):
        self.assertEqual(self._read(["11.1", "40.0", "40.0", "00.4"],
                                    printed=["11.1", "10.0", "40.0", "00.4"]), [])
        self.assertEqual(self._read(["10,0", "01,0", "40,0", "40,0"],
                                    printed=["10,0", "01,0", "10,0", "40,0"], joined=True), [])


class ChineseOcrTests(unittest.TestCase):
    def test_integer_pairs_powers_and_questionable_prefixes_keep_the_literal_reading(self):
        rows = [["Note", "Value", "Limit", "Ratio", "Group"],
                ["D1", "5+6.0", "<7.1", "2.3 x 10-2", "3.2"],
                ["D2", "88 + 4.7", ">3.1", "6.4 x 103", "7.5"],
                ["D3", "81+64", "£4.82", "3 × 10°", "6.0"],
                ["D4", "13 ± 1.2", "$41.2", "0.7 x 10^3", "3.5"],
                ["D5", "3447.3", "11.3", "2.5 x 12", "—17.4"]]
        table, = _ocr_rows(words_for(rows, xs=(10, 145, 265, 432, 588)), 1)
        self.assertEqual(table["raw_matrix"], rows)
        flags = {c["raw_text"]: c["review_flags"] for c in table["cells"]}
        for s in ("5+6.0", "88 + 4.7", "81+64"):
            self.assertIn("check_number_pair", flags[s], s)
        self.assertIn("check_pair_pattern", flags["3447.3"])
        for s in ("2.3 x 10-2", "6.4 x 103", "3 × 10°"):
            self.assertIn("check_exponent", flags[s])
        for s in ("£4.82", "$41.2"):
            self.assertIn("check_bound_symbol", flags[s])
        self.assertIn("check_sign_shape", flags["—17.4"])
        for s in ("13 ± 1.2", "2.5 x 12", "0.7 x 10^3", "11.3", "3.2"):
            self.assertFalse(flags[s], s)

    def test_currency_without_comparators_does_not_trigger_a_limit_warning(self):
        rows = [["Site", "Price", "Count"], ["Lake", "$19.50", "11"],
                ["Map", "$21.04", "17"], ["Store", "£77.00", "51"]]
        table, = _ocr_rows(words_for(rows), 1)
        self.assertFalse(any("check_bound_symbol" in c["review_flags"] for c in table["cells"]))

    def test_detached_lower_stroke_is_local_evidence_even_if_text_reads_two(self):
        try:
            from PIL import Image, ImageDraw
        except ImportError:
            self.skipTest("Pillow is required for optical checks")
        from litsearch.document_review import _reading_notes, _review_order

        data = [["Place", "Width", "Depth"], ["A", "212.46", "1.0"],
                ["B", "<12.46", "3.0"], ["C", "279.30", "2.1"], ["D", ">31.28", "1.5"]]
        words = words_for(data)
        before = copy.deepcopy(words)
        with Image.new("L", (440, 140), 255) as im:
            draw = ImageDraw.Draw(im)
            for i, word in enumerate(w for w in words if w["raw_text"] in {row[1] for row in data[1:]}):
                x, y, _, _ = word["bbox_pixels"]
                draw.line([(x, y), (x + 5, y + 3), (x, y + 6)], fill=10)
                if i < 2:
                    draw.line((x, y+9, x+5, y+9), fill=10)
                if i == 3:
                    draw.line((x-10, y+9, x+25, y+9), fill=10)
                draw.rectangle((x+9, y, x+12, y+9), fill=15)
            table, = _ocr_rows(words, 1, image=im)
        self.assertEqual(words, before)
        self.assertEqual(table["raw_matrix"], data)
        checked = [c for c in table["cells"] if "check_bound_bar" in c["review_flags"]]
        self.assertEqual([c["raw_text"] for c in checked], ["212.46", "<12.46"])
        self.assertEqual(_review_order(1, 1, ["check_bound_bar"]), 0)
        self.assertIn("≥", _reading_notes(["check_bound_bar"])[0])
        plain, = _ocr_rows(words, 1)
        self.assertFalse(any("check_bound_bar" in c["review_flags"] for c in plain["cells"]))

    def test_degraded_numeric_symbols_are_flagged_without_rewriting_them(self):
        rows = [["编号", "长度 (cm)", "功率 (W)", "电压 (V)"],
                ["G01", "34.71 + 08", "7.13 =", "一 31. 34"],
                ["G02", "51.76 I+ 0.9", "43. 80 =", "+22.95"],
                ["G03", "71.78 士 0.1", "11.54 W", "+43.04"],
                ["G04", "17.05 ± 0.4", "56.79 W", "-23.04"],
                ["G05", "18.94 上 0.5", "58.60 W", "-26.04"]]
        table, = _ocr_rows(words_for(rows, xs=(10, 160, 392, 584)), 1)
        self.assertEqual(table["raw_matrix"], rows)
        flags = {c["raw_text"]: c["review_flags"] for c in table["cells"]}
        for value in ("34.71 + 08", "51.76 I+ 0.9", "71.78 士 0.1", "18.94 上 0.5"):
            self.assertIn("check_number_pair", flags[value], value)
        for value in ("7.13 =", "43. 80 ="):
            self.assertIn("check_unit_marker", flags[value], value)
        self.assertIn("check_sign_shape", flags["一 31. 34"])
        for value in ("17.05 ± 0.4", "11.54 W", "+43.04", "-23.04"):
            self.assertFalse(flags[value], value)

    def test_only_omit_inserted_spaces_between_nearby_han_words_on_one_line(self):
        words = words_for([["样品 编号", "长度 (cm)", "A 组"],
                           ["白色 陶瓷", "2.0", "8.1"],
                           ["青色 树脂", "2.1", "8.2"],
                           ["红色 滤片", "2.2", "8.3"],
                           ["蓝色 镜片", "2.3", "8.4"]])
        for word in words:
            if word["raw_text"] in {"编号", "陶瓷", "滤片", "镜片", "组", "(cm)"}:
                box = word["bbox_pixels"]
                shift = 8 if word["raw_text"] == "陶瓷" else 4
                box[0] -= shift
                box[2] -= shift
            if word["raw_text"] == "滤片":
                word["line"][-1] += 1
            if word["raw_text"] == "镜片":
                word["bbox_pixels"][1] += 5
                word["bbox_pixels"][3] += 5
        original = copy.deepcopy(words)
        table, = _ocr_rows(words, 1)
        self.assertEqual(table["raw_matrix"][0], ["样品编号", "长度 (cm)", "A 组"])
        self.assertEqual([row[0] for row in table["raw_matrix"][1:]],
                         ["白色陶瓷", "青色 树脂", "红色 滤片", "蓝色 镜片"])
        self.assertIn("word_records", table["cells"][0]["text_reconstruction"])
        self.assertNotIn("text_reconstruction", table["cells"][1])
        self.assertEqual([w["raw_text"] for w in table["cells"][3]["word_records"]], ["白色", "陶瓷"])
        self.assertEqual(words, original)

    def test_damaged_headers_and_split_decimal_pairs_are_flagged_without_changing_values(self):
        rows = [["编号", "长度 (cm", "功率 W)", "电压 (V)"],
                ["G01", "38. 64 + 0.7", "2.1", "4.50 V"],
                ["G02", "32.17 + 0. 7", "2.2", "4.51 V"],
                ["G03", "10. 3 ± 0.2", "2.3", "4.52 V"]]
        table, = _ocr_rows(words_for(rows), 3)
        self.assertEqual(table["raw_matrix"], rows)
        flags = {c["raw_text"]: c["review_flags"] for c in table["cells"]}
        for text in ("长度 (cm", "功率 W)"):
            self.assertIn("check_header_brackets", flags[text])
        self.assertFalse(flags["电压 (V)"])
        for text in ("38. 64 + 0.7", "32.17 + 0. 7"):
            self.assertIn("check_number_pair", flags[text])
        self.assertNotIn("check_number_pair", flags["10. 3 ± 0.2"])

    def test_serial_numbers_beside_unreadable_sentences_do_not_prove_a_grid(self):
        rows = [[str(i), "AAA", "text, unreadable."] for i in range(1, 6)]
        words = words_for(rows)
        for word in words:
            if not word["raw_text"].isdecimal():
                word["confidence"] = 0
        diag = {}
        self.assertEqual(_ocr_rows(words, 1, diagnostics=diag), [])
        self.assertEqual(diag["rejected_groups"].get("possible_numbered_prose"), 1)
        for row in rows:
            row[1] = "0.45"
        table, = _ocr_rows(words_for(rows), 1)
        self.assertEqual(table["raw_matrix"], rows)

    def test_a_list_can_be_on_either_side_of_unrelated_paragraph_lines(self):
        steps = ["Start each measurement at the same time.", "Select one value for each day.",
                 "Compare the", "Review the notes from the previous day.",
                 "Check the time displayed on the screen.", "Keep a copy of the final note."]
        notes = ["We reached the station by noon.", None, None,
                 "The signs had been moved inside.", None, "Many people left before the rain."]
        for right in (True, False):
            labels = ["1.", "Ze", "3:", "4.", "53", "6."] if right else [f"{n}." for n in range(1, 7)]
            rows = [[note, num, text] if right else [num, text, note]
                    for num, text, note in zip(labels, steps, notes)]
            xs = (10, 400, 470) if right else (10, 80, 470)
            words = words_for(rows, xs=xs)
            diag = {}
            self.assertEqual(_ocr_rows(words, 1, diagnostics=diag), [])
            self.assertEqual(diag["rejected_groups"].get("possible_numbered_prose"), 1)
            header = ["Notes", "No.", "Instruction"] if right else ["No.", "Instruction", "Notes"]
            for data in ([header, *rows], [r[:] for r in rows]):
                if len(data) == len(rows):
                    data[2][0 if right else 2] = "8.75"
                table, = _ocr_rows(words_for(data, xs=xs), 1)
                self.assertEqual(table["raw_matrix"], data)

    def test_dotted_list_beside_fragments_of_a_paragraph_is_not_a_table(self):
        items = ["Start each measurement at the same time.", "Select one value for each day.",
                 "Review the notes from the previous day.", "Check the time displayed on the screen."]
        notes = ["The sun had just come out.", "A", None, None]
        rows = [[f"{i}.", item, note] for i, (item, note) in enumerate(zip(items, notes), 2)]
        xs = (10, 100, 475)
        for split in (True, False):
            diag = {}
            self.assertEqual(_ocr_rows(words_for(rows, xs=xs, split=split), 1, diagnostics=diag), [])
            self.assertEqual(diag["rejected_groups"].get("possible_numbered_prose"), 1)
        for data in ([["No.", "Instruction", "Notes"], *rows],
                     [[i, item, str(2.5 + n)] for n, (i, item, _) in enumerate(rows)],
                     [[i, item, "Pass"] for i, item, _ in rows]):
            table, = _ocr_rows(words_for(data, xs=xs), 1)
            self.assertEqual(table["raw_matrix"], data)

    def test_faint_numbered_lines_can_lose_the_final_punctuation(self):
        rows = [[str(n), "aaa", "more faint text"] for n in range(8, 14)]
        words = words_for(rows)
        for w in words:
            if not w["raw_text"].isdecimal():
                w["confidence"] = 15
        self.assertEqual(_ocr_rows(words, 1), [])
        for w in words:
            w["confidence"] = 95
        self.assertEqual(_ocr_rows(words, 1)[0]["raw_matrix"], rows)

    def test_line_numbers_do_not_make_two_aligned_paragraphs_a_table(self):
        for left, right in (
            ("The quantities are reported on the following page.", "The text on this line continues the argument."),
            ("接下来将逐一讨论仪器窗口的位置。", "随后我们讨论了各个孔径的区别。"),
        ):
            for layout in ("one", "both", "trailing", "fifths"):
                with self.subTest(left=left, layout=layout):
                    rows = []
                    for i in range(9):
                        step = 5 if layout == "fifths" else 1
                        a, b = str(100 + i * step), str(100 + (i + 9) * step)
                        rows.append([a, left, right] if layout == "one" else
                                    [left, a, right, b] if layout == "trailing" else [a, left, b, right])
                    caption = [["Table 4 shows the recording device."]] if layout == "both" else []
                    words = words_for([*caption, *rows], xs=(10, 380, 780, 1150))
                    original = copy.deepcopy(words)
                    diag = {}
                    self.assertEqual(_ocr_rows(words, 1, diagnostics=diag), [])
                    self.assertIn("possible_numbered_prose", diag["rejected_groups"])
                    self.assertEqual(original, words)

    def test_short_fragments_and_incomplete_second_margin_preserve_the_printed_words(self):
        left = "Additional observations from the preceding pages"
        right = "The screen at the other end of the hall"
        for data in (
            [["146", left, right], ["147", left, right]],
            [[str(10 + i), left, str(20 + i) if i in (2, 3, 4, 6) else "", right] for i in range(8)],
        ):
            words = words_for(data, xs=(10, 80, 450, 530))
            original = copy.deepcopy(words)
            self.assertEqual(_ocr_rows(words, 1), [])
            self.assertEqual(words, original)

    def test_split_last_words_on_numbered_lines_are_still_prose(self):
        left = "Images on the first page were taken"
        right = "The description of the next reading"
        data = [[str(30 + 5 * i), left, str(70 + 5 * i), right, "" if i % 4 == 0 else "on screen"]
                for i in range(8)]
        data[2][0] = "4"
        xs = (10, 78, 430, 510, 825)
        words = words_for(data, xs=xs)
        diag = {}
        self.assertEqual(_ocr_rows(words, 1, diagnostics=diag), [])
        self.assertIn("possible_numbered_prose", diag["rejected_groups"])
        # A measurement, a complete extra column or unrelated numbering breaks this inference.
        for mode in ("measurement", "complete", "unrelated", "header"):
            with self.subTest(mode=mode):
                rows = copy.deepcopy(data)
                if mode == "measurement":
                    rows[1][-1] = "8.04"
                if mode == "complete":
                    for row in rows:
                        row[-1] = "Valid"
                if mode == "unrelated":
                    rows[4][2], rows[5][2], rows[6][2] = "25", "110", "205"
                if mode == "header":
                    rows.insert(0, ["A", "Description", "B", "Note", "State"])
                table, = _ocr_rows(words_for(rows, xs=xs), 1)
                self.assertEqual(table["raw_matrix"], [[x or None for x in row] for row in rows])

    def test_two_damaged_margins_still_need_a_single_run_of_line_numbers(self):
        left, right = "The lens was mounted near the far window", "Other readings included the light intensity"
        rows = [[left, a, right, b] for a, b in zip(
            "41 A2 43 44 45 40 a7 48".split(), "49 50 51 A2 53 54 a5 56".split(), strict=True
        )]
        for change, keep in (("", False), ("unit", True), ("number", True), ("shift", True),
                             ("new column", True), ("heading", True)):
            data = copy.deepcopy(rows)
            if change == "unit":
                data[1][1] = "42 kg"
            if change == "number":
                data[6][1] = "4.7"
            if change == "shift":
                for row in data:
                    if row[3].isdecimal():
                        row[3] = str(int(row[3]) + 20)
            if change == "new column":
                for row in data:
                    row[2] = "Section"
            if change == "heading":
                data.insert(0, ["Comment", "Before", "Explanation", "After"])
            words = words_for(data, xs=(10, 330, 415, 715))
            saved = copy.deepcopy(words)
            with self.subTest(change=change):
                diag = {}
                tables = _ocr_rows(words, 1, diagnostics=diag)
                self.assertEqual(bool(tables), keep)
                if not keep:
                    self.assertEqual(diag["rejected_groups"]["possible_numbered_prose"], 1)
                self.assertEqual(words, saved)

    def test_one_uncertain_line_number_in_a_three_line_prose_fragment(self):
        left, right = "The reading was taken in the hall.", "An observer placed the lamp on the right."
        for last, confidence, keep in (("v7", 41, False), ("v7", 91, True), ("v8", 30, True),
                                       ("17 V", 30, True), ("17.8", 30, True)):
            with self.subTest(last=last, confidence=confidence):
                rows = [[left, number, right] for number in ("15", "16", last)]
                words = words_for(rows, xs=(10, 350, 425))
                for w in words:
                    if w["raw_text"] == last:
                        w["confidence"] = confidence
                self.assertEqual(bool(_ocr_rows(words, 1)), keep)

    def test_numbered_text_guard_preserves_labelled_tables_and_actual_readings(self):
        left = "The description of the first part"
        right = "The explanation of the change in the display"
        for data in (
            [["No", "Description", "Comment"], *[[str(i), left, right] for i in range(8)]],
            [[str(i), left, f"{i}.53", right] for i in range(8)],
            [[str(i), left, str(i * i + 2), right] for i in range(8)],
            [[str(i), "Left", str(i + 8), "Right"] for i in range(8)],
        ):
            with self.subTest(first=data[0]):
                table, = _ocr_rows(words_for(data, xs=(10, 380, 780, 1150)), 1)
                self.assertEqual(table["raw_matrix"], data)


class CloseNumericColumnsTests(unittest.TestCase):
    def test_roman_label_is_enough_only_with_supporting_gutter_and_readings(self):
        rows, truth = self.compact(caption=False)
        for label in ("Table IV. Optical measurements", "Table 2b. Measurements", "Supplementary Table B.4"):
            with self.subTest(label=label):
                table, = _ocr_rows(words_for([[label]]) + rows, 1)
                self.assertEqual(table["raw_matrix"], truth)
        for label in ("Table VIX", "Table IV shows an example.", "Figure 2B. Other", "Table of Contents"):
            table, = _ocr_rows(words_for([[label]]) + rows, 1)
            self.assertEqual(len(table["raw_matrix"][0]), 3)

    @staticmethod
    def compact(*, caption=True, heading="Power (W)", gap=15):
        words = words_for([["Table 4. Optical measurements"]]) if caption else []
        data = [["Run", heading, "Angle", "Bias"],
                ["R01", "31.07", "16.2", "58.3"], ["R02", "8.66", "13.7", "42.5"],
                ["R03", "1.28", "33.4", "14.7"], ["R04", "45.13", "15.9", "61.3"]]
        for i, row in enumerate(data):
            left = 180 - 6 * len(row[1])
            right = 180 + gap
            words += words_for([row], top=40 + i * 25, xs=(10, left, right, 350))
        return words, data

    def test_repeated_gap_and_distinct_unit_heading_prevent_silent_column_shift(self):
        words, truth = self.compact()
        untouched = copy.deepcopy(words)
        grid, = _ocr_rows(words, 4)
        self.assertEqual(grid["raw_matrix"], truth)
        self.assertEqual(grid["status"], "unresolved")
        self.assertEqual(len(grid["cells"]), 20)
        self.assertIn("check_column_split", grid["cells"][1]["review_flags"])
        self.assertIn("check_column_split", grid["cells"][2]["review_flags"])
        self.assertEqual(grid["cells"][6]["raw_text"], "16.2")
        self.assertEqual(words, untouched)
        self.assertCountEqual([id(w) for c in grid["cells"] for w in c["word_records"]],
                              [id(w) for w in words if w["bbox_pixels"][1] >= 40])

    def test_two_unit_titles_and_many_pairs_isolate_a_damaged_reading(self):
        for bad, flag in (("TESS", "check_numeric_reading"), ("13;91", "check_number_format"),
                          ("1391", "check_decimal_separator")):
            with self.subTest(bad=bad):
                words = words_for([["Table 5. Observed values"]])
                rows = [["Run", "Length (cm)", "Rate (Hz)", "Angle"]]
                rows.extend([[f"R{i:02}", "31,51", bad if i in (3, 8) else "13,91", "43,65"]
                             for i in range(1, 11)])
                for i, row in enumerate(rows):
                    words += words_for([row], top=40 + 25 * i, xs=(10, 190 - 6 * len(row[1]), 205, 385))
                for w in words:
                    if w["raw_text"] == bad:
                        w["confidence"] = 15
                before = copy.deepcopy(words)
                table, = _ocr_rows(words, 1, min_confidence=0)
                self.assertEqual(words, before)
                self.assertEqual(table["raw_matrix"], rows)
                self.assertEqual([c["row"] for c in table["cells"] if flag in c["review_flags"]], [3, 8])
                self.assertEqual(table["review_summary"]["by_reason"]["check_column_split"], 2)
                self.assertTrue(all(c["status"] == "unresolved" for c in table["cells"]))

    def test_compact_heading_and_units_in_the_body_keep_the_final_column(self):
        words, truth = self.compact(heading="Power(W)")
        for w in words:
            if w["raw_text"] in {"31.07", "8.66", "1.28", "45.13"}:
                w["raw_text"] += "W"
        for row in truth[1:]:
            row[1] += "W"
        table, = _ocr_rows(words, 1)
        self.assertEqual(table["raw_matrix"], truth)
        self.assertEqual(table["review_summary"]["by_reason"]["check_column_split"], 2)
        for text in ("Power(3)", "Power()", "(W)"):
            with self.subTest(text=text):
                words, _ = self.compact(heading=text)
                for grid in _ocr_rows(words, 1):
                    self.assertNotIn("check_column_split", grid["review_summary"]["by_reason"])

    def test_no_damaged_pair_exception_for_ranges_or_too_few_anchors(self):
        for bad, count in (("13;91", 5), ("±13,91", 10), ("10–15", 10), ("ABC", 10)):
            with self.subTest(bad=bad, count=count):
                words = words_for([["Table 5. Observed values"]])
                rows = [["Run", "Length (cm)", "Rate (Hz)", "Angle"]]
                rows.extend([[f"R{i:02}", "31,51", bad if i == 3 else "13,91", "43,65"]
                             for i in range(1, count + 1)])
                for i, row in enumerate(rows):
                    words += words_for([row], top=40 + 25 * i, xs=(10, 190 - 6 * len(row[1]), 205, 385))
                for table in _ocr_rows(words, 1):
                    self.assertNotIn("check_column_split", table["review_summary"]["by_reason"])

    def test_close_heading_with_partly_unmerged_data_and_a_trailing_unit(self):
        words, truth = self.compact()
        for w in words:
            if w["raw_text"] == "33.4":
                w["bbox_pixels"][0] += 5
                w["bbox_pixels"][2] += 5
        for i, row in enumerate(truth[1:]):
            words += words_for([["V"]], top=65 + i * 25, xs=(226,))
            row[2] += " V"
        table, = _ocr_rows(words, 1)
        self.assertEqual(table["raw_matrix"], truth)
        self.assertEqual(table["cells"][-2]["word_records"][1]["raw_text"], "V")

    def test_native_title_can_support_units_but_cannot_turn_references_into_data(self):
        words, truth = self.compact()
        grid, = _ocr_rows(words, 1, raster_top=32)
        self.assertEqual(grid["raw_matrix"], truth)
        references = [[f"[{i}]", "Lee et al. A paper on optics.", str(2001 + i)] for i in range(5)]
        captioned = words_for([["Table 3. Prior work"]]) + words_for(references, top=40, xs=(10, 85, 430))
        self.assertFalse(_ocr_rows(captioned, 1, raster_top=32))
        self.assertTrue(_ocr_rows(captioned, 1))

    def test_separate_unit_headers_can_guide_a_tighter_gap_below(self):
        words, truth = self.compact(gap=17)
        angle = next(w for w in words if w["raw_text"] == "Angle")
        angle["bbox_pixels"][0] += 2
        angle["bbox_pixels"][2] += 2
        table, = _ocr_rows(words, 1)
        self.assertEqual(table["raw_matrix"], truth)
        self.assertIn("check_column_split", table["cells"][1]["review_flags"])
        # A separately printed uncertainty sign must block the proposed split.
        next(w for w in words if w["raw_text"] == "16.2")["raw_text"] = "±16.2"
        self.assertFalse(_ocr_rows(words, 1))

    def test_never_guess_a_split_from_the_numbers_alone(self):
        for flags in ({"caption": False}, {"heading": "Typical"}, {"gap": 7}):
            words, _ = self.compact(**flags)
            table, = _ocr_rows(words, 1)
            self.assertEqual(table["raw_matrix"][1][1], "31.07 16.2")
            self.assertIn("check_number_pair", table["cells"][4]["review_flags"])
            self.assertNotIn("check_column_split", table["review_summary"]["by_reason"])
        words, _ = self.compact()
        next(w for w in words if w["raw_text"] == "13.7")["raw_text"] = "±13.7"
        table, = _ocr_rows(words, 1)
        self.assertEqual(table["raw_matrix"][2][1], "8.66 ±13.7")

    def test_split_decimal_can_keep_a_trailing_unit_but_not_join_distant_digits(self):
        words = words_for([["Run", "Range", "Power"], ["A", "1", "27. 31 W"],
                           ["B", "2", "52. 23 W"], ["C", "3", "11. 35 W"]])
        last = [w for w in words if w["raw_text"] == "35"][0]
        last["bbox_pixels"][0] += 3
        last["bbox_pixels"][2] += 3
        table, = _ocr_rows(words, 3)
        self.assertEqual([r[-1] for r in table["raw_matrix"]], ["Power", "27.31 W", "52.23 W", "11. 35 W"])
        self.assertIn("check_split_decimal", table["cells"][5]["review_flags"])
        self.assertEqual([w["raw_text"] for w in table["cells"][5]["word_records"]], ["27.", "31", "W"])
        self.assertIn("check_number_format", table["cells"][-1]["review_flags"])


class HeaderContinuationTests(unittest.TestCase):
    def test_a_unit_in_the_leftmost_slot_can_indicate_a_missing_label_column(self):
        rows = [["Energy", "Noise", "Current"], ["(MWh)", "(dB)", "(mA)"],
                ["4.6", "13.2", "2.84"], ["7.2", "11.8", "1.96"], ["2.8", "10.4", "2.58"]]
        diag = {}
        table, = _ocr_rows(words_for(rows), 1, diagnostics=diag)
        self.assertEqual(table["raw_matrix"], rows)
        self.assertEqual(diag["uncertain_headers"], [0])
        self.assertTrue(all("check_row_origin" in c["review_flags"] for c in table["cells"]))
        rows[1] = ["(A)", "14.6", "3.14"]
        intact, = _ocr_rows(words_for(rows), 1)
        self.assertFalse(any("check_row_origin" in c["review_flags"] for c in intact["cells"]))

    def test_ambiguous_unit_band_is_not_relabelled_or_silently_counted_as_data(self):
        for damaged in ("(3)", "(4B)", "[5]"):
            words = words_for([["Panel", "Time", "Size", "Mass"], ["", damaged, "(cm)", "(g)"],
                               ["Amber", "6.1", "2.1", "5.0"], ["Pearl", "4.6", "8.0", "6.0"],
                               ["Indigo", "5.1", "9.1", "6.1"]])
            before = copy.deepcopy(words)
            diag = {}
            table, = _ocr_rows(words, 1, diagnostics=diag)
            self.assertEqual(table["raw_matrix"][1], [None, damaged, "(cm)", "(g)"])
            self.assertTrue(all("check_row_origin" in c["review_flags"] for c in table["cells"]))
            self.assertEqual(diag["uncertain_headers"], [0])
            self.assertEqual(before, words)
        # Parenthesized numbers alone can be genuine observations.
        words = words_for([["Plate", "Time", "Size", "Mass"], ["", "(3)", "(5)", "(9)"],
                           ["Blue", "2.1", "3.1", "1.4"], ["Red", "3.3", "8.2", "3.1"]])
        table, = _ocr_rows(words, 1)
        self.assertNotIn("check_row_origin", table["review_summary"]["by_reason"])

    def test_isolated_unit_on_a_tilted_header_keeps_its_original_box(self):
        rows = [["Tile", "Blue (dB)", "Red (dB)", "White (dB)"],
                ["Amber", "2.45", "0.33", "3.78"], ["Pearl", "6.12", "5.36", "0.23"],
                ["Jade", "7.77", "1.74", "9.63"]]
        words = words_for(rows)
        for word, dy in zip(words, (0, 1, 2, 3, 4, 5, 8)):
            word["bbox_pixels"][1] += dy
            word["bbox_pixels"][3] += dy
        original = copy.deepcopy(words)
        table, = _ocr_rows(words, 3)
        self.assertEqual(table["raw_matrix"], rows)
        self.assertEqual(table["cells"][3]["word_records"], words[5:7])
        self.assertEqual(words, original)
        for key, value in (("line", [1, 8, 1, 2]), ("raw_text", "4.52"),
                           ("bbox_pixels", [496, 24, 520, 34])):
            separate = copy.deepcopy(words)
            separate[6][key] = value
            for table in _ocr_rows(separate, 3):
                self.assertNotIn(separate[6], table["cells"][3]["word_records"])

    def test_adjacent_prose_cannot_steal_a_header_label_on_the_same_engine_line(self):
        rows = [["Tile", "Blue (ms)", "White (ms)"], *TABLE[1:]]
        words = words_for(rows, top=40)
        words[0]["bbox_pixels"] = [10, 43, 34, 53]
        words += words_for([["Tests were carried out in the morning."]], top=36, xs=(470,))
        table, = _ocr_rows(words, 1)
        self.assertEqual(table["raw_matrix"], rows)
        self.assertEqual(table["cells"][0]["word_records"], words[:1])

    def test_one_absent_unit_stays_unknown_without_shifting_all_data_rows(self):
        data = [["Blue", "4.2", "8.1", "0.4"], ["Red", "2.2", "8.4", "0.8"]]
        words = words_for([["Role", "Time", "Mass", "Size"], ["", "(s)", "", "[mm]"], *data])
        original = copy.deepcopy(words)
        table, = _ocr_rows(words, 2)
        self.assertEqual(table["raw_matrix"], [["Role", "Time\n(s)", "Mass", "Size\n[mm]"], *data])
        self.assertIn("check_missing_unit", table["cells"][2]["review_flags"])
        self.assertEqual(table["cells"][2]["word_records"], [words[2]])
        self.assertEqual(table["cells"][2]["bbox"], words[2]["bbox_pixels"])
        self.assertEqual(words, original)
        for invalid in (["", "(s)", "", "[]"], ["", "(s)", "1.0", "[mm]"]):
            table, = _ocr_rows(words_for([["Role", "Time", "Mass", "Size"], invalid, *data]), 2)
            self.assertEqual(table["raw_matrix"][1], [s or None for s in invalid])

    def test_split_roman_or_lettered_caption_does_not_shift_all_numbered_readings(self):
        data = [["Site", "Width (mm)", "Depth (m)", "Rate (%)", "Shift (s)"],
                ["Hill", "21.45", "67.1", "51.2", "10.3"], ["City", "1.12", "38.2", "8.5", "9.1"],
                ["West", "2.34", "4.02", "64.9", "13.6"]]
        xs = (10, 194, 339, 540, 690)
        for title in ("Table IV.", "Table 2b.", "Tab. B.4"):
            label = words_for([[title, "Comparison by site"]], xs=xs)
            words = label + words_for(data, top=35, xs=xs)
            original = copy.deepcopy(words)
            table, = _ocr_rows(words, 1)
            self.assertEqual(table["raw_matrix"], data)
            self.assertEqual(table["preceding_words"], label)
            self.assertIn("check_caption_boundary", table["cells"][0]["review_flags"])
            self.assertEqual(table["cells"][6]["raw_text"], "21.45")
            self.assertEqual(words, original)
        for prefix in (["Table IV", "shows an example."], ["Figure IV", "Comparison"], ["TABLE VIX.", "Value"]):
            other, = _ocr_rows(words_for([prefix, *data], xs=xs), 1)
            self.assertNotIn("preceding_words", other)
            self.assertEqual(other["raw_matrix"][1:], data)

    def test_caption_sentence_is_retained_separately_above_a_supported_unit_grid(self):
        title = ["Role", "Time", "Mass", "Size"]
        data = [["Blue", "4.2", "8.1", "0.4"], ["Red", "2.2", "8.4", "0.8"]]
        prefix = ["Comparison across three different", "", "samples.", ""]
        body = [prefix, title, ["", "(s)", "(g)", "(mm)"], *data]
        words = words_for([["Table 7"], *body])
        table, = _ocr_rows(words, 2)
        self.assertEqual(table["raw_matrix"][1:], data)
        self.assertEqual(table["preceding_words"], words[2:7])
        from litsearch.document_review import _review_rows
        self.assertIn("[表头上方] Comparison across three different samples.",
                      next(_review_rows({"tables": [table]}))[14])
        for seq in (body, [["Table 7"], ["Time and size", "", "Weight", ""], *body[1:]]):
            other, = _ocr_rows(words_for(seq), 2)
            self.assertNotIn("preceding_words", other)
            self.assertEqual(other["raw_matrix"][-2:], data)
            self.assertEqual(other["raw_matrix"][1], title)

    def test_broken_heading_marks_row_alignment_even_when_numbers_look_good(self):
        body = [["Blue", "3.2", "8.3", "7.8"], ["Red", "3.8", "4.4", "7.4"],
                ["Green", "4.7", "5.1", "8.6"]]
        words = words_for([["SEE", "u", "", ""], ["", "", "a", "a"], ["", "8)", "ke,", "(s5)"], *body])
        for w in words[:7]:
            w["confidence"] = 26
        diag = {}
        table, = _ocr_rows(words, 1, diagnostics=diag)
        self.assertEqual(table["raw_matrix"][3:], body)
        self.assertTrue(all("check_row_origin" in c["review_flags"] for c in table["cells"]))
        self.assertEqual(diag["uncertain_headers"], [0])
        for w in words:
            w["confidence"] = 98
        table, = _ocr_rows(words, 1)
        self.assertNotIn("check_row_origin", table["review_summary"]["by_reason"])

    def test_reading_pairs_in_first_row_warn_even_in_a_two_line_fragment(self):
        data = [["Jade", "49,08 + 0.50", "58.33 + 0.78", "54.84 - 0.12"],
                ["Amber", "25.51 + 0.48", "11.20 + 0.11", "11.18 + 0.25"]]
        diagnostics = {}
        table, = _ocr_rows(words_for(data), 1, diagnostics=diagnostics)
        self.assertEqual(table["raw_matrix"], data)
        self.assertEqual(diagnostics.get("uncertain_headers"), [0])
        self.assertTrue(all("check_row_origin" in c["review_flags"] for c in table["cells"]))

        split = ["Jade", "87. 61 + 0.90", "71. 09+0. 19", "74, 54 + 0.13"]
        split_table, = _ocr_rows(words_for([split, data[1]]), 1)
        self.assertTrue(all("check_row_origin" in c["review_flags"] for c in split_table["cells"]))
        self.assertEqual([w["raw_text"] for w in split_table["cells"][1]["word_records"]],
                         ["87.", "61", "+", "0.90"])

        for header in (["Filter", "Blue (nm)", "Green (nm)", "Red (nm)"],
                       ["Filter", "2018", "2022", "2025"],
                       ["Filter", "1.0 ± 0.3", "2.5", "3.0"]):
            with self.subTest(header=header):
                table, = _ocr_rows(words_for([header, *data]), 1)
                self.assertNotIn("check_row_origin", table["review_summary"]["by_reason"])

    def test_reading_fragment_with_one_lost_separator_needs_a_second_pair(self):
        body = [["Amber", "25.51 + 0.48", "11.20 + 0.11", "11.18 + 0.25"],
                ["Red", "29.34 + 0.51", "15.22 + 0.11", "18.18 + 0.25"]]
        for other, warn in (("16.31 + 054", True), ("3256 + 0.91", True),
                            ("2021–2024", False), ("3256", False), ("2.3 nm", False)):
            with self.subTest(other=other):
                data = [["Blue", "78.48 + 0.21", other, "4.3"], *body]
                table, = _ocr_rows(words_for(data), 1)
                self.assertEqual(data, table["raw_matrix"])
                self.assertEqual(all("check_row_origin" in c["review_flags"] for c in table["cells"]), warn)

    def test_overlapping_partial_rows_flag_affected_suffix_without_filling_blanks(self):
        data = [["Role", "Time", "Level", "Score"], ["Blue", "5.2", "16.2", "4.1"],
                ["Red", "2.1", "5.2", "3.4"], ["", "22.6 +", "3.3", "3.9"],
                ["Tan", "0.2", "", ""], ["Gray", "1.6", "3.9", "1.5"]]
        for distance in (7, 15, 25):
            with self.subTest(distance=distance):
                words = words_for(data)
                for word in words:
                    if word["bbox_pixels"][1] == 110:
                        for k in (1, 3):
                            word["bbox_pixels"][k] -= 25 - distance
                original = copy.deepcopy(words)
                diagnostics = {}
                table, = _ocr_rows(words, 1, diagnostics=diagnostics)
                self.assertEqual(table["raw_matrix"][3:5],
                                 [[None, "22.6 +", "3.3", "3.9"], ["Tan", "0.2", None, None]])
                self.assertEqual(words, original)
                for cell in table["cells"]:
                    self.assertEqual("check_row_boundary" in cell["review_flags"],
                                     distance == 7 and cell["row"] >= 3)
                expected = [{"matrix": 0, "from_row": 3}] if distance == 7 else []
                self.assertEqual(diagnostics.get("uncertain_rows", []), expected)
                self.assertNotIn("uncertain_headers", diagnostics)

    def test_warning_for_missing_unit_is_also_reported_for_physical_column_rules(self):
        from litsearch.ocr_layout import mark_review_items
        words = words_for([["Role", "Time", "Mass", "Size"], ["", "(s)", "(g)", "(cm)"],
                           ["Blue", "1.8", "3", "4"], ["Gold", "1.3", "7", "1"]])
        table, = _ocr_rows(words, 1)
        table["method"] = "ocr_captioned_rules"
        table["rule_evidence"] = {"column_cuts": [98, 248, 398]}
        cell = table["cells"][2]
        cell["raw_text"] = table["raw_matrix"][0][2] = "Mass"
        cell["word_records"] = cell["word_records"][:1]
        mark_review_items(table, 70)
        self.assertIn("check_missing_unit", cell["review_flags"])
        self.assertEqual(table["review_summary"]["by_reason"]["check_missing_unit"], 1)

    def test_parallel_paragraph_splits_a_single_line_of_measurements(self):
        # A slightly higher baseline at the other edge of the page splits
        # two adjacent numbers into a partial row and the rest into the next.
        body = [["Role", "Time", "Mass", "Size"], ["Red", "4.2", "8.1", "0.4"],
                ["Blue", "2.2", "8.4", "0.8"], ["Pink", "2.3", "8.8", "0.9"]]
        words = words_for(body, xs=(400, 540, 680, 820))
        left = words_for([["This paragraph belongs in a separate column."]], top=53)
        for word in words[10:12]:
            word["bbox_pixels"][1] -= 2
            word["bbox_pixels"][3] -= 2
        table, = _ocr_rows(left + words, 1)
        self.assertEqual(table["raw_matrix"], body)
        self.assertEqual([c["raw_text"] for c in table["cells"]
                          if "check_row_join" in c["review_flags"]], body[2])
        for word in words[10:12]:
            word["bbox_pixels"][1] -= 6
            word["bbox_pixels"][3] -= 6
        partial, = _ocr_rows(left + words, 1)
        self.assertEqual(partial["raw_matrix"][2:4],
                         [[None, None, "8.4", "0.8"], ["Blue", "2.2", None, None]])

    def test_a_separate_line_of_units_keeps_its_column_and_source_tokens(self):
        words = words_for([["Shade", "Time", "Bias"], ["", "(s)", "[mV]"], *TABLE[1:]])
        table, = _ocr_rows(words, 3)
        self.assertEqual(table["raw_matrix"], [["Shade", "Time\n(s)", "Bias\n[mV]"], *TABLE[1:]])
        cell = table["cells"][1]
        self.assertIs(cell["word_records"][0], words[1])
        self.assertIs(cell["word_records"][1], words[3])
        self.assertIn("check_wrapped_cell", cell["review_flags"])
        self.assertEqual(cell["bbox"], [160, 10, 184, 45])
        self.assertEqual(table["cells"][4]["row"], 1)

    def test_incomplete_numeric_and_named_rows_stay_separate(self):
        for second in (["", "(15)", "(3.5)"], ["", "(s)", "2.1"], ["Label", "(s)", "(mV)"],
                       ["", "(s)", "(mV]"], ["", "North", "East"]):
            with self.subTest(second=second):
                words = words_for([["Shade", "Time", "Bias"], second, *TABLE[1:]])
                table, = _ocr_rows(words, 3)
                self.assertEqual(table["raw_matrix"][1], [second[0] or None, *second[1:]])
                self.assertEqual(table["raw_matrix"][2:], TABLE[1:])

    def test_no_unit_merge_without_a_numeric_series_in_each_column(self):
        words = words_for([["Shade", "Time", "Bias"], ["", "(s)", "(mV)"],
                           ["R", "1.3", "high"], ["G", "7.9", "low"], ["T", "1.0", "5.2"]])
        table, = _ocr_rows(words, 3)
        self.assertEqual(table["raw_matrix"][1], [None, "(s)", "(mV)"])

    def test_one_lost_unit_must_stay_empty_and_visible_with_two_other_strong_anchors(self):
        words = words_for([["Role", "Time", "Mass", "Size"], ["", "()", "(g)", "[mm]"],
                           ["Blue", "1", "30", "20"], ["Red", "4", "55", "25"]])
        table, = _ocr_rows(words, 2)
        self.assertEqual(table["raw_matrix"][0], ["Role", "Time\n()", "Mass\n(g)", "Size\n[mm]"])
        self.assertEqual(table["raw_matrix"][1], ["Blue", "1", "30", "20"])
        self.assertIn("check_empty_unit", table["cells"][1]["review_flags"])
        self.assertEqual(table["cells"][1]["word_records"][-1]["raw_text"], "()")
        words = words_for([["Shade", "Time", "Bias"], ["", "()", "[mV]"], *TABLE[1:]])
        table, = _ocr_rows(words, 3)
        self.assertEqual(table["raw_matrix"][1], [None, "()", "[mV]"])

    def test_contents_on_one_side_and_independent_prose_on_the_other_do_not_form_a_table(self):
        for left in (True, False):
            rows = [["Contents", "", "", "A short note on this page"],
                    ["12", "Equipment", "7", "The light meter"], ["13", "Setup", "10", ""],
                    ["14", "Calibration", "15", "Optical filter"], ["15", "Appendix", "23", ""]]
            if not left:
                rows = [[row[-1], *row[:-1]] for row in rows]
            diagnostics = {}
            self.assertEqual(_ocr_rows(words_for(rows, xs=(8, 230, 450, 680)), 1, diagnostics=diagnostics), [])
            self.assertEqual(diagnostics["rejected_groups"]["possible_table_of_contents"], 1)
        # A genuine column heading called Contents with its own neighboring headings.
        words = words_for([["Contents", "Kind", "Count"], ["12", "Red", "3"],
                           ["13", "Amber", "6"], ["14", "Blue", "9"]])
        self.assertEqual(len(_ocr_rows(words, 1)), 1)


class ContentsTests(unittest.TestCase):
    def test_sparse_pages_below_a_full_contents_title_need_four_intact_pairs(self):
        labels = ["Labels", "In the sun", "The calendar", "Notation", "Local time", "Colour", "Lights"]
        for title in ("Table of contents", "目录", "Contents", None):
            for number, value in (("3", "19"), ("8", "19"), ("3", "7"),
                                  ("3", "23.4"), ("3", "19 kg")):
                sections = ["9", "2", number, "4", "5", "6", "7"]
                pages = [None, None, "8", value, "26", "39", None]
                rows = [list(r) for r in zip(sections, labels, pages)]
                words = words_for(rows, top=65, xs=(10, 110, 490))
                if title:
                    words += words_for([[title]])
                with self.subTest(title=title, number=number, value=value):
                    tables = _ocr_rows(words, 1)
                    if title in ("Table of contents", "目录") and number == "3" and value == "19":
                        self.assertEqual(tables, [])
                    else:
                        self.assertEqual(tables[0]["raw_matrix"], rows)

    def test_one_letter_after_a_page_like_number_only_warns_and_never_becomes_a_digit(self):
        for title, value, warn in (("Table of Contents", "2S", True), ("Contents", "2S", False),
                                   ("Table of Contents", "24.2", False), ("Table of Contents", "19 kg", False)):
            labels = ["Labels", "In the sun", "Calendar", "Notation", "Local time", "Colour", "Lights"]
            rows = [list(r) for r in zip("1 2 3 4 5) 6 7".split(), labels, [None, "4", "8", value, "26", "39", "48"])]
            words = words_for([[title]]) + words_for(rows, top=65, xs=(10, 110, 490))
            table, = _ocr_rows(words, 1)
            self.assertEqual(table["raw_matrix"], rows)
            for cell in table["cells"]:
                self.assertEqual("check_ocr_page_number" in cell["review_flags"], warn and cell["column"] == 2)

    def test_single_bad_section_number_beside_a_missing_folio_requires_strong_context(self):
        labels = ["Design", "Lens types", "Measurement", "Signals", "End notes"]

        def aligned(rows, heading=None):
            words = words_for(rows, top=65, xs=(10, 100, 440))
            if heading:
                words = words_for([[heading]]) + words
            return _ocr_rows(words, 1)

        for markers in (("4", "2", "3", "4", "5"), ("1", "734", "3", "4", "5")):
            rows = [list(r) for r in zip(markers, labels, ("", "12", "20", "28", "36"))]
            for label in ("Contents", "Table of Contents"):
                with self.subTest(markers=markers, label=label):
                    self.assertEqual(aligned(rows, label), [])
            for initial, amended in ((None, "20"), ("Contents", "20.4"),
                                     ("Contents", "20 kg"), ("Contents", "41")):
                rows[2][-1] = amended
                with self.subTest(initial=initial, amended=amended):
                    table, = aligned(rows, initial)
                    self.assertEqual(table["raw_matrix"][2][-1], amended)

    def test_second_pass_can_flag_a_damaged_first_entry_without_suppressing_the_grid(self):
        for edge, weak, rejected, warn in (("35", True, True, True), ("35", False, True, False),
                                           ("35", True, False, False), ("35.1", True, True, False),
                                           ("35 mm", True, True, False)):
            rows = [["i", "Lens", "th"], ["3)", "Setup", "14"], ["14", "Image", "21"],
                    ["15", "Light", "28"], ["16", "Notes", edge]]
            words = words_for([["Contents"], *rows], xs=(10, 130, 495))
            for item in words:
                if weak and item["raw_text"] in {"i", "th"}:
                    item["confidence"] = 54
            first = dict(table_candidates=_ocr_rows(words, 1), image_size_pixels=[650, 220], dpi=150)
            other = words_for([["Contents"], ["12", "Lens", "7"], ["13", "Setup", "14"],
                               ["14", "Image", "21"], ["15", "Light", "28"], ["16", "Notes", "35"]],
                              xs=(10, 130, 495))
            diag = {}
            self.assertFalse(_ocr_rows(other, 1, diagnostics=diag))
            second = dict(table_candidates=[], words=other, image_size_pixels=[650, 220], dpi=180,
                          table_detection=diag if rejected else {})
            compare_ocr_grids(first, second)
            actual, = first["table_candidates"]
            self.assertEqual(actual["raw_matrix"], rows)
            flagged = [c["column"] for c in actual["cells"] if "check_ocr_page_number" in c["review_flags"]]
            self.assertEqual(flagged, [2] * 5 if warn else [], (edge, weak, rejected))

    def test_only_other_ocr_read_the_contents_title_on_a_page_of_numbers(self):
        from litsearch.document_review import _page_overview

        rows = [[str(i + 1), label, str(10 + i * 4)]
                for i, label in enumerate(("Lens", "Calibration", "Lamp", "Guide", "Alignment"))]
        for heading, last, delta, warn in (("Contents", "26", 0, True), ("目 录", "26", 0, True),
                                           ("Table of Contents", "26", 0, True),
                                           ("Contents [g]", "26", 0, False), ("Results", "26", 0, False),
                                           ("Contents", "26", 600, False), ("Contents", "26.3", 0, False),
                                           ("Contents", "26 cm", 0, False)):
            data = [*rows[:-1], [*rows[-1][:2], last]]
            words = words_for([["Blur"], *data], xs=(10, 130, 490))
            other = words_for([[heading], *data], xs=(10, 130, 490))
            for word in other:
                word["bbox_pixels"] = [2 * (x + (delta if i % 2 == 0 else 0))
                                       for i, x in enumerate(word["bbox_pixels"])]
            first = dict(table_candidates=_ocr_rows(words, 1), image_size_pixels=[1200, 220], dpi=150)
            second = dict(table_candidates=[], words=other, image_size_pixels=[2400, 440], dpi=300)
            unchanged = copy.deepcopy(second)
            positions = []
            reverse = copy.deepcopy(first)
            compare_ocr_grids(first, second)
            compare_ocr_grids(second, reverse, unmatched_positions=positions)
            self.assertEqual(unchanged, second)
            self.assertEqual(first["table_candidates"][0]["raw_matrix"], data)
            for cells in [first["table_candidates"][0]["cells"], positions]:
                marked = [(c["row"], c["column"]) for c in cells if "check_ocr_page_number" in c["review_flags"]]
                self.assertEqual(marked, [(i, 2) for i in range(5)] if warn else [], (heading, last, delta))
            report = {"pages": [{"page": 1}], "tables": first["table_candidates"]}
            self.assertEqual("疑似目录" in next(_page_overview(report))[1], warn)

    def test_nested_sections_and_explicit_contents_labels_use_two_independent_sequences(self):
        for prefix in ("Table of Contents", "目 录"):
            for series in (["4.1.1", "4.1.2", "4.2.1", "4.2.2", "5.1.1"],
                           ["4. 1.1", "4. 1.2", "4. 2.1", "4. 2.2", "5.1.1"],
                           ["4.1", "4.2", "4.3", "4.4", "4.5"]):
                rows = [[s, t, str(12 + i * 3)] for i, (s, t) in enumerate(zip(
                    series, ("Setup", "Calibration", "Lenses", "Results", "Discussion")
                ))]
                for change, keep in (("30", False), ("30%", True), ("23.7", True), ("1", True)):
                    rows[-1][-1] = change
                    with self.subTest(prefix=prefix, series=series, change=change):
                        words = words_for([[prefix], *rows], xs=(10, 160, 490))
                        self.assertEqual(bool(_ocr_rows(words, 1)), keep)
        # Arbitrary decimals that do not advance section by section remain ambiguous.
        values = [["2.8", "Red", "5"], ["3.8", "Blue", "7"], ["4.8", "Green", "9"]]
        table, = _ocr_rows(words_for([["Table of Contents"], *values], xs=(10, 160, 490)), 1)
        self.assertEqual(table["raw_matrix"], values)

    def test_trailing_section_punctuation_and_one_damaged_hierarchy_marker(self):
        for bad, retain in (("1.2.2.", False), ("1.2:2", False), ("1,2.2", False),
                            ("1.22%", True), ("-1.22", True), ("1,22", True), ("1:22", True)):
            sections = ["1.1.1.", "1.1.2.", "1.2.1.", bad, "2.1.1.", "2.1.2."]
            items = zip(sections, ("Setup", "Lamp", "Mirror", "Lens", "Focus", "Results"), strict=True)
            grid = [[label, name, str(10 + i * 3)] for i, (label, name) in enumerate(items)]
            with self.subTest(label=bad):
                words = words_for([["Contents"], *grid], xs=(10, 160, 480))
                self.assertEqual(bool(_ocr_rows(words, 1)), retain)
        data = [["1.1", "Setup", "8"], ["1.2", "Lamp", "15"], ["2.1", "Beam", "32"],
                ["2.2", "Lens", "42"], ["3.1", "Results", "48."]]
        for last, retain in (("48.", False), ("48.1", True), ("48 g", True), ("48%", True)):
            data[-1][-1] = last
            self.assertEqual(bool(_ocr_rows(words_for([["Contents"], *data], xs=(10, 160, 480)), 1)), retain)

    def test_ordered_sections_across_a_wide_margin_are_not_measurements(self):
        labels = ["Introduction", "Materials", "Setup", "Calibration", "Notes", "Appendix"]
        for ids in (["3.1", "3.2", "3.3", "4.1", "4.2", "4.3"],
                    [f"Part {i}" for i in range(6, 12)], [f"第 {i} 章" for i in range(6, 12)],
                    ["6.", "7.", "8.", "9.", "10.", "11."], ["6", "7", "", "9", "10", "11"]):
            for heading in ("目 录", "Table of contents"):
                with self.subTest(heading=heading, ids=ids):
                    data = [[idx, name, str(10 + i * 2)] for i, (idx, name) in enumerate(zip(ids, labels))]
                    words = words_for([["Table 4"], [heading]]) + words_for(data, xs=(10, 143, 540), top=94)
                    diagnostics = {}
                    self.assertEqual(_ocr_rows(words, 1, diagnostics=diagnostics), [])
                    self.assertEqual(diagnostics["rejected_groups"]["possible_table_of_contents"], 1)

    def test_section_like_numbers_do_not_remove_unit_data_or_an_explicit_count_column(self):
        rows = [["3.1", "Blue", "17"], ["3.2", "Green", "29"], ["3.3", "Orange", "34"],
                ["4.1", "Gray", "50"], ["4.2", "Yellow", "51"]]
        for last, first, gap, title in (("56 kg", "4.3", 480, "Contents"), ("53.5", "4.3", 480, "Contents"),
                                        ("57", "4.3", 480, "Summary"), ("1", "4.3", 480, "Contents"),
                                        ("57", "4.3", 198, "Contents"), ("57", "-4.3", 480, "Contents")):
            data = rows + [[first, "Pink", last]]
            grid, = _ocr_rows(words_for([[title], *data], xs=(10, 122, gap)), 1)
            self.assertEqual(grid["raw_matrix"], data)
        for label in ("Count", "数量", "Mass (g)"):
            data = [["ID", "Color", label]] + [[str(i), name, x] for i, (_, name, x) in enumerate(rows, 1)]
            grid, = _ocr_rows(words_for([["Contents"], *data], xs=(10, 122, 480)), 1)
            self.assertEqual(grid["raw_matrix"], data)
            self.assertFalse(any("check_ocr_page_number" in c["review_flags"] for c in grid["cells"]))
        # A column of real decimal readings does not reset like chapter numbers.
        for idx, row in enumerate(rows):
            row[0] = f"3.{idx + 1}"
        grid, = _ocr_rows(words_for([["Contents"], *rows], xs=(10, 122, 480)), 1)
        self.assertEqual(grid["raw_matrix"], rows)

    def test_ambiguous_decimals_beside_a_page_margin_preserve_words_and_warn_only_at_right(self):
        labels = ("Bench", "Frame", "Light", "Calibration", "Notes", "Image")
        rows = [[f"3.{i + 1}", label, str(10 + 2 * i)] for i, label in enumerate(labels)]
        for title, edge, last, warn in (("Contents", 490, "22", True),
                                        ("Contents", 490, "22]", True),
                                        ("Contents", 490, "22.7", False),
                                        ("Contents", 490, "22 kg", False),
                                        ("Contents", 490, "22%", False),
                                        ("Contents", 490, "-22", False),
                                        ("Contents", 288, "22", False),
                                        ("Summary", 490, "22", False)):
            with self.subTest(title=title, edge=edge, last=last):
                rows[-1][-1] = last
                words = words_for([[title], *rows], xs=(10, 145, edge))
                before = copy.deepcopy(words)
                table, = _ocr_rows(words, 1)
                self.assertEqual(table["raw_matrix"], rows)
                self.assertEqual(words, before)
                affected = [(c["row"], c["column"]) for c in table["cells"]
                            if "check_ocr_page_number" in c["review_flags"]]
                self.assertEqual(affected, [(i, 2) for i in range(len(rows))] if warn else [])

    def test_distinct_contents_heading_and_one_garbled_folio_beside_running_text(self):
        items = [[str(12 + n), label, str(7 * n + 7)]
                 for n, label in enumerate(("Equipment", "Setup", "Calibration", "Data", "Appendix"))]
        for side in ("left", "right"):
            snippets = ["", "The reading", "The", "Blue", ""]
            mixed = [([s, *item] if side == "left" else [*item, s]) for item, s in zip(items, snippets)]
            title = ["", "Contents"] if side == "left" else ["Contents"]
            self.assertEqual(_ocr_rows(words_for([title, *mixed]), 1), [])
            mixed[2][0 if side == "left" else -1] = "3.7"
            kept, = _ocr_rows(words_for([title, *mixed]), 1)
            self.assertEqual(kept["raw_matrix"][2][0 if side == "left" else -1], "3.7")
        for text, confidence, expected in (("1g", 22, 0), ("1g", 92, 1), ("1 g", 22, 1),
                                            ("2.9g", 22, 1), ("2kg", 22, 1), ("-7", 22, 1)):
            items[0][2] = text
            words = words_for([["Contents"], *items])
            words[3]["confidence"] = confidence
            self.assertEqual(len(_ocr_rows(words, 1)), expected, text)

    def test_distant_page_numbers_still_identify_contents_when_section_numbers_are_garbled(self):
        data = [["Q", "Introduction", ""], ["aa", "Materials", "11"], ["xz", "Results", "11"],
                ["AS", "Discussion", "24"], ["x", "Appendix", "50"]]
        for title in ("Contents", "目 录"):
            self.assertEqual(_ocr_rows(words_for([[title], *data], xs=(10, 110, 490)), 1), [])
        for change in ("12.8", "27 cm", "-27", "2"):
            case = copy.deepcopy(data)
            case[3][-1] = change
            result, = _ocr_rows(words_for([["Contents"], *case], xs=(10, 110, 490)), 1)
            case[0][2] = None
            self.assertEqual(result["raw_matrix"], case)
        # Without a contents heading, intact identifiers and counts are plausible data.
        data[0][2] = "4"
        result, = _ocr_rows(words_for([["Group", "Label", "Count"], *data], xs=(10, 110, 490)), 1)
        self.assertEqual(result["raw_matrix"][1:], data)

    def test_a_missing_page_heading_with_noisy_text_needs_strong_support(self):
        rows = [["X", "abc", ""], ["Y", "def", "8"], ["Z", "ghi", "22"],
                ["T", "jkl", "35"], ["A", "mno", "56"]]
        for high, close, expected in ((False, False, 0), (True, False, 1), (False, True, 1)):
            data = words_for(rows, xs=(10, 110, 185 if close else 490))
            for w in data:
                if not high and not w["raw_text"].isdecimal():
                    w["confidence"] = 18
            self.assertEqual(len(_ocr_rows(data, 1)), expected)

    def test_numbered_contents_survive_missing_pages_and_misread_digits(self):
        rows = [["18", "Setup", "4"], ["19", "Overview", "8"], ["20", "Weather", "17"],
                ["21", "Results", "22"], ["22", "Summary", "29"]]
        for column, errors in ((2, ("",)), (0, ("IE", "IS")), (2, ("x", "“4")),
                               (0, ("18.", "19b")), (2, ("4:",))):
            damaged = copy.deepcopy(rows)
            for i, text in enumerate(errors):
                damaged[i][column] = text
            for heading in ("Contents", "目 录", "Table of Contents"):
                with self.subTest(column=column, errors=errors, heading=heading):
                    diagnostics = {}
                    words = words_for([["Table 1"], [heading], *damaged])
                    self.assertEqual(_ocr_rows(words, 1, diagnostics=diagnostics), [])
                    self.assertEqual(diagnostics["rejected_groups"]["possible_table_of_contents"], 1)

    def test_contents_with_a_low_confidence_index_and_bad_folio_on_the_same_line(self):
        rows = [["12", "Introduction", "7"], ["B", "Materials", "“4"], ["4", "Results", "Py)"],
                ["15", "Discussion", "28"], ["16", "Appendix", "35"]]
        for heading, confidence, replacement, keep in (
            ("Contents", 46, "35", False), ("目 录", 46, "35", False),
            ("Contents", 96, "35", True), ("Readings", 46, "35", True),
            ("Contents", 46, "35 V", True), ("Contents", 46, "25", True),
        ):
            with self.subTest(heading=heading, confidence=confidence, last=replacement):
                data = copy.deepcopy(rows)
                data[-1][-1] = replacement
                words = words_for([["Table 1"], [heading], *data])
                for word in words:
                    if word["raw_text"] == "4":
                        word["confidence"] = confidence
                self.assertEqual(bool(_ocr_rows(words, 1)), keep)

    def test_distant_folios_with_weak_tokens_need_a_caption_and_no_measurements(self):
        rows = [["12", "Introduction", "7"], ["B", "Methods", "I4"], ["I", "Observations", "2"],
                ["S", "Discussion", "28"], ["16", "Appendix", "35"]]
        for title, confidence, end, x, keep in (
            ("Contents", 38, "35", 480, False), ("目 录", 38, "35", 480, False),
            ("Contents", 97, "35", 480, True), ("Summary", 38, "35", 480, True),
            ("Contents", 38, "35.2", 480, True), ("Contents", 38, "35 s", 480, True),
            ("Contents", 38, "35", 215, True), ("Contents", 38, "-35", 480, True),
            ("Contents", 38, "10", 480, True),
        ):
            with self.subTest(title=title, confidence=confidence, end=end, x=x):
                case = copy.deepcopy(rows)
                case[-1][-1] = end
                words = words_for([["Table 4"], [title], *case], xs=(10, 120, x))
                next(w for w in words if w["raw_text"] == "I4")["confidence"] = confidence
                diagnostics = {}
                self.assertEqual(bool(_ocr_rows(words, 1, diagnostics=diagnostics)), keep)
                if not keep:
                    self.assertEqual(diagnostics["rejected_groups"]["possible_table_of_contents"], 1)

    def test_damaged_contents_margins_need_independent_intact_pairs(self):
        def check(left, right, keep, *, confidence=37, label="Contents", margin=440):
            rows = list(map(list, zip(left.split(), ["Design", "Lens", "Control", "Camera", "Image"],
                                      right.split(), strict=True)))
            words = words_for([[label], *rows], xs=(10, 100, margin))
            for w in words:
                if w["raw_text"] in {"b8", "a5", "ll", "1l", "l7"}:
                    w["confidence"] = confidence
            diag = {}
            result = _ocr_rows(words, 1, diagnostics=diag)
            if keep:
                self.assertEqual(result[0]["raw_matrix"], rows)
            else:
                self.assertFalse(result)
                self.assertEqual(diag["rejected_groups"]["possible_table_of_contents"], 1)

        check("b8 9 10 11 12", "a5 10 11 17 23", False)
        check("b8 9 10 11 12", "a5 10 11 17 23", True, confidence=91)
        check("b8 9 10 11 12", "a5 10 11 17 23", True, margin=188)
        check("b8 9 10 11 12", "a5 10 11 17 23", True, label="Totals")
        check("ID 9 10 11 12", "Run 10 11 17 23", True)
        check("8 9 ll 11 12", "5 10 1l l7 23", False, label="目 录")
        check("8 9 ll 11 12", "5 10 1l l7 23", True, confidence=82)
        check("8 9 ll 11 12", "5 10 1l l7 23.1", True)
        check("8 9 ll 11 12", "5 10 1l l7 23L", True)
        check("8 9 ll 11 12", "5 10 1l l7 7", True)
        check("8 9 ll 11 15", "5 10 1l l7 23", True)

    def test_low_confidence_trailing_bracket_is_not_a_unit_or_an_inferred_page_number(self):
        rows = [["12", "Introduction", "7"], ["13", "Methods", "14"], ["14", "Results", "21"],
                ["15", "Discussion", "28"], ["16", "Appendix", "30)"]]
        for last, keep in (("30)", False), ("30 kg", True), ("30%", True), ("30 V", True)):
            rows[-1][-1] = last
            words = words_for([["Contents"], *rows], xs=(10, 100, 460))
            words[-1]["confidence"] = 24
            self.assertEqual(bool(_ocr_rows(words, 1)), keep)

    def test_contents_with_a_note_and_incomplete_rows_needs_independent_page_evidence(self):
        def check(heading, *, keep, second="2", end="5", last="36", confidence=95, margin=490):
            data = [list(row) for row in zip(("1", second, "3", "4", end),
                    ("Mapping", "Station logs", "Selection", "Filters", "Review"), ("", "", "20", "28", last))]
            words = words_for([[heading], ["Additional descriptions appear below."]])
            words.extend(words_for(data, top=76, xs=(10, 130, margin)))
            for word in words:
                if word["raw_text"] == "Z":
                    word["confidence"] = confidence
            original = copy.deepcopy(words)
            diag = {}
            result = _ocr_rows(words, 1, diagnostics=diag)
            self.assertEqual(words, original)
            self.assertEqual(bool(result), keep)
            if not keep:
                self.assertEqual(diag["rejected_groups"].get("possible_table_of_contents"), 1)

        for title in ("Supplementary Table of Contents", "SUPPLEMENTAL TABLE OF CONTENTS",
                      "补充材料目录", "目录", "Contents"):
            with self.subTest(title=title):
                check(title, keep=False)
                check(title, keep=False, second="Z", confidence=25)
                check(title, keep=True, second="Z", confidence=92)
                check(title, keep=True, second="Z", confidence=25, end="7")
                check(title, keep=True, second="Z", confidence=25, margin=252)
                check(title, keep=True, last="36.7")
                check(title, keep=True, last="36 g")
        for heading in ("Supplementary Table 1", "Contents [g]", "Water contents", "Supplementary Contents"):
            with self.subTest(heading=heading):
                check(heading, keep=True)

    def test_measurements_below_a_contents_title_are_not_page_numbers(self):
        for readings in (("4.2", "8.0", "17.3", "22", "29"),
                         ("4", "8", "17", "22", "29 kg"),
                         ("4", "8", "17.5", "22", "29"),
                         ("NA", "NA", "17", "22", "12")):
            rows = [[str(i + 18), label, readings[i]]
                    for i, label in enumerate(("Red", "Green", "Pink", "Blue", "Yellow"))]
            words = words_for([["Table 1"], ["Contents"], *rows])
            table, = _ocr_rows(words, 1)
            self.assertEqual(table["raw_matrix"], rows)

    def test_clipped_contents_label_can_warn_but_never_drop_or_change_entries(self):
        data = [[str(i + 1), title, str(4 * i + 12)]
                for i, title in enumerate(("Methods", "Light", "Costs", "Notes", "Appendix"))]
        for heading, last, warn in (("ontents", "28", True), ("of Contents", "28", True),
                                    ("Water contents", "28", False), ("Results", "28", False),
                                    ("ontents", "28.1", False), ("ontents", "28 g", False)):
            with self.subTest(heading=heading, last=last):
                data[-1][-1] = last
                table, = _ocr_rows(words_for([[heading], *data], xs=(10, 130, 520)), 1)
                self.assertEqual(table["raw_matrix"], data)
                flagged = [c["column"] for c in table["cells"] if "check_ocr_page_number" in c["review_flags"]]
                self.assertEqual(flagged, [2] * 5 if warn else [])

    def test_one_faint_numbered_marker_below_a_separate_contents_heading(self):
        data = [["1", "Plan", None], ["2Z", "Notes", "12"], ["3", "Schedule", "19"],
                ["4", "Pictures", "27"], ["5", "Appendix", "30"]]
        for confidence, heading, last, keep in ((18, "Contents", "30", False), (92, "Contents", "30", True),
                                                 (18, "Contents", "30 g", True), (18, "Totals", "30", True)):
            data[-1][-1] = last
            words = words_for([[heading], ["Additional descriptions appear below."]])
            words.extend(words_for(data, top=76, xs=(10, 130, 520)))
            next(w for w in words if w["raw_text"] == "2Z")["confidence"] = confidence
            result = _ocr_rows(words, 1)
            self.assertEqual([t["raw_matrix"] for t in result], [data] if keep else [])

    def test_index_like_data_needs_an_explicit_contents_heading(self):
        rows = [["1", "Red", "15"], ["2", "Green", "27"], ["3", "Blue", "32"]]
        for heading in ("Totals", "esc", "Contents [g]"):
            table, = _ocr_rows(words_for([[heading], *rows]), 1)
            self.assertEqual(table["raw_matrix"], rows)

    def test_parallel_contents_with_one_missing_title_remains_a_list(self):
        rows = [["Contents", "", "", "A short note on this page"],
                ["12", "Equipment", "7", "The light meter"], ["13", "Setup", "10", ""],
                ["14", "", "15", "Optical filter"], ["15", "Appendix", "23", "Blue"]]
        diagnostics = {}
        self.assertEqual(_ocr_rows(words_for(rows, xs=(8, 230, 450, 680)), 1, diagnostics=diagnostics), [])
        self.assertEqual(diagnostics["rejected_groups"]["possible_table_of_contents"], 1)


class OcrLayoutTests(unittest.TestCase):
    def test_numbered_prose_with_a_damaged_period_and_broken_neighbour(self):
        rows = [["3:", "Observe the position of the dial twice.", "This describes the neighbouring case."],
                ["4.", "Wipe the instrument with a clean cloth.", "another instrument."],
                ["5.", "Confirm the result with a second reader.", ""]]
        for tokens in (("3:", "5."), ("3.", "5;")):
            rows[0][0], rows[2][0] = tokens
            self.assertEqual(_ocr_rows(words_for(rows, xs=(5, 65, 440)), 1), [])
            rows[1][-1] = "31.7"
            kept, = _ocr_rows(words_for(rows, xs=(5, 65, 440)), 1)
            self.assertEqual(kept["raw_matrix"][1][-1], "31.7")
            rows[1][-1] = "another instrument."

    def test_citation_tails_aligned_with_another_column_are_not_reading_rows(self):
        rows = [["The white line marks the centre of the dial.", "Optics", "2002, 14, 23-55."],
                ["Both readings are given in the figure.", "Optics", "2003, 15, 24-56."]]
        self.assertEqual(_ocr_rows(words_for(rows, xs=(5, 410, 500)), 1), [])
        for body in ([["Description", "Source", "References"], *rows],
                     [[a, b, value.replace("-", ".")] for a, b, value in rows]):
            kept, = _ocr_rows(words_for(body, xs=(5, 410, 500)), 1)
            self.assertEqual(kept["raw_matrix"], body)

    def test_repeated_chart_ticks_and_identical_axis_labels_are_not_three_columns(self):
        ticks = [["Panel A", None, "Panel C"],
                 ["0 24 6 810121416", "0 2 4 6 8 10121416", "0 2 4 6 8 10121416"],
                 ["Time (min)"] * 3]
        diag = {}
        self.assertEqual(_ocr_rows(words_for(ticks), 1, diagnostics=diag), [])
        self.assertEqual(diag["rejected_groups"]["possible_plot_axes"], 1)
        values = [["Mode", "Input", "Output"], ["First", "0.45", "0.45"],
                  ["Second", "0.62", "0.62"]]
        self.assertEqual(_ocr_rows(words_for(values), 1)[0]["raw_matrix"], values)

    def test_scattered_low_confidence_axis_labels_do_not_form_a_table(self):
        rows = [["K 0.1", "L"], ["2", "7"], ["F 0.5", "x"], ["a", "§"], ["+ 0.6", "<"]]
        words = words_for(rows, xs=(10, 320))
        for word in words:
            word["confidence"] = 25
        original = copy.deepcopy(words)
        diagnostics = {}
        self.assertEqual(_ocr_rows(words, 1, diagnostics=diagnostics), [])
        self.assertEqual(diagnostics["rejected_groups"].get("possible_chart_labels"), 1)
        self.assertEqual(original, words)
        # Two narrow columns with a real repeated numeric series still matter.
        measurements = [["Item", "Y"], ["A", "1"], ["B", "2"], ["C", "3"], ["D", "4"]]
        slim = words_for(measurements, xs=(10, 320))
        for word in slim:
            word["confidence"] = 25
        table, = _ocr_rows(slim, 1)
        self.assertEqual(table["raw_matrix"], measurements)
        self.assertTrue(all("low_confidence" in c["review_flags"] for c in table["cells"]))

    def test_inconsistent_header_units_are_prioritized_without_replacing_units(self):
        from litsearch.document_review import _review_rows

        for text, warn in (("Bias (mv)", True), ("Bias (mA)", True), ("Bias", True),
                           ("Bias (mV)", False), ("Bias [mV]", False), ("Shift (mV)", False)):
            with self.subTest(text=text):
                first = {"table_candidates": _ocr_rows(words_for(TABLE), 1),
                         "image_size_pixels": [400, 180], "dpi": 150}
                second = copy.deepcopy(first)
                second["dpi"] = 300
                table = second["table_candidates"][0]
                table["raw_matrix"][0][2] = table["cells"][2]["raw_text"] = text
                unchanged = copy.deepcopy(second)
                compare_ocr_grids(first, second)
                self.assertEqual(second, unchanged)
                table = first["table_candidates"][0]
                self.assertEqual(table["raw_matrix"], TABLE)
                first_cell = table["cells"][2]
                self.assertEqual(first_cell["check_reading"]["raw_text"], text)
                self.assertEqual("check_unit_disagreement" in first_cell["review_flags"], warn)
                if warn:
                    sheet_row = list(_review_rows({"tables": [table]}))[2]
                    self.assertTrue(sheet_row[6].startswith("重点"))
                    self.assertIn("单位", sheet_row[6])

    def test_two_renderings_only_flag_differences_and_do_not_fill_gaps(self):
        words = words_for(TABLE)
        first = {"table_candidates": _ocr_rows(words, 1), "image_size_pixels": [400, 180], "dpi": 150}
        second = copy.deepcopy(first)
        second.update(dpi=300, image_size_pixels=[800, 360])
        check, = second["table_candidates"]
        for item in check["cells"]:
            item["bbox"] = [2 * x for x in item["bbox"]]
        check["cells"][4]["raw_text"] = "8.3"
        check["cells"][5]["bbox"] = [2, 2, 5, 5]
        del check["cells"][7]
        saved = copy.deepcopy(second)
        matrix = copy.deepcopy(first["table_candidates"][0]["raw_matrix"])
        stats = compare_ocr_grids(first, second)
        self.assertEqual(second, saved)
        self.assertEqual(stats, {"compared_cells": 13, "different_cells": 1, "unmatched_cells": 2,
                                 "unmatched_check_cells": 1})
        table, = first["table_candidates"]
        self.assertEqual(table["raw_matrix"], matrix)
        self.assertEqual(table["cells"][4]["raw_text"], "0.3")
        self.assertEqual(table["cells"][4]["check_reading"]["raw_text"], "8.3")
        self.assertIn("check_ocr_difference", table["cells"][4]["review_flags"])
        self.assertEqual(table["review_summary"]["by_reason"]["check_ocr_alignment"], 2)
        for i in (5, 7):
            self.assertNotIn("check_reading", table["cells"][i])
            self.assertIn("check_ocr_alignment", table["cells"][i]["review_flags"])
        self.assertTrue(all(c["status"] == "unresolved" for c in table["cells"]))

    def test_an_extra_grid_is_never_appended_to_first_reading(self):
        primary = {"table_candidates": [], "image_size_pixels": [400, 180], "dpi": 150}
        secondary = dict(primary, table_candidates=_ocr_rows(words_for(TABLE), 1))
        stats = compare_ocr_grids(primary, secondary)
        self.assertEqual(stats["unmatched_check_cells"], 15)
        self.assertFalse(stats["compared_cells"])
        self.assertFalse(primary["table_candidates"])

    def test_repeated_tall_grid_strokes_do_not_glue_adjacent_numbers(self):
        rows = [["Name", "Mean | Bias"], ["Blue", "3.45 | 7.89"],
                ["Gray", "4.56 | 1.35"], ["Pink", "1.23 | 4.56"]]
        words = words_for(rows)
        for word in words:
            if word["raw_text"] == "|":
                word["bbox_pixels"][1] -= 4
                word["bbox_pixels"][3] += 4
        original = copy.deepcopy(words)
        table, = _ocr_rows(words, 2)
        self.assertEqual(table["raw_matrix"], [[name, *pair.split(" | ")] for name, pair in rows])
        self.assertEqual(words, original)
        for cell in table["cells"]:
            if cell["column"]:
                self.assertIn("check_column_divider", cell["review_flags"])
                self.assertEqual(cell["divider_records"][0]["raw_text"], "|")
                self.assertEqual(cell["status"], "unresolved")

    def test_pipe_in_notation_or_ordinary_text_does_not_force_a_column(self):
        rows = [["Name", "Conditional", "Time"], ["Blue", "X | Y", "7.89"],
                ["Gray", "X | Y", "1.35"], ["Pink", "X | Y", "4.56"]]
        words = words_for(rows)
        for word in words:
            if word["raw_text"] == "|":
                word["bbox_pixels"][1] -= 4
                word["bbox_pixels"][3] += 4
        table, = _ocr_rows(words, 1)
        self.assertEqual(table["raw_matrix"], rows)
        self.assertFalse(any(c.get("divider_records") for c in table["cells"]))

    def test_triangle_warning_requires_an_open_middle_and_an_attached_base(self):
        try:
            from PIL import Image, ImageDraw
        except ImportError:
            self.skipTest("Pillow is required for optical checks")
        from litsearch.document_review import _reading_notes

        rows = [["Run", "Class", "Count"], ["R1", "Shift Ax", "20"], ["R2", "Shift Ay", "22"],
                ["R3", "Shift Az", "24"], ["R4", "Shift Aw", "30"]]
        words = words_for(rows)
        with Image.new("L", (480, 160), 248) as page:
            draw = ImageDraw.Draw(page)
            for n, word in enumerate(w for w in words if w["raw_text"].startswith("A")):
                x, y, _, _ = word["bbox_pixels"]
                word["bbox_pixels"] = [x, y, x + 21, y + 14]
                draw.line((x, y + 13, x + 6, y, x + 12, y + 13), fill=20)
                draw.rectangle((x + 15, y + 6, x + 19, y + 12), fill=20)
                if n in (0, 2):
                    draw.line((x, y + 13, x + 12, y + 13), fill=20)
                if n in (1, 2):
                    draw.line((x + 2, y + 9, x + 10, y + 9), fill=20)
            original = copy.deepcopy(words)
            before = page.tobytes()
            table, = _ocr_rows(words, 1, image=page)
            self.assertEqual(page.tobytes(), before)
        self.assertEqual(original, words)
        self.assertEqual(table["raw_matrix"], rows)
        marked, = [c for c in table["cells"] if "check_triangle" in c["review_flags"]]
        self.assertEqual(marked["raw_text"], "Shift Ax")
        self.assertEqual(marked["symbol_evidence"]["word_index"], 1)
        self.assertIn("Δ", " ".join(_reading_notes(marked["review_flags"])))
        self.assertNotIn("check_triangle", _ocr_rows(words, 1)[0]["review_summary"]["by_reason"])

    def test_plus_with_a_lower_mark_gets_a_specific_note_without_rewriting_ocr(self):
        try:
            from PIL import Image, ImageDraw
        except ImportError:
            self.skipTest("Pillow is required for optical checks")
        from litsearch.document_review import _reading_notes
        data = [["Name", "Level", "Count"], ["Gold", "12.1 + 0.4", "22"],
                ["Jade", "13.3 + 0.7", "23"], ["Ink", "14.5 + 0.9", "25"]]
        words = words_for(data)
        original = copy.deepcopy(words)
        with Image.new("L", (510, 130), 248) as page:
            draw = ImageDraw.Draw(page)
            for i, word in enumerate(w for w in words if w["raw_text"] == "+"):
                x, y, right, _ = word["bbox_pixels"]
                draw.line((x + 3, y, x + 3, y + 8), fill=18)
                draw.line((x - 1, y + 4, right + 1, y + 4), fill=18)
                if i == 0:
                    draw.line((x - 1, y + 9, right + 1, y + 9), fill=18)
                if i == 2:
                    draw.line((x - 40, y + 9, right + 40, y + 9), fill=18)
            before = page.tobytes()
            table, = _ocr_rows(words, 1, image=page)
            self.assertEqual(page.tobytes(), before)
        self.assertEqual(words, original)
        self.assertEqual(table["raw_matrix"], data)
        cells = [c for c in table["cells"] if c["column"] == 1 and c["row"]]
        self.assertEqual([c["row"] for c in cells if "check_lower_bar" in c["review_flags"]], [1])
        self.assertEqual(cells[0]["symbol_evidence"]["word_index"], 1)
        self.assertIn("短横", " ".join(_reading_notes(cells[0]["review_flags"])))
        self.assertTrue(all("check_number_pair" in c["review_flags"] for c in cells))
        self.assertEqual(table["review_summary"]["by_reason"]["check_lower_bar"], 1)
        self.assertTrue(all(c["status"] == "unresolved" for c in cells))
        no_image, = _ocr_rows(words, 1)
        self.assertNotIn("check_lower_bar", no_image["review_summary"]["by_reason"])

    def test_numeric_fragments_with_repeated_colons_are_not_clock_times(self):
        data = [["Run", "Time", "Signal"], ["White", "12:30", "75:55:"],
                ["Blue", "08:15", "22.02"], ["Red", "03:07", "13.01"]]
        table, = _ocr_rows(words_for(data), 1)
        flags = {c["raw_text"]: c["review_flags"] for c in table["cells"]}
        self.assertIn("check_number_format", flags["75:55:"])
        self.assertNotIn("check_number_format", flags["12:30"])
        self.assertEqual(table["raw_matrix"], data)

    def test_damaged_punctuation_is_flagged_without_guessing_the_reading(self):
        for token in ("12% 20", "10:. 32", "12). 81", "31 . 48", "52. 37 2", "17..40 + 0.5",
                      "=73. 80", "12:15", "32%", "24.5 %", "5.2 W", "5.32"):
            with self.subTest(token=token):
                data = copy.deepcopy(TABLE)
                data[1][1] = token
                if token == "12:15":
                    data[0][1] = "Clock"
                    for row, time in zip(data[2:], ("12:22", "13:01", "13:09")):
                        row[1] = time
                words = words_for(data)
                table, = _ocr_rows(words, 1)
                self.assertEqual(table["raw_matrix"], data)
                flags = next(c["review_flags"] for c in table["cells"] if c["raw_text"] == token)
                if token.startswith("="):
                    self.assertIn("check_sign_shape", flags)
                else:
                    self.assertEqual("check_number_format" in flags,
                                     token not in ("12:15", "32%", "24.5 %", "5.2 W", "5.32"))

    def test_long_decimal_requires_repeated_pair_evidence_before_a_pair_warning(self):
        data = [["Name", "Level", "Count"], ["A", "12.1 ± 0.4", "22"], ["B", "13.3 + 0.7", "23"],
                ["C", "14.5 ± 0.9", "25"], ["D", "48.83650", "31"]]
        for expected, second in ((True, "13.3 + 0.7"), (False, "13.3")):
            data[2][1] = second
            table, = _ocr_rows(words_for(data), 1)
            flags = next(c["review_flags"] for c in table["cells"] if c["raw_text"] == "48.83650")
            self.assertEqual("check_pair_pattern" in flags, expected)
            self.assertEqual(table["raw_matrix"], data)

    def test_single_damaged_separator_with_two_measurements_and_a_peer_column(self):
        data = [["Run", "Bias (mV)", "Weight (g)", "Clock"], ["Blue", "4.60", "11.24", "09:35"],
                ["Red", "80.48", "11.65", "10:04"], ["Pink", "13:25", "12.05", "10:07"],
                ["Pearl", "N/A", "12.32", "10:08"]]
        for token in ("13:25", "13;25", "13：25"):
            with self.subTest(token=token):
                case = copy.deepcopy(data)
                case[3][1] = token
                table, = _ocr_rows(words_for(case), 1)
                self.assertEqual(table["raw_matrix"], case)
                self.assertEqual([c["raw_text"] for c in table["cells"]
                                  if "check_number_format" in c["review_flags"]], [token])
        for r, c, value in ((0, 1, "Ratio"), (0, 2, "Count"), (0, 1, "Time (h)"),
                            (0, 1, "Ratio (%)"), (2, 1, "80.4"), (3, 1, "13:2"), (4, 1, "14:27")):
            with self.subTest(value=value):
                case = copy.deepcopy(data)
                case[r][c] = value
                table, = _ocr_rows(words_for(case), 1)
                self.assertNotIn("check_number_format", table["review_summary"]["by_reason"])

    def test_many_missing_points_in_a_measurement_column_need_independent_peer_support(self):
        data = [["Zone", "Bias (mV)", "Width (mm)", "Time (s)"], ["White", "76.91", "44.10", "96.41"],
                ["Blue", "4159", "24.06", "28.62"], ["Red", "5498", "12.11", "48.02"],
                ["Gray", "4486", "35.43", "44.41"]]
        table, = _ocr_rows(words_for(data), 1)
        flagged = [c["raw_text"] for c in table["cells"] if "check_decimal_separator" in c["review_flags"]]
        self.assertEqual(flagged, ["4159", "5498", "4486"])
        self.assertEqual(table["raw_matrix"], data)
        data[0][1] = "Count"
        table, = _ocr_rows(words_for(data), 1)
        self.assertNotIn("check_decimal_separator", table["review_summary"]["by_reason"])

    def test_two_decimal_examples_support_integers_only_with_matching_precision_and_width(self):
        data = [["Zone", "Bias (mV)", "Width (mm)", "Time (s)"], ["White", "7.91", "44.10", "96.41"],
                ["Blue", "4159", "24.06", "28.62"], ["Red", "5498", "12.11", "48.02"],
                ["Gray", "4486", "35.43", "44.41"], ["Black", "12.07", "27.90", "15.31"]]
        for heading, value, expected in (
            ("Bias (mV)", "12.07", ["4159", "5498", "4486"]),
            ("Count", "12.07", []), ("Bias (mV)", "1.07", []), ("Bias (mV)", "12.0", []),
        ):
            with self.subTest(heading=heading, value=value):
                case = copy.deepcopy(data)
                case[0][1], case[-1][1] = heading, value
                table, = _ocr_rows(words_for(case), 1)
                self.assertEqual([c["raw_text"] for c in table["cells"]
                                  if "check_decimal_separator" in c["review_flags"]], expected)
                self.assertEqual(table["raw_matrix"], case)

    def test_weak_decimal_pattern_respects_shorter_ink_widths_for_bare_integers(self):
        data = [["Zone", "Bias (mV)", "Width (mm)", "Time (s)"], ["White", "17.91", "44.10", "96.41"],
                ["Blue", "4159", "24.06", "28.62"], ["Red", "5498", "12.11", "48.02"],
                ["Gray", "4486", "35.43", "44.41"], ["Black", "12.07", "27.90", "15.31"]]
        words = words_for(data)
        # 4159 occupies just four digits. The other tokens are either as
        # wide as the printed decimals or in a different font size.
        next(w for w in words if w["raw_text"] == "5498")["bbox_pixels"][2] += 6
        next(w for w in words if w["raw_text"] == "4486")["bbox_pixels"][3] -= 3
        original = copy.deepcopy(words)
        try:
            from PIL import Image, ImageDraw
        except ImportError:
            self.skipTest("Pillow is required for optical checks")
        with Image.new("L", (600, 220), 255) as page:
            draw = ImageDraw.Draw(page)
            for word in words:
                if word["raw_text"].isdecimal():
                    x, y, _, _ = word["bbox_pixels"]
                    for offset in (0, 6, 12, 18):
                        draw.rectangle((x + offset, y, x + offset + 4, y + 9), fill=30)
            before = page.tobytes()
            table, = _ocr_rows(words, 1, image=page)
            # Width alone cannot resolve a reading with uncertain digits.
            uncertain = copy.deepcopy(words)
            next(w for w in uncertain if w["raw_text"] == "4159")["confidence"] = 87
            check, = _ocr_rows(uncertain, 1, image=page)
            value = next(c for c in check["cells"] if c["raw_text"] == "4159")
            self.assertIn("check_decimal_separator", value["review_flags"])
            # When just one decimal peer survives, strong visual evidence
            # of a compact integer still contradicts the cross-column hint.
            sparse = copy.deepcopy(words)
            next(w for w in sparse if w["raw_text"] == "12.07")["raw_text"] = "1207"
            sparse_table, = _ocr_rows(sparse, 1, image=page)
            checked = {c["raw_text"]: c["review_flags"] for c in sparse_table["cells"]}
            self.assertNotIn("check_decimal_separator", checked["4159"])
            self.assertIn("check_decimal_separator", checked["5498"])
            self.assertEqual(page.tobytes(), before)
        self.assertEqual([c["raw_text"] for c in table["cells"]
                          if "check_decimal_separator" in c["review_flags"]], ["5498", "4486"])
        self.assertEqual(table["raw_matrix"], data)
        self.assertEqual(original, words)

    def test_low_ink_in_a_digit_gap_can_flag_a_lost_point_without_restoring_it(self):
        try:
            from PIL import Image, ImageDraw
        except ImportError:
            self.skipTest("Pillow is required for optical checks")
        rows = [["Zone", "Width (mm)", "Code"], ["White", "17.91", "28"],
                ["Blue", "4159", "22"], ["Red", "5498", "23"],
                ["Gray", "4486", "24"], ["Black", "6655", "25"]]
        words = words_for(rows)
        original = copy.deepcopy(words)
        with Image.new("L", (600, 220), 255) as page:
            draw = ImageDraw.Draw(page)
            for word in words:
                text = word["raw_text"]
                if not text.isdecimal() or len(text) != 4:
                    continue
                x, y, _, _ = word["bbox_pixels"]
                for dx in (0, 5, 14, 19):
                    draw.rectangle((x + dx, y, x + dx + 3, y + 9), fill=30)
                if text == "4159":
                    draw.rectangle((x + 10, y + 8, x + 11, y + 9), fill=41)
                if text == "5498":
                    draw.point((x + 11, y + 8), fill=195)
                if text == "4486":
                    draw.point((x + 11, y + 1), fill=41)
            before = page.tobytes()
            table, = _ocr_rows(words, 1, image=page)
            flagged = {c["raw_text"]: c["separator_evidence"]["observation"] for c in table["cells"]
                       if "check_decimal_separator" in c["review_flags"]}
            self.assertEqual(flagged, {"4159": "low_mark_between_digits", "5498": "faint_mark_in_digit_gap"})
            self.assertEqual(table["raw_matrix"], rows)
            self.assertEqual(page.tobytes(), before)
            self.assertEqual(words, original)
            # An inconsistent column does not establish the position to inspect.
            rows[-1][1] = "665.5"
            mixed, = _ocr_rows(words_for(rows), 1, image=page)
            self.assertFalse(any("separator_evidence" in c for c in mixed["cells"]))
        no_image, = _ocr_rows(words, 1)
        self.assertFalse(any("separator_evidence" in c for c in no_image["cells"]))

    def test_faint_punctuation_between_tokens_needs_ink_and_matching_precision(self):
        try:
            from PIL import Image, ImageDraw
        except ImportError:
            self.skipTest("Pillow is required for optical checks")
        data = [["Zone", "Length (m)", "Day"], ["Blue", "23,317", "24"],
                ["Red", "208 499", "25"], ["Gray", "225 338", "26"],
                ["Amber", "312 341", "27"], ["Black", "421 765", "28"]]
        words = words_for(data)
        before = copy.deepcopy(words)
        with Image.new("RGB", (500, 160), "white") as image:
            draw = ImageDraw.Draw(image)
            for token in words:
                if not token["raw_text"].isdecimal():
                    continue
                x, y, u, v = token["bbox_pixels"]
                draw.rectangle((x, y, u - 1, v - 1), fill="black")
                if token["raw_text"] == "208":
                    draw.line((u + 3, v - 1, u + 2, v + 1), fill="#d8d8d8")
                if token["raw_text"] == "225":
                    # A weak isolated speck from compression in a grouping space.
                    draw.point((u + 2, v - 1), fill="#e7e7e7")
                if token["raw_text"] == "312":
                    draw.point((u + 3, y + 1), fill="black")
                if token["raw_text"] == "421":
                    draw.line((u + 3, y - 2, u + 3, v + 2), fill="black")
            pixels = image.tobytes()
            table, = _ocr_rows(words, 1, image=image)
            self.assertEqual(table["raw_matrix"], data)
            cells = {c["raw_text"]: c for c in table["cells"] if "check_decimal_separator" in c["review_flags"]}
            self.assertEqual(list(cells), ["208 499"])
            self.assertEqual(cells["208 499"]["separator_evidence"],
                             {"observation": "low_mark_between_tokens", "peer_decimal_places": 3})
            self.assertEqual([w["raw_text"] for w in cells["208 499"]["word_records"]], ["208", "499"])
            self.assertEqual(words, before)
            self.assertEqual(image.tobytes(), pixels)
            for example in ("23.31", "23 317"):
                data[1][1] = example
                other, = _ocr_rows(words_for(data), 1, image=image)
                self.assertNotIn("check_decimal_separator", other["review_summary"]["by_reason"])
            with image.crop((0, 0, 198, 70)) as detail:
                cropped, = _ocr_rows(words, 1, image=detail)
            self.assertNotIn("check_decimal_separator", cropped["review_summary"]["by_reason"])
        no_image, = _ocr_rows(words, 1)
        self.assertNotIn("check_decimal_separator", no_image["review_summary"]["by_reason"])

    def test_weak_ink_alone_needs_independent_spacing_evidence(self):
        try:
            from PIL import Image, ImageDraw
        except ImportError:
            self.skipTest("Pillow is required for optical checks")
        rows = [["Zone", "Width (mm)", "Code"], ["White", "156.8", "15"],
                ["Gray", "6012", "12"], ["Blue", "2649", "13"], ["Tan", "7759", "14"]]
        words = words_for(rows)
        with Image.new("L", (520, 180), 255) as page:
            draw = ImageDraw.Draw(page)
            for w in words:
                if w["raw_text"] not in {"6012", "2649", "7759"}:
                    continue
                x, y, _, _ = w["bbox_pixels"]
                # A very faint mark in the expected gap, a corresponding
                # gap elsewhere, and an equally wide but empty gap.
                offsets = (0, 5, 10, 19) if w["raw_text"] != "2649" else (0, 9, 14, 19)
                for dx in offsets:
                    draw.rectangle((x + dx, y, x + dx + 3, y + 9), fill=30)
                if w["raw_text"] != "7759":
                    draw.point((x + (16 if w["raw_text"] == "6012" else 6), y + 8), fill=234)
            before = page.tobytes()
            table, = _ocr_rows(words, 1, image=page)
            self.assertEqual(page.tobytes(), before)
        self.assertEqual(table["raw_matrix"], rows)
        self.assertEqual([c["raw_text"] for c in table["cells"] if "check_decimal_separator" in c["review_flags"]],
                         ["6012"])

    def test_high_confidence_number_pairs_and_mixed_decimal_punctuation_still_need_review(self):
        rows = [["Name", "Range", "Ratio"], ["Blue", "6.37 + 0.2", "1.23"], ["Gray", "3.45 0.1", "5.67"],
                ["Pink", "7.32+0.4", "9,12"], ["Tan", "7.18 ± 0.4", "9.83"]]
        table, = _ocr_rows(words_for(rows), 2)
        self.assertEqual(table["raw_matrix"], rows)
        flagged = {c["raw_text"]: c["review_flags"] for c in table["cells"]}
        for value in ("6.37 + 0.2", "3.45 0.1", "7.32+0.4"):
            self.assertIn("check_number_pair", flagged[value])
        self.assertNotIn("check_number_pair", flagged["7.18 ± 0.4"])
        self.assertIn("check_mixed_separator", flagged["9,12"])
        self.assertFalse(flagged["5.67"])

    def test_column_review_flags_are_selective_and_preserve_every_reading(self):
        data = [["Panel", "Value", "Time"], ["Blue", "7.12", "8.04"], ["Red", "4.11", "7.24"],
                ["Jade", "6.19", "8.30"], ["Gold", "3.29", "9.1"]]
        for confidence, second_low, expected in ((79.9, False, True), (80, False, False),
                                                 (77, True, False), (55, False, False)):
            with self.subTest(confidence=confidence, second_low=second_low):
                words = words_for(data)
                for w in words:
                    if w["raw_text"] == "4.11":
                        w["confidence"] = confidence
                    if second_low and w["raw_text"] == "6.19":
                        w["confidence"] = 89
                table, = _ocr_rows(words, 1)
                self.assertEqual(table["raw_matrix"], data)
                self.assertEqual(table["status"], "unresolved")
                flags = {c["raw_text"]: c["review_flags"] for c in table["cells"]}
                self.assertEqual("check_column_confidence" in flags["4.11"], expected)
                self.assertEqual("low_confidence" in flags["4.11"], confidence < 70)
                self.assertIn("check_decimal_places", flags["9.1"])
                self.assertEqual([value for value in flags if "check_decimal_places" in flags[value]], ["9.1"])

    def test_mixed_precision_and_short_columns_have_no_decimal_place_consensus(self):
        for readings in (("7.12", "6.19", "7.1"), ("7.12", "4.2", "6.19", "7.1"),
                         ("0.42", "0.73", "0.19", "0.123"), ("6.12", "4.25", "6.17", "3.9V")):
            data = [["Panel", "Signal", "Count"]] + [
                [name, v, str(i + 20)] for i, (name, v) in enumerate(zip(("Blue", "Red", "Jade", "Gold"), readings))]
            table, = _ocr_rows(words_for(data), 1)
            self.assertFalse(any("check_decimal_places" in c["review_flags"] for c in table["cells"]))

    def test_recurring_decimal_conventions_are_not_single_outliers(self):
        rows = [["Name", "A", "B"], ["Blue", "1,01", "1.01"], ["Gray", "2.02", "2,02"],
                ["Pink", "3,03", "3.03"], ["Tan", "4.04", ""], ["Red", "5.05", ""]]
        table, = _ocr_rows(words_for(rows), 1)
        self.assertFalse(any("check_mixed_separator" in c["review_flags"] for c in table["cells"]))

    def test_numeric_hints_when_a_scan_loses_multiple_points_and_signs(self):
        rows = [["Run", "Size (cm)", "Bias", "Power (W)"],
                ["Alpha", "45.1", "+6.1", "12.1"], ["Beta", "19.5", "+3.1", "3.1"],
                ["Delta", "41.3", "17.2", "B"], ["Red", "618", "33.1", "34. O"],
                ["Orange", "48", "15.4", "3.2"], ["Green", "164", "17.8", "N/A"],
                ["Pink", "1", "23.2", "4.1"]]
        table, = _ocr_rows(words_for(rows), 1)
        self.assertEqual(table["raw_matrix"], rows)
        flags = {c["raw_text"]: c["review_flags"] for c in table["cells"]}
        for value in ("618", "48", "164"):
            self.assertIn("check_decimal_separator", flags[value])
        self.assertIn("check_sign", flags["15.4"])
        for value in ("B", "34. O"):
            self.assertIn("check_number_format", flags[value])
        for value in ("N/A", "1", "41.3", "+6.1"):
            self.assertFalse(flags[value])

    def test_isolated_plus_sign_does_not_raise_warnings_for_the_whole_column(self):
        rows = [["Name", "Bias"], ["Blue", "+1.1"], ["Gray", "2.02"], ["Pink", "3.3"], ["Tan", "4.0"]]
        table, = _ocr_rows(words_for(rows), 1)
        self.assertFalse(table["review_summary"]["flagged_cells"])

    def test_priorities_do_not_correct_suspected_misreads_or_approve_values(self):
        rows = [["Color", "Bias (mV)", "Signal (mV)"], ["Blue", "+0.49", "0.80 mV"],
                ["Green", "-5.27", "0.35 MV"], ["Red", "41", "0.10 mV"]]
        words = words_for(rows)
        next(w for w in words if w["raw_text"] == "MV")["confidence"] = 42
        table, = _ocr_rows(words, 3)
        self.assertEqual(table["raw_matrix"], rows)
        values = {c["raw_text"]: c for c in table["cells"]}
        self.assertEqual(values["41"]["review_flags"], ["check_decimal_separator", "check_sign"])
        self.assertEqual(values["0.35 MV"]["minimum_word_confidence"], 42)
        self.assertEqual(values["0.35 MV"]["review_flags"], ["low_confidence", "check_unit_case"])
        self.assertEqual(values["0.80 mV"]["review_flags"], ["check_unit_case"])
        self.assertEqual(values["+0.49"]["review_flags"], [])
        self.assertEqual(table["review_summary"]["flagged_cells"], 4)
        self.assertTrue(all(c["status"] == "unresolved" for c in table["cells"]))

    def test_column_major_blocks_rejoin_by_coordinates_without_mutating_engine_output(self):
        for align in ("left", "right"):
            words = words_for(TABLE, split=True, align=align)
            words.sort(key=lambda w: w["line"])
            original = copy.deepcopy(words)
            with self.subTest(align=align):
                tables = _ocr_rows(words, 7)
                self.assertEqual(len(tables), 1)
                self.assertEqual(tables[0]["raw_matrix"], TABLE)
                self.assertEqual(tables[0]["status"], "unresolved")
                self.assertEqual(tables[0]["page"], 7)
                self.assertEqual(words, original)
                self.assertEqual(sum(len(c["word_records"]) for c in tables[0]["cells"]), len(words))

    def test_aligned_reference_list_with_trailing_years_is_not_a_grid(self):
        references = [[f"[{i}]", "Lee et al. A paper on optics.", str(2001 + i)] for i in range(5)]
        diagnostics = {}
        words = words_for(references, split=True, xs=(10, 85, 430))
        self.assertEqual(_ocr_rows(words, 1, diagnostics=diagnostics), [])
        self.assertEqual(diagnostics["rejected_groups"], {"possible_reference_list": 1})
        for row in references:
            row[0] = "BI"
        self.assertEqual(_ocr_rows(words_for(references, split=True, xs=(10, 85, 430)), 1), [])

    def test_split_bibliographic_prose_with_ocr_damaged_indices_is_not_a_table(self):
        rows = [[label, "Gray et al. Tests of", "metal films.", str(2001 + i)]
                for i, label in enumerate(("(1)", "(2]", "[3]", "(S]"))]
        words = words_for(rows, split=True, xs=(10, 90, 255, 415))
        diagnostics = {}
        self.assertEqual(_ocr_rows(words, 1, diagnostics=diagnostics), [])
        self.assertEqual(diagnostics["rejected_groups"], {"possible_reference_list": 1})
        # Year-ending tables with an actual measurement column remain candidates.
        actual = [[name, "Brushed metal film", str(20 + i), year]
                  for i, (name, _, _, year) in enumerate(rows)]
        table, = _ocr_rows(words_for(actual, split=True, xs=(10, 90, 255, 415)), 1)
        self.assertEqual(table["raw_matrix"], actual)
        # A caption changes the interpretation, even for a table of previous studies.
        captioned = words_for([["Table 3. Prior work"]]) + words_for(rows, top=40, xs=(10, 90, 255, 415))
        table, = _ocr_rows(captioned, 1)
        self.assertEqual(table["raw_matrix"], rows)

    def test_decimal_fragment_uses_geometry_and_keeps_raw_tokens_in_review_sheet(self):
        from litsearch.document_review import _review_rows

        words = words_for([["Label", "Value"], ["Blue", "+31. 54"], ["Red", "3. 14"], ["Tan", "8."]])
        distant = next(w for w in words if w["raw_text"] == "14")
        distant["bbox_pixels"][0] += 6
        distant["bbox_pixels"][2] += 6
        original = copy.deepcopy(words)
        table, = _ocr_rows(words, 1)
        self.assertEqual(words, original)
        self.assertEqual([r[1] for r in table["raw_matrix"]], ["Value", "+31.54", "3. 14", "8."])
        by_value = {c["raw_text"]: c for c in table["cells"]}
        self.assertIn("check_split_decimal", by_value["+31.54"]["review_flags"])
        for value in ("3. 14", "8."):
            self.assertIn("check_number_format", by_value[value]["review_flags"])
        row, = [r for r in _review_rows({"tables": [table]}) if r[5] == "+31.54"]
        self.assertEqual((row[0], row[-1]), ("优先核对", "+31. | 54"))

    def test_same_line_prose_can_contain_numbers_without_becoming_a_table(self):
        rows = [
            [["Left column", "Right column"]] * 8,
            [[f"{i} samples tested", f"{i+1} outputs read"] for i in range(7)],
            [[f"Group {i} was", f"recorded in {i+1}"] for i in range(7)],
            [["Short left", "short right"]] * 2,
            [["Short section title", str(i)] for i in range(8)],
            [["Section", "about optics", str(i)] for i in range(8)],
            [["Section", "Heading", "Page"], ["A", "Results", "9"], ["B", "Discussion", "15"]],
        ]
        for case in rows:
            with self.subTest(first=case[0]):
                self.assertEqual(_ocr_rows(words_for(case), 1), [])

    def test_whitespace_boxes_never_displace_real_numeric_cells(self):
        words = words_for(TABLE)
        for i in range(len(TABLE)):
            words.append({"raw_text": " ", "bbox_pixels": [10, 10 + 25 * i, 520, 24 + 25 * i],
                          "confidence": 90, "line": [1, 20, 1, i + 1]})
        diagnostic = {}
        table = _ocr_rows(words, 1, diagnostics=diagnostic)[0]
        self.assertEqual(table["raw_matrix"], TABLE)
        self.assertEqual(diagnostic["provisional_grids"], 1)
        self.assertFalse(diagnostic["rejected_groups"])

    def test_unstable_columns_and_distant_rows_do_not_form_a_grid(self):
        unstable = words_for(TABLE)
        for word in unstable:
            shift = (word["line"][-1] - 1) * 25
            word["bbox_pixels"][0] += shift
            word["bbox_pixels"][2] += shift
        self.assertEqual(_ocr_rows(unstable, 1), [])
        self.assertEqual(_ocr_rows(words_for([TABLE[0]]) + words_for([TABLE[1]], top=320), 1), [])

    def test_missing_values_are_never_shifted_left(self):
        truth = copy.deepcopy(TABLE)
        truth[2][1] = None
        truth[3][0] = None
        tables = _ocr_rows(words_for(truth), 1)
        self.assertEqual(len(tables), 1)
        table = tables[0]
        self.assertEqual(table["raw_matrix"], truth)
        self.assertIsNone(table["grid"][2][1])
        self.assertEqual(next(c["column"] for c in table["cells"] if c["raw_text"] == "+10.0"), 2)
        self.assertEqual(len(table["cells"]), 13)

    def test_two_tables_do_not_share_cells_or_ids(self):
        words = words_for(TABLE) + words_for(TABLE, top=310)
        tables = _ocr_rows(words, 1)
        self.assertEqual([t["raw_matrix"] for t in tables], [TABLE, TABLE])
        self.assertEqual(len({c["id"] for t in tables for c in t["cells"]}), 30)

    def test_adjacent_prose_not_appended_to_numeric_table(self):
        words = words_for(TABLE) + words_for([["Several unrelated words continue on the right."]] * 5, xs=(471,))
        self.assertEqual([t["raw_matrix"] for t in _ocr_rows(words, 1)], [TABLE])

    def test_pdf_extractor_failure_cannot_trigger_a_second_attempt(self):
        found = SimpleNamespace(bbox=(1, 1, 70, 80), extract=Mock(side_effect=ValueError("broken geometry")))
        table = _pdf_table(SimpleNamespace(width=100, height=100), found, "tid", 1, Options(), text_strategy=True)
        found.extract.assert_called_once_with()
        self.assertEqual(table["status"], "untrusted")
        self.assertEqual(table["cells"], [])
        self.assertEqual(table["candidate_shape"], [0, 0])


if __name__ == "__main__":
    unittest.main()
