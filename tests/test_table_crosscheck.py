"""Cross-check the same printed PDF table against a local JATS grid."""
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

from litsearch.document_parse import DocumentBytes, Options, ParseError, parse_document
from tests.test_jats_tables import article, wrap
from tests.test_pdf_regions import make_pdf, region


TITLE = "Repeatable optical readings across small test panels"
DOI = "10.5555/sample.002"
VALUES = (("Label", "Index"), ("Amber", "0.935"), ("Slate", "3"), ("Stone", "12"))
ROWS = ("<thead><tr><th>Label</th><th>Index</th></tr></thead>"
        "<tbody><tr><td>Amber</td><td>0.935</td></tr>"
        "<tr><td>Slate</td><td>3<sup>2</sup></td></tr>"
        "<tr><td>Stone</td><td>1 2</td></tr></tbody>")


def printed(pdf, *, title=TITLE, doi=DOI, label="Table 7"):
    pdf.setFont("Helvetica", 10)
    pdf.drawString(40, 707, title)
    pdf.drawString(40, 687, "DOI " + doi)
    if label:
        pdf.drawString(40, 650, label + ". Instrument summary")
    for x in (40, 140, 250):
        pdf.line(x, 635, x, 555)
    for i in range(5):
        pdf.line(40, 635 - 20 * i, 250, 635 - 20 * i)
    for i, row in enumerate(VALUES):
        pdf.drawString(46, 621 - 20 * i, row[0])
        pdf.drawString(146, 621 - 20 * i, row[1])


