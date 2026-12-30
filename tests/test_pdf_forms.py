"""A PDF Form can include a much larger drawing than the area displayed on the page."""
import importlib.util
import io
import tempfile
import unittest
from pathlib import Path

from litsearch.document_parse import DocumentBytes, Options, parse_document
from litsearch.document_review import _page_overview
from litsearch.models import Record
from litsearch.pdfs import PdfTextCache, _pdf_rejection_reason, enrich_from_pdfs, extract_text_from_pdf
from litsearch.review_queue import _check_issues
from tests.test_pdf_regions import make_pdf


def panel(pdf):
    pdf.setFont("Helvetica", 10)
    pdf.drawString(52, 627, "Table 2. Test panels")
    for x in (50, 155, 260):
        pdf.line(x, 610, x, 530)
    for i in range(5):
        pdf.line(50, 610 - i * 20, 260, 610 - i * 20)
    for i, (first, last) in enumerate((("Label", "Index"), ("Amber", "2.3"), ("Slate", "0.19"), ("Stone", "0"))):
        pdf.drawString(57, 595 - 20 * i, first)
        pdf.drawString(163, 595 - 20 * i, last)


def figure(pdf, *, ink=False, false_grid=False, reference=False, full=False):
    pdf.beginForm("full" if full else "layer", 15, 20, 330, 660 if full else 120)
    pdf.setFont("Helvetica", 9)
    pdf.drawString(40, 75, "Visible figure legend")
    if ink:
        pdf.drawString(167, 554, "777")
        pdf.drawString(50, 415, "Invisible")
        pdf.line(50, 545, 260, 545)
    if false_grid:
        panel(pdf)
    pdf.endForm()
    pdf.doForm("full" if full else "layer")
    if reference:
        panel(pdf)


_TITLE = "An illustrated atlas of street lighting"
_DOI = "10.1234/light.2026"
_BODY = "Street lamps near the station were inspected on twelve consecutive evenings."


def _opening(p):
    p.drawString(40, 610, _TITLE)
    p.drawString(40, 580, _DOI)


def _form(p, *, title=False, full=False, reverse=False):
    p.drawString(40, 700, "Visible running head")
    top = 675 if full else 180
    p.beginForm("panel", 10, top if reverse else 20, 540, 20 if reverse else top)
    p.drawString(40, 70, "Visible legend")
    if title:
        _opening(p)
    else:
        p.drawString(40, 530, "Results")
        p.drawString(40, 508, _BODY)
    p.endForm()
    p.doForm("panel")


