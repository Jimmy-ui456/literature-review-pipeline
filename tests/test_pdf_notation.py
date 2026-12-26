"""Printed exponents are often positioned glyphs, not Unicode superscripts."""
import io
import tempfile
import unittest
from pathlib import Path

from litsearch.evidence import build_evidence_cards
from litsearch.models import Record
from litsearch.pdfs import enrich_from_pdfs, extract_text_from_pdf
from litsearch.topics import load_topic

TITLE = "Optical measurements from a simulated reference sensor"
DOI = "10.1234/optical-test"


def paper(mode: str, exp: str, *, separate_page=False, tail="%", gap=0, dy=5, height=8):
    from reportlab.pdfbase.pdfmetrics import stringWidth
    from reportlab.pdfgen.canvas import Canvas

    out = io.BytesIO()
    pdf = Canvas(out, pagesize=(570, 600), invariant=True)
    pdf.setTitle(TITLE)
    pdf.drawString(25, 560, TITLE)
    pdf.drawString(25, 536, "DOI: " + DOI)
    if separate_page:
        pdf.showPage()
    pdf.drawString(25, 480, "Results")
    left = "The sensor showed a reading of 10"
    right = tail + " on the calibrated reference."
    x, y = 25, 446
    if mode == "rise":
        text = pdf.beginText(x, y)
        text.setFont("Helvetica", 12)
        text.textOut(left)
        text.setRise(dy)
        text.setFont("Helvetica", height)
        text.textOut(exp)
        text.setRise(0)
        text.setFont("Helvetica", 12)
        text.textOut(right)
        pdf.drawText(text)
    elif mode == "position":
        pdf.drawString(x, y, left)
        x += stringWidth(left, "Helvetica", 12) + gap
        pdf.setFont("Helvetica", height)
        pdf.drawString(x, y + dy, exp)
        pdf.setFont("Helvetica", 12)
        pdf.drawString(x + stringWidth(exp, "Helvetica", height), y, right)
    else:
        pdf.drawString(x, y, left + exp + right)
    pdf.save()
    return out.getvalue()


class PDFNotationTests(unittest.TestCase):
    def test_raised_numbers_in_a_measurement_reach_cards_without_numeric_conversion(self):
        for mode in ("rise", "position"):
            for exp, expected in (("2", "10²%"), ("-3", "10⁻³%"), ("+12", "10⁺¹²%")):
                for new_page in (False, True):
                    with self.subTest(mode=mode, exp=exp, new_page=new_page), tempfile.TemporaryDirectory() as folder:
                        path = Path(folder) / "paper.pdf"
                        raw = paper(mode, exp, separate_page=new_page)
                        path.write_bytes(raw)
                        rec = Record(TITLE, doi=DOI, pdf_file=str(path), identity_status="verified")
                        enrich_from_pdfs([rec])
                        # A separately positioned unit can acquire a word space
                        # in pypdf. Preserve the source spacing in the quote.
                        self.assertIn(expected, rec.results_excerpt.replace(" %", "%"))
                        build_evidence_cards(rec, load_topic())
                        self.assertEqual(len(rec.evidence), 1)
                        card = rec.evidence[0]
                        self.assertEqual(len(card["quantity_candidates"]), 1)
                        value = card["quantity_candidates"][0]
                        self.assertIn(value, card["quote"])
                        self.assertEqual(value.replace(" %", "%"), expected)
                        self.assertEqual(card["pages"], [2 if new_page else 1])
                        self.assertEqual(card["quote"], rec.results_excerpt[card["start"]:card["end"]])
        self.assertEqual(card["extractor_version"], "1.2.1")

    def test_normal_digits_lowered_numbers_other_columns_and_references_are_not_raised(self):
        for mode, opts in (("plain", {}), ("position", {"dy": 0}), ("position", {"dy": -5}),
                           ("position", {"gap": 175}), ("position", {"dy": 18}), ("rise", {"tail": " references"}),
                           ("position", {"height": 12}), ("rise", {"dy": 0})):
            with self.subTest(mode=mode, opts=opts):
                raw = paper(mode, "2", **opts)
                self.assertNotIn("10²", extract_text_from_pdf(raw, for_identity=True))
        self.assertIn("102%", extract_text_from_pdf(paper("plain", "2"), for_identity=True))

    def test_physical_glyph_repair_is_optional_for_the_raw_text_reader(self):
        data = paper("rise", "2")
        self.assertIn("102%", extract_text_from_pdf(data))
        self.assertIn("10²%", extract_text_from_pdf(data, for_identity=True))