@unittest.skipUnless(all(importlib.util.find_spec(m) for m in ("reportlab", "pdfplumber")), "PDF extras")
class TableCrosscheckTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.path = self.root / "private-companion.xml"
        self.pdf = DocumentBytes(make_pdf([printed]), ".pdf")
        self.source()

    def source(self, rows=ROWS, extra="", label="TABLE7"):
        self.path.write_bytes(article(wrap(rows, label=label) + extra).replace(b"Panel &amp; film", TITLE.encode()))

    def parse(self, pdf=None, **options):
        return parse_document(pdf or self.pdf, Options(compare_jats=str(self.path), **options))

    def test_only_compare_explicit_labels_and_identical_spans_without_replacing_values(self):
        pristine = parse_document(self.pdf)
        with patch("socket.socket", side_effect=AssertionError("offline")):
            report = self.parse()
        self.assertNotIn("xml_comparison", pristine)
        self.assertNotIn(self.path.name, json.dumps(report))
        table, = report["tables"]
        summary = report["xml_comparison"]
        self.assertEqual(summary["sha256"], hashlib.sha256(self.path.read_bytes()).hexdigest())
        self.assertEqual(summary["doi"], DOI)
        self.assertEqual((summary["matched_tables"], summary["compared_cells"], summary["different"]), (1, 8, 2))
        self.assertEqual(table["raw_matrix"], pristine["tables"][0]["raw_matrix"])
        self.assertEqual(table["grid"], pristine["tables"][0]["grid"])
        self.assertEqual(table["xml_match"]["source_id"], "t1")
        by_row = {c["row"]: c for c in table["cells"] if c["column"] == 1}
        self.assertEqual(by_row[1]["xml_check"]["status"], "same_text")
        self.assertEqual(by_row[1]["status"], "pending_review")
        self.assertEqual(by_row[2]["xml_check"]["text"], "3〔上标 2〕")
        self.assertEqual(by_row[3]["xml_check"]["text"], "1 2")
        for c in (by_row[2], by_row[3]):
            self.assertIn("check_xml_difference", c["review_flags"])
            self.assertEqual(c["status"], "unresolved")
        self.assertEqual(report["ai_status"], "pending")
        self.assertIsNone(report["human_review"])
        self.assertEqual(report["science_approval"], "none")

    def test_companion_with_rowspan_past_last_row_still_blocks_pdf_xml_comparison(self):
        self.source(extra=wrap('<tr><td rowspan="2">BAD</td></tr>', label="Table 8", name="overflow"))
        with self.assertRaisesRegex(ParseError, "beyond explicit rows"):
            self.parse()

    def test_missing_label_ambiguous_tables_and_different_spans_are_not_compared(self):
        for opts, code in (
                ({"label": "Table 8"}, "no_label_match"),
                ({"extra": wrap(ROWS, label="Table 7", name="second")}, "nonunique_label"),
                ({"rows": ROWS.replace("<th>Label</th><th>Index</th>", '<th colspan="2">One</th>')}, "grid_mismatch"),
                ({"rows": ROWS.replace("<td>1 2</td>", "")}, "grid_mismatch")):
            with self.subTest(opts=opts):
                self.source(**opts)
                report = self.parse()
                self.assertEqual(report["xml_comparison"]["compared_cells"], 0)
                self.assertEqual(report["tables"][0]["xml_match"]["status"], code)
                self.assertFalse(any("xml_check" in c for c in report["tables"][0]["cells"]))
        self.source()
        pdf = DocumentBytes(make_pdf([printed, printed]), ".pdf")
        self.assertTrue(all(t["xml_match"]["status"] == "nonunique_label" for t in self.parse(pdf)["tables"]))
        unlabelled = DocumentBytes(make_pdf([lambda p: printed(p, label="")]), ".pdf")
        self.assertEqual(self.parse(unlabelled)["xml_comparison"]["matched_tables"], 0)

    def test_title_doi_and_article_checks_run_even_when_page_one_is_not_selected(self):
        def other(p):
            printed(p, title="A completely different study from another period")
        valid = DocumentBytes(make_pdf([printed, printed]), ".pdf")
        self.assertEqual(self.parse(valid, pages="2")["xml_comparison"]["compared_cells"], 8)
        for first in (other, lambda p: printed(p, doi=DOI + "3"), lambda p: printed(p, doi=""),
                      lambda p: printed(p, title="Retraction: " + TITLE)):
            with self.subTest(first=first), self.assertRaisesRegex(ParseError, "PDF/XML"):
                self.parse(DocumentBytes(make_pdf([first, printed]), ".pdf"), pages="2")
        for invalid in (b"", b"wrong identifier"):
            self.source()
            self.path.write_bytes(self.path.read_bytes().replace(DOI.encode(), invalid))
            with self.assertRaises(ParseError):
                self.parse()

    @staticmethod
    def region_pdf(p):
        p.setFont("Helvetica", 10)
        p.drawString(40, 707, TITLE)
        p.drawString(40, 687, "DOI " + DOI)
        region(p, 595, "Table 7. Panel observations")

    def test_an_area_has_no_invented_pdf_cells_even_when_its_xml_is_available(self):
        pdf = DocumentBytes(make_pdf([self.region_pdf]), ".pdf")
        self.source(label="7")
        report = self.parse(pdf)
        check = report["xml_comparison"]
        self.assertEqual((check["matched_tables"], check["compared_cells"]), (0, 0))
        self.assertFalse(any(t["cells"] for t in report["tables"]))
        self.assertEqual(report["pages"][0]["table_regions"][0]["status"], "located_only")
        area, = check["region_references"]
        self.assertEqual((area["page"], area["label"], area["source_label"]), (1, "Table 7", "7"))
        self.assertEqual((area["source_id"], area["status"]), ("t1", "unpaired_xml"))
        self.assertIn("See note.", area["footnotes"])
        self.assertEqual(area["caption"], "Labelled readings")
        self.assertEqual(len(area["cells"]), 8)
        self.assertEqual(area["cells"][5]["text"], "3〔上标 2〕")
        self.assertIn("check_jats_superscript", area["cells"][5]["flags"])
        self.assertFalse(any("bbox" in cell for cell in area["cells"]))

    def test_ambiguous_incomplete_or_ocr_only_areas_do_not_link_an_xml_grid(self):
        from litsearch.table_crosscheck import compare_tables
        pdf = DocumentBytes(make_pdf([self.region_pdf]), ".pdf")
        for source in (DocumentBytes(make_pdf([self.region_pdf, self.region_pdf]), ".pdf"),
                       DocumentBytes(make_pdf([self.region_pdf, printed]), ".pdf")):
            self.assertEqual(self.parse(source)["xml_comparison"]["region_references"], [])
        for opts in ({"extra": wrap(ROWS, label="7", name="elsewhere")}, {"label": "8"},
                     {"rows": ROWS.replace("<td>1 2</td>", "")}):
            self.source(**opts)
            self.assertEqual(self.parse(pdf)["xml_comparison"]["region_references"], [])
        self.source()
        doc = parse_document(pdf)
        doc["pages"][0]["table_regions"][0]["coordinates"] = "page_pixels_top_left"
        compare_tables(doc, parse_document(self.path), DOI, "b" * 64, [])
        self.assertEqual(doc["xml_comparison"]["region_references"], [])

    @unittest.skipUnless(all(importlib.util.find_spec(m) for m in ("openpyxl", "pypdfium2")), "Review extras")
    def test_xml_region_reference_stays_in_a_separate_literal_workbook_and_html_panel(self):
        from openpyxl import load_workbook
        from litsearch.document_review import review_workbook
        from litsearch.table_viewer import review_html

        self.source(ROWS.replace("<th>Label</th><th>Index</th>", '<th colspan="2">=3+5&lt;/script&gt;</th>'))
        pdf = DocumentBytes(make_pdf([self.region_pdf]), ".pdf")
        doc = self.parse(pdf)
        with review_workbook(doc) as fp:
            book = load_workbook(fp)
        self.addCleanup(book.close)
        header, *rows = list(book["同号 XML 参考"].values)
        self.assertEqual(len(rows), 7)
        self.assertEqual(rows[0][header.index("XML 文字与标注")], "=3+5</script>")
        self.assertEqual(rows[0][header.index("跨列")], 2)
        self.assertIn("未配对", rows[0][0])
        self.assertNotIn("=3+5", str(list(book["逐格复核"].values)))
        self.assertFalse(any(c.data_type == "f" for sheet in book for row in sheet for c in row))
        raw = review_html(doc, pdf.raw, ".pdf", 10_000_000, 5_000_000)
        self.assertNotIn(b"=3+5</script>", raw)
        data = json.loads(re.search(rb'<script type="application/json" id="data">(.*?)</script>', raw, re.S)[1])
        self.assertTrue(data["groups"][0]["region"])
        self.assertEqual(data["groups"][0]["cells"], [])
        self.assertEqual(data["xml_comparison"]["region_references"][0]["cells"][0]["text"], "=3+5</script>")
        self.assertEqual(data["page_count"], 1)

    def test_budgets_and_table_mode_are_not_bypassed_by_a_companion(self):
        for opts in ({"max_input_bytes": len(self.pdf.raw) + 1}, {"max_cells": 15},
                     {"pages": "1", "table_area": "0,0,80,80"}):
            with self.subTest(opts=opts), self.assertRaises(ParseError):
                self.parse(**opts)
        with self.assertRaises(ParseError):
            self.parse(DocumentBytes(b"<table></table>", ".html"))
        with self.assertRaises(ParseError):
            self.parse(DocumentBytes(self.path.read_bytes(), ".xml"))

    def test_multiple_front_page_dois_stop_comparison_but_not_repeated_identity(self):
        def make(*identifiers, heading=""):
            def draw(p):
                printed(p, doi=identifiers[0])
                if heading:
                    p.drawString(40, 510, heading)
                for i, item in enumerate(identifiers[1:]):
                    p.drawString(40, 492 - i * 20, "https://doi.org/" + item + ".")
            return DocumentBytes(make_pdf([draw]), ".pdf")

        other = "10.5555/unrelated"
        for bad in (make(other, DOI), make(DOI, other), make(other, DOI, heading="References")):
            with self.subTest(), self.assertRaisesRegex(ParseError, "PDF/XML"):
                self.parse(bad)
        for good in (make(DOI, DOI.upper()), make(DOI, other, heading="References")):
            self.assertEqual(self.parse(good)["xml_comparison"]["matched_tables"], 1)

    def test_fullwidth_printed_doi_is_local_to_comparison_and_cannot_swallow_text(self):
        from litsearch.table_crosscheck import check_opening
        from litsearch.models import Record
        from litsearch.pdf_identity import pdf_identity_issue
        prefix = TITLE + "\n刊名 DOI： １０．５５５５ ／ ｓａｍｐｌｅ．００２\n"
        record = Record(title=TITLE, doi=DOI)
        info = {"title": TITLE, "doi": DOI}
        self.assertTrue(pdf_identity_issue(record, prefix))
        with patch("litsearch.table_crosscheck.checked_first_page", return_value=prefix):
            self.assertEqual(check_opening(self.pdf.raw, info)[0], DOI)
        for bad in (prefix.replace("００２", "００２３"), prefix + "DOI: 10.5555 / other\n",
                    prefix.replace("ｍｐ", "ｍ ｐ"), prefix.replace("５ ／ ", "５\n／ ")):
            with patch("litsearch.table_crosscheck.checked_first_page", return_value=bad):
                with self.assertRaisesRegex(ValueError, "PDF/XML"):
                    check_opening(self.pdf.raw, info)

    def test_duplicate_resolver_needs_an_independent_label_and_one_local_link(self):
        from litsearch.table_crosscheck import check_opening
        from litsearch.models import Record
        from litsearch.pdf_identity import pdf_identity_issue

        doi = "10.2147/TEST.S12345"
        url = "http://dx.doi.org/" + doi
        title = "Studies of optical sensor (model)-2 measurements and changes in dye"
        info = {"title": title, "doi": doi}
        spaced = url.replace(".S", " .S")
        heading = title.replace(")-2", ")-\n2")
        label = "DOI: " + url
        page = f"{spaced}\n{heading}\n{label}\n"

        def file(*uris):
            def draw(p):
                printed(p, doi=doi)
                for uri in uris:
                    p.linkURL(uri, (40, 500, 260, 520))
            return make_pdf([draw])

        raw = file(url)
        self.assertTrue(pdf_identity_issue(Record(title=title, doi=doi), page, require_unique_doi=True))
        with patch("litsearch.table_crosscheck.checked_first_page", return_value=page):
            key, notes = check_opening(raw, info)
            self.assertEqual(key, doi.lower())
            self.assertTrue(any("换行" in note for note in notes))
            self.assertTrue(any("链接" in note for note in notes))
            for pdf in (file(), file(url + "6"), file(url, url + "6"), file(url + "?preview=1"),
                        file(url.replace("org/", "org.example/"))):
                with self.assertRaisesRegex(ValueError, "PDF/XML"):
                    check_opening(pdf, info)
            with self.assertRaisesRegex(ValueError, "PDF/XML"):
                check_opening(raw, {**info, "title": title.replace(")-2", ") 2")})
        for other in (page.replace(label, ""), page.replace(label, "References\n" + label),
                      page.replace(spaced, spaced + "6"), page.replace(spaced, spaced + " 6"),
                      page.replace(label, url), page.replace(label, label + "?missing=1"),
                      page.replace(")-\n2", ")-\n3"), page.replace(")-\n2", ")\n2"),
                      page + "10.5555/other\n", "Correction\n" + page, "Supporting Information\n" + page):
            with self.subTest(other=other), patch("litsearch.table_crosscheck.checked_first_page", return_value=other):
                with self.assertRaisesRegex(ValueError, "PDF/XML"):
                    check_opening(raw, info)

    def test_navigation_needs_the_matching_article_link_and_distinct_abstract(self):
        from litsearch.table_crosscheck import check_opening
        from litsearch.models import Record
        from litsearch.pdf_identity import PDF_ISSUES, pdf_identity_issue
        doi = "10.1021/example.123"
        info = {"title": TITLE, "doi": doi, "article_type": "research-article"}
        bar = ("Cite This: ACS Journal 2026, 1, 1-10\n Read Online\nACCESS\n Metrics & More\n"
               " Article Recommendations *sı Supporting Information\nABSTRACT: A short note\n")
        text = TITLE + "\n" + bar + "https://doi.org/" + doi
        link = f"https://pubs.acs.org/doi/{doi}?goto=supporting-info&ref=pdf"

        def with_link(uri):
            def draw(p):
                printed(p, doi=doi)
                if uri:
                    p.linkURL(uri, (40, 500, 260, 520))
            return make_pdf([draw])

        self.assertEqual(pdf_identity_issue(Record(title=TITLE, doi=doi), text), PDF_ISSUES["supplement"])
        with patch("litsearch.table_crosscheck.checked_first_page", return_value=text):
            self.assertEqual(check_opening(with_link(link), info)[0], doi)
        for value, uri in ((text, ""), (text, link + "2"), (text, link.replace(doi, "10.1021/another")),
                           (text, link.replace("org/", "org.example/")), ("Supporting Information\n" + text, link),
                           (text.replace("ABSTRACT:", "Section 2"), link), ("Correction\n" + text, link)):
            with self.subTest(uri=uri), patch("litsearch.table_crosscheck.checked_first_page", return_value=value):
                with self.assertRaisesRegex(ValueError, "PDF/XML"):
                    check_opening(with_link(uri), info)

    def test_article_and_table_context_prevent_supplement_as_primary_comparison(self):
        raw = self.path.read_bytes()
        for kind in (b"correction", b"retraction", b"supplementary-material", b"commentary"):
            self.path.write_bytes(raw.replace(b"<article>", b'<article article-type="' + kind + b'">'))
            with self.subTest(kind=kind), self.assertRaisesRegex(ParseError, "PDF/XML"):
                self.parse()
        for container in (b"supplementary-material", b"app", b"ref-list"):
            self.path.write_bytes(raw.replace(b"<table-wrap ", b"<" + container + b"><table-wrap ")
                                  .replace(b"</table-wrap>", b"</table-wrap></" + container + b">"))
            self.assertEqual(self.parse()["tables"][0]["xml_match"]["status"], "outside_article")
            self.assertTrue(parse_document(self.path)["tables"][0]["cells"])

    def test_swapped_subheadings_block_equal_readings_but_an_edit_does_not(self):
        def panel(pdf):
            pdf.setFont("Helvetica", 10)
            pdf.drawString(40, 707, TITLE)
            pdf.drawString(40, 687, "DOI " + DOI)
            pdf.drawString(40, 650, "Table 7. Measurements")
            for x in (40, 140, 240, 340):
                pdf.line(x, 615 if x == 240 else 635, x, 535)
            for i in range(6):
                pdf.line(140 if i == 1 else 40, 635 - 20 * i, 340, 635 - 20 * i)
            rows = (("Panel", "Metric", ""), ("", "Start", "End"),
                    ("Amber", "1", "1"), ("Slate", "2", "2"), ("Stone", "3", "3"))
            for i, row in enumerate(rows):
                for j, value in enumerate(row):
                    if value:
                        pdf.drawString(46 + 100 * j, 621 - 20 * i, value)

        pdf = DocumentBytes(make_pdf([panel]), ".pdf")
        rows = ('<thead><tr><th rowspan="2">Panel</th><th colspan="2">Metric</th></tr>'
                '<tr><th>Start</th><th>End</th></tr></thead>'
                '<tbody><tr><td>Amber</td><td>1</td><td>1</td></tr>'
                '<tr><td>Slate</td><td>2</td><td>2</td></tr>'
                '<tr><td>Stone</td><td>3</td><td>3</td></tr></tbody>')
        self.source(rows.replace("<th>Start</th><th>End</th>", "<th>End</th><th>Start</th>"))
        report = self.parse(pdf)
        table, = report["tables"]
        self.assertEqual(table["xml_match"]["status"], "axis_reordered")
        self.assertEqual(report["xml_comparison"]["compared_cells"], 0)
        self.assertFalse(any("xml_check" in c for c in table["cells"]))
        for source, differences in ((rows, 0), (rows.replace("End", "Finish"), 1),
                                    (rows.replace("<td>1</td><td>1</td>", "<td>8</td><td>9</td>"), 2)):
            self.source(source)
            control = self.parse(pdf)
            self.assertEqual(control["tables"][0]["raw_matrix"], table["raw_matrix"])
            self.assertEqual(control["xml_comparison"]["compared_cells"], 13)
            self.assertEqual(control["xml_comparison"]["different"], differences)

    def test_only_marked_levels_can_block_for_moved_subheadings(self):
        from litsearch.table_crosscheck import _subheadings_moved

        def moved(left, right):
            pdf = {"raw_matrix": [["Measures"], ["Start", "End"], left]}
            xml = {"raw_matrix": [["Measures"], ["End", "Start"], right], "header_rows": [0, 2]}
            return _subheadings_moved(pdf, xml)

        for labels, blocked in (([None, "A", "B", "B", "A"], True),
                                ([None, "A", "A", "B", "C"], False),
                                ([None, "A ", "A", "B", "B"], False)):
            self.assertEqual(moved([None, "A", "A", "B", "B"], labels), blocked)
        self.assertTrue(moved([None, "Trial A", "Trial B", "Control"], [None, "Trial B", "TrialA", "Control*"]))

    def test_permuted_axes_cannot_be_used_as_aligned_values(self):
        for swapped in (ROWS.replace("Amber", "XXX").replace("Slate", "Amber").replace("XXX", "Slate"),
                        ROWS.replace("<th>Label</th><th>Index</th>", "<th>Index</th><th>Label</th>")):
            with self.subTest(swapped=swapped):
                self.source(swapped)
                report = self.parse()
                self.assertEqual(report["tables"][0]["xml_match"]["status"], "axis_reordered")
                self.assertFalse(any("xml_check" in c for c in report["tables"][0]["cells"]))
                self.assertEqual(report["xml_comparison"]["compared_cells"], 0)

    def test_changed_corner_and_spaces_do_not_hide_a_row_or_column_swap(self):
        for original, edited in (
            (VALUES, ROWS.replace("Amber", "Slate").replace("Slate</td><td>3", "Amber</td><td>3")
                         .replace("Label", "Material")),
            ((VALUES[0], ("Day1", "0.935"), ("Day2", "3"), VALUES[3]),
             ROWS.replace("Label", "Day").replace("Amber", "Day 2").replace("Slate", "Day 1")),
            (VALUES, ROWS.replace("<th>Label</th><th>Index</th>", "<th>Index</th><th>Sample</th>")),
        ):
            with self.subTest(edited=edited), patch(f"{__name__}.VALUES", original):
                self.source(edited)
                report = self.parse(DocumentBytes(make_pdf([printed]), ".pdf"))
                self.assertEqual(report["tables"][0]["xml_match"]["status"], "axis_reordered")
                self.assertEqual(report["xml_comparison"]["compared_cells"], 0)
                self.assertFalse(any("xml_check" in c for c in report["tables"][0]["cells"]))

    def test_formula_headings_with_reordered_values_and_unrelated_equal_readings(self):
        from litsearch.table_crosscheck import _reordered

        def grid(lines):
            return {(r, c, 1, 1): {"raw_text": text}
                    for r, row in enumerate(lines) for c, text in enumerate(row)}

        pdf = grid([["Run", "p I", "q I", "Q"], ["A", "4±1", "6.0", "6.0"], ["B", "3±2", "5.5", "5.5"]])
        swapped = grid([["Run", "q_{I}", "p_{I}", "Q"], ["A", "6.0", "4 ± 1", "6.0"], ["B", "5.5", "3 ± 2", "5.5"]])
        self.assertTrue(_reordered(pdf, swapped))
        self.assertTrue(_reordered(swapped, pdf))
        for columns, readings in ((["p_{I}", "q_{I}"], ["4 ± 1", "6.0"]),
                                  (["p_{I}", "q_{I}"], ["4 ± 1", "0.6"]),
                                  (["p I", "q I"], ["6.0", "4 ± 1"])):
            other = grid([["Run", *columns, "Q"], ["A", *readings, "6.0"], ["B", "3 ± 2", "5.5", "5.5"]])
            self.assertFalse(_reordered(pdf, other))

    def test_numeric_jats_label_is_explicit_and_must_still_be_unique(self):
        for label in ("7", "表　７", "Tab. 7"):
            with self.subTest(label=label):
                self.source(label=label)
                report = self.parse()
                self.assertEqual(report["xml_comparison"]["matched_tables"], 1)
                self.assertEqual(report["tables"][0]["source_label"], "Table 7")
                self.assertEqual(report["tables"][0]["xml_match"]["source_label"], " ".join(label.split()))
        self.source(extra=wrap(ROWS, name="table2", label="7"))
        self.assertEqual(self.parse()["tables"][0]["xml_match"]["status"], "nonunique_label")
        for label in ("S7", "07", "7.2", "Table 7 8", "Table S7", "７（续）", "", "Table 7-8"):
            with self.subTest(label=label):
                self.source(label=label)
                self.assertEqual(self.parse()["tables"][0]["xml_match"]["status"], "no_label_match")

    def test_only_typographic_spacing_gets_a_separate_flag_and_it_stays_pending(self):
        from litsearch.table_crosscheck import _check

        for a, b in (("Day1", "Day 1"), ("1.90±0.2(3)", "1.90 ± 0.2 (3)"), ("IC50(mM)", "IC50 (mM)")):
            pdf = {"raw_text": a}
            self.assertEqual(_check(pdf, {"raw_text": b, "id": "a"}), "spacing")
            self.assertEqual(pdf["status"], "unresolved")
            self.assertEqual(pdf["review_flags"], ["check_xml_spacing"])
            self.assertEqual(pdf["xml_check"]["text"], b)
        for a, b in (("12", "1 2"), ("3.5", "3. 5"), ("3.5", "3 .5"), ("−2", "− 2"), ("12", "1\n2"),
                     ("1e3", "1 e3"), ("1e3", "1e 3"), ("nm", "n m"), ("0.4±0.2", "0. 4 ± 0.2")):
            with self.subTest(value=b):
                self.assertEqual(_check({"raw_text": a}, {"raw_text": b, "id": "a"}), "different")
        self.source(ROWS.replace("Amber", "Amber 1"))
        with patch(f"{__name__}.VALUES", (VALUES[0], ("Amber1", "0.935"), *VALUES[2:])):
            summary = self.parse(DocumentBytes(make_pdf([printed]), ".pdf"))["xml_comparison"]
        self.assertEqual((summary["different"], summary["spacing"], summary["same_text"]), (2, 1, 5))

    @unittest.skipUnless(importlib.util.find_spec("pypdfium2"), "Review extras")
    def test_review_offers_spacing_and_unresolved_cells_separately_from_text_differences(self):
        from litsearch.table_viewer import review_html

        self.source(ROWS.replace("Amber", "Amber 1").replace("3<sup>2</sup>", ""))
        with patch(f"{__name__}.VALUES", (VALUES[0], ("Amber1", "0.935"), *VALUES[2:])):
            pdf = DocumentBytes(make_pdf([printed]), ".pdf")
        doc = self.parse(pdf)
        page = review_html(doc, pdf.raw, ".pdf", 10_000_000, 5_000_000)
        data = json.loads(re.search(rb'<script type="application/json" id="data">(.*?)</script>', page, re.S)[1])
        cells = data["groups"][0]["cells"]
        self.assertEqual([(c["r"], c["c"], c["xml"]["status"]) for c in cells if c["xml"]["status"] != "same_text"],
                         [(2, 1, "spacing"), (3, 2, "unresolved"), (4, 2, "different")])
        self.assertEqual([(c["value"], c["xml"]["text"]) for c in cells if c["xml"]["status"] != "same_text"],
                         [("Amber1", "Amber 1"), ("3", ""), ("12", "1 2")])
        self.assertEqual(page.count(b'id="xmlNotes"'), 1)
        self.assertEqual(page.count(b'id="xmlDiff"'), 1)
        self.assertEqual(doc["science_approval"], "none")

    def test_viewer_can_put_likely_readings_first_without_relabelling_the_difference(self):
        from litsearch.table_viewer import _xml_preview

        for pdf, xml, expected in (
                ("1 2", "12", True), ("0.90", "0.09", True), ("n.d.", "−0.8", True),
                ("<0.2 mg/L", "≤0.2 µg/L", True), ("3e−5", "3e−6", True),
                ("15.18±0.34gL〔上标 −1〕", "15.18 ± 0.34 g L〔上标 −1〕", True),
                ("2-propanol〔上标 41〕", "2-propanol〔文献标识 ref41〕", False),
                ("H〔下标 2〕O", "H₂O", False), ("Lee et al.84", "Lee et al.〔上标 84〕", False)):
            for left, right in ((pdf, xml), (xml, pdf)):
                with self.subTest(left=left, right=right):
                    check = {"text": right, "status": "different", "cell_id": "row1"}
                    item = _xml_preview(left, check)
                    self.assertEqual((item["status"], item["description"], item["text"]),
                                     ("different", "文字不同", right))
                    self.assertEqual(item.get("number", False), expected)
                    self.assertEqual(check, {"text": right, "status": "different", "cell_id": "row1"})
        for status in ("unresolved", "same_text", "spacing"):
            self.assertNotIn("number", _xml_preview("1.2", {"status": status, "text": "1.2"}))

    def test_companion_changes_are_rejected_without_export(self):
        from litsearch import table_crosscheck
        from litsearch.document_parse import main
        from litsearch.library_actions import review_table
        real = table_crosscheck.compare_tables

        def modify(*args):
            real(*args)
            self.path.write_bytes(self.path.read_bytes() + b" ")
        with patch.object(table_crosscheck, "compare_tables", side_effect=modify):
            with self.assertRaisesRegex(ParseError, "Source changed"):
                self.parse()
        source = self.root / "article.pdf"
        source.write_bytes(self.pdf.raw)
        self.source()
        self.path.write_bytes(self.path.read_bytes().replace(DOI.encode(), b"10.5555/other"))
        folder = self.root / "out"
        with redirect_stderr(io.StringIO()) as error:
            code = main([str(source), "--compare-jats", str(self.path), "--out-dir", str(folder)])
        self.assertEqual(code, 2)
        self.assertIn("PDF/XML", error.getvalue())
        self.assertFalse(folder.exists())
        with self.assertRaisesRegex(ValueError, "题名"):
            review_table(str(source), "1", str(self.root), compare_jats=str(self.path))
        self.assertEqual(set(self.root.iterdir()), {source, self.path})
        self.source()
        with redirect_stdout(io.StringIO()) as output:
            code = main([str(source), "--compare-jats", str(self.path), "--out-dir", str(folder)])
        self.assertEqual(code, 0)
        summary = json.loads(output.getvalue())["xml_comparison"]
        self.assertEqual((summary["compared_cells"], summary["spacing"]), (8, 0))
        self.assertNotIn(self.path.name, (folder / "document.json").read_text(encoding="utf-8"))

    def test_unknown_markers_do_not_create_equal_or_blank_readings(self):
        self.source(ROWS.replace("1 2", "<inline-graphic/>").replace("0.935", ""))
        rep = self.parse()
        by_row = {c["row"]: c for c in rep["tables"][0]["cells"] if c["column"] == 1}
        for i in (1, 3):
            self.assertEqual(by_row[i]["xml_check"]["status"], "unresolved")
            self.assertEqual(by_row[i]["status"], "unresolved")
            self.assertIn("check_xml_notation", by_row[i]["review_flags"])
        self.assertEqual(rep["xml_comparison"]["unresolved"], 2)

    @unittest.skipUnless(all(importlib.util.find_spec(m) for m in ("openpyxl", "pypdfium2")), "Review extras")
    def test_both_review_files_show_literal_differences_and_no_private_comparison_path(self):
        from openpyxl import load_workbook
        from litsearch.document_review import review_workbook
        from litsearch.table_viewer import review_html
        self.source(ROWS.replace('1 2', '=1+2&lt;/script&gt;'))
        doc = self.parse()
        with review_workbook(doc) as fp:
            book = load_workbook(fp)
        self.addCleanup(book.close)
        header, *rows = list(book["逐格复核"].values)
        last, = [r for r in rows if r[3:5] == (4, 2)]
        self.assertEqual(last[5], "12")
        self.assertEqual(last[header.index("同格 XML 原文与标注")], "=1+2</script>")
        self.assertEqual(last[header.index("PDF 与 XML")], "文字不同")
        self.assertFalse(any(c.data_type == "f" for sheet in book for row in sheet for c in row))
        self.assertIn(doc["xml_comparison"]["sha256"], str(list(book["来源与说明"].values)))
        page = review_html(doc, self.pdf.raw, ".pdf", 10_000_000, 5_000_000)
        self.assertNotIn(b"=1+2</script>", page)
        self.assertNotIn(self.path.name.encode(), page)
        data = json.loads(re.search(rb'<script type="application/json" id="data">(.*?)</script>', page, re.S)[1])
        self.assertEqual(data["groups"][0]["cells"][-1]["xml"]["text"], "=1+2</script>")
        self.assertTrue(data["groups"][0]["cells"][-1]["xml"]["number"])
        self.assertNotIn("number", doc["tables"][0]["cells"][-1]["xml_check"])
        self.assertEqual(data["xml_comparison"]["different"], 2)
        self.assertEqual(data["page_count"], 1)