@unittest.skipUnless(importlib.util.find_spec("reportlab"), "PDF generation")
class FormEvidenceTests(unittest.TestCase):
    def test_clipped_title_and_doi_do_not_identify_an_article(self):
        record = Record(_TITLE, doi=_DOI)
        data = make_pdf([lambda p: _form(p, title=True)])
        self.assertIn(_TITLE, extract_text_from_pdf(data))
        self.assertIn("裁切", _pdf_rejection_reason(record, data))
        full = make_pdf([lambda p: _form(p, title=True, full=True)])
        self.assertEqual(_pdf_rejection_reason(record, full), "")

    def test_reversed_form_corners_keep_visible_titles_and_reject_hidden_ones(self):
        record = Record(_TITLE, doi=_DOI)
        full = make_pdf([lambda p: _form(p, title=True, full=True, reverse=True)])
        self.assertEqual(_pdf_rejection_reason(record, full), "")
        clipped = make_pdf([lambda p: _form(p, title=True, reverse=True)])
        self.assertIn("裁切", _pdf_rejection_reason(record, clipped))

    def test_nested_form_names_have_local_scope(self):
        from pypdf import PdfReader, PdfWriter
        from pypdf.generic import NameObject

        def draw(p):
            p.beginForm("stamp", 0, 0, 180, 150)
            p.drawString(33, 59, "Visible stamp")
            p.endForm()
            p.beginForm("container", 0, 0, 180, 150)
            p.doForm("stamp")
            p.endForm()
            p.doForm("container")
            _opening(p)

        source = make_pdf([draw, lambda p: _form(p, title=True)])
        doc = PdfWriter(clone_from=PdfReader(io.BytesIO(source)))
        front, other = doc.pages
        obj = front["/Resources"]["/XObject"]
        slot = NameObject("/FormXob.stamp")
        hidden = other["/Resources"]["/XObject"].raw_get("/FormXob.panel")
        obj[slot] = hidden
        stream = io.BytesIO()
        doc.write(stream)
        record = Record(_TITLE, doi=_DOI)
        self.assertEqual(_pdf_rejection_reason(record, stream.getvalue(), max_pages=1), "")
        obj["/FormXob.container"]["/Resources"]["/XObject"][slot] = hidden
        stream = io.BytesIO()
        doc.write(stream)
        self.assertIn("裁切", _pdf_rejection_reason(record, stream.getvalue(), max_pages=1))

    def test_cached_clipped_body_never_supplies_results_or_leaves_an_old_quote(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "article.pdf"
            path.write_bytes(make_pdf([_opening, _form]))
            rec = Record(_TITLE, doi=_DOI, pdf_file=str(path), results_excerpt="old", results_pages=[1])
            cache = PdfTextCache()
            self.assertIn(_BODY, extract_text_from_pdf(path))
            self.assertEqual(_pdf_rejection_reason(rec, path, text_cache=cache), "")
            for _ in range(2):
                events = enrich_from_pdfs([rec], text_cache=cache)
                self.assertEqual(rec.pdf_identity_status, "matched")
                self.assertEqual((rec.results_excerpt, rec.results_pages), ("", []))
                self.assertEqual(sum("裁切" in w for w in rec.processing_warnings), 1)
                self.assertIn("裁切", _check_issues(rec))
                self.assertTrue(any("第2页" in e.message for e in events))
            path.write_bytes(make_pdf([_opening, lambda p: _form(p, full=True)]))
            enrich_from_pdfs([rec], text_cache=cache)
            self.assertIn(_BODY, rec.results_excerpt)
            self.assertEqual(rec.results_pages, [2])
            self.assertNotIn("裁切", _check_issues(rec))
            self.assertFalse(any("裁切" in s for s in rec.processing_warnings))


@unittest.skipUnless(all(importlib.util.find_spec(m) for m in ("pdfplumber", "reportlab")), "PDF extras")
class FormClipTests(unittest.TestCase):
    def read(self, *draw, **opts):
        return parse_document(DocumentBytes(make_pdf(draw), ".pdf"), Options(**opts))

    def test_descending_form_coordinates_still_define_a_clip(self):
        page = self.read(lambda p: _form(p, reverse=True))["pages"][0]
        self.assertIn("Visible legend", page["native"]["text"])
        self.assertNotIn(_BODY, page["native"]["text"])

    def test_outside_form_cannot_supply_a_table_but_inside_stays_visible(self):
        report = self.read(lambda p: figure(p, false_grid=True), lambda p: figure(p, false_grid=True, full=True))
        self.assertEqual([t["page"] for t in report["tables"] if t["cells"]], [2])
        first, second = report["pages"]
        self.assertNotIn("table_regions", first)
        self.assertNotIn("Amber", first["native"]["text"])
        self.assertGreater(first["native"]["form_exclusions"]["line"], 0)
        self.assertNotIn("form_exclusions", second["native"])
        for page in (first, second):
            self.assertIn("Visible figure legend", page["native"]["text"])

    def test_clipped_characters_cannot_change_a_decimal_or_split_visible_rows(self):
        doc = self.read(lambda p: figure(p, ink=True, reference=True))
        page = doc["pages"][0]
        self.assertFalse(page["errors"])
        self.assertNotIn("Invisible", page["native"]["text"])
        self.assertEqual(page["native"]["form_exclusions"], {"char": 12, "line": 1})
        self.assertIn("裁切", str(list(_page_overview(doc))))
        baseline = self.read(lambda p: figure(p, reference=True))
        self.assertEqual([t["raw_matrix"] for t in doc["tables"]], [t["raw_matrix"] for t in baseline["tables"]])
        self.assertEqual(doc["tables"][0]["raw_matrix"][2][1], "0.19")
        self.assertEqual(doc["ai_status"], "pending")
        self.assertIsNone(doc["human_review"])

    def test_form_transform_and_manual_area_are_in_page_coordinates(self):
        def shifted(p):
            p.saveState()
            p.translate(80, 80)
            p.scale(.7, .7)
            figure(p, false_grid=True)
            p.restoreState()
            p.setFont("Helvetica", 9)
            p.drawString(80, 50, "On the page")
        report = self.read(shifted)
        text = report["pages"][0]["native"]["text"]
        self.assertIn("Visible figure legend", text)
        self.assertIn("On the page", text)
        self.assertNotIn("Test panels", text)
        area = self.read(shifted, pages="1", table_area="5,15,85,60")
        self.assertNotIn("Amber", area["pages"][0]["native"]["text"])
        self.assertFalse(any(t["cells"] for t in area["tables"]))

    def test_visible_coincident_text_and_border_crossing_ink_are_preserved(self):
        def draw(p):
            p.beginForm("layer", 0, 0, 200, 150)
            p.setFont("Helvetica", 10)
            p.drawString(25, 350, "A")
            p.drawString(25, 146, "B")
            p.drawString(25, 270, "C")
            p.endForm()
            p.doForm("layer")
            p.setFont("Helvetica", 10)
            p.drawString(25, 350, "A")
        native = self.read(draw)["pages"][0]["native"]
        self.assertIn("A", native["text"])
        self.assertIn("B", native["text"])
        self.assertNotIn("C", native["text"])

    @unittest.skipUnless(importlib.util.find_spec("pypdfium2"), "PDF rendering")
    def test_nonprinting_layer_gives_identical_raster_as_control(self):
        import pypdfium2

        def pixels(ink):
            with pypdfium2.PdfDocument(make_pdf([lambda p: figure(p, ink=ink, reference=True)])) as doc:
                page = doc[0]
                try:
                    bitmap = page.render(scale=1)
                    try:
                        return bytes(bitmap.buffer)
                    finally:
                        bitmap.close()
                finally:
                    page.close()

        self.assertEqual(pixels(False), pixels(True))
