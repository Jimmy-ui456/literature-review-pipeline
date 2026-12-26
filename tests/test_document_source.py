import hashlib
import importlib.util
import io
import json
import shutil
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest.mock import patch

from litsearch.document_parse import DocumentBytes, Options, ParseError, parse_bounded
from litsearch.document_source import main, read_source
from litsearch.net import Response


DOI = "10.0000/synthetic"
URL = "https://example.org/paper"
FRONT = f'<front><article-meta><article-id pub-id-type="doi">{DOI}</article-id></article-meta></front>'


def mock_response(raw: bytes):
    response = Response(raw, "application/octet-stream", f"{URL}?token=synthetic#anchor", 200)
    return patch("litsearch.document_source.HttpClient.request", return_value=response)


class JATSSourceTests(unittest.TestCase):
    def test_cli_reads_jats_body_and_records_source(self):
        raw = f"""
        <!DOCTYPE pmc-articleset SYSTEM "https://example.org/unused.dtd">
        <pmc-articleset><article>{FRONT}<body><sec><title>Results</title>
          <p>One <italic>synthetic</italic> sentence.</p>
          <table-wrap id="t1"><caption><p>Table caption</p></caption><table><tr><td>9</td></tr></table></table-wrap>
        </sec></body></article></pmc-articleset>""".strip().encode()
        stdout = io.StringIO()
        with mock_response(raw) as request, redirect_stdout(stdout):
            self.assertEqual(main([URL, "--doi", DOI]), 0)
        self.assertEqual(request.call_args.kwargs["max_bytes"], 20_000_000)
        report = json.loads(stdout.getvalue())
        self.assertEqual(report["identity"], "matched_front_matter_doi")
        self.assertEqual(report["source_sha256"], hashlib.sha256(raw).hexdigest())
        self.assertEqual(report["source_bytes"], len(raw))
        self.assertEqual(report["url"], f"{URL}?REDACTED")
        self.assertTrue(report["retrieved_at_utc"].endswith("+00:00"))
        _, paragraph, table = report["blocks"]
        self.assertEqual(paragraph["anchor"], "body/sec[1]/p[2]")
        self.assertEqual(paragraph["text"], "One synthetic sentence.")
        self.assertEqual(table["text"], "Table caption")
        self.assertTrue(table["table_visual_check_required"])

    def test_rejects_abstract_in_place_of_body_or_wrong_doi(self):
        for raw, expected in (
            (f"<article>{FRONT}<abstract><p>Only an abstract.</p></abstract></article>", "no article body"),
            (f"<article>{FRONT.replace(DOI, '10.0000/other')}<body><p>Text.</p></body></article>",
             "does not match"),
            (f'<article>{FRONT}<body><p> </p></body></article>', "no extractable paragraphs"),
        ):
            with self.subTest(expected=expected), mock_response(raw.encode()):
                with self.assertRaisesRegex(ValueError, expected):
                    read_source(URL, DOI)

    def test_cli_rejects_internal_dtd_and_writes_no_report(self):
        raw = f'<!DOCTYPE article [<!ELEMENT article ANY>]><article>{FRONT}<body><p>Text</p></body></article>'
        stdout, stderr = io.StringIO(), io.StringIO()
        with mock_response(raw.encode("utf-16")), redirect_stdout(stdout), redirect_stderr(stderr):
            self.assertEqual(main([URL, "--doi", DOI]), 2)
        self.assertEqual(stdout.getvalue(), "")
        self.assertIn("internal DTD", stderr.getvalue())

    def test_jats_finds_nested_paragraphs_and_keeps_tables_out_of_prose(self):
        raw = f"""<article>{FRONT}<body><sec id="methods">
          <p>Before <table-wrap id="t1"><caption>Table caption</caption>
            <table><tr><td>unverified table value</td></tr></table>
          </table-wrap> after.</p>
          <list><list-item><p>Report A &amp; B.</p></list-item></list>
        </sec></body></article>""".encode()
        with mock_response(raw):
            report = read_source(URL, DOI)
        paragraph, table, listed_paragraph = report["blocks"]
        self.assertEqual(paragraph["text"], "Before after.")
        self.assertEqual(table["text"], "Table caption")
        self.assertTrue(table["table_visual_check_required"])
        self.assertEqual(listed_paragraph["text"], "Report A & B.")
        self.assertEqual(listed_paragraph["anchor"], "body/sec[1]/list[2]/list-item[1]/p[1]")

    def test_jats_does_not_silently_drop_an_unresolved_entity(self):
        raw = f"""<!DOCTYPE article SYSTEM "https://example.org/unused.dtd">
        <article>{FRONT}<body><p>Measured &alpha; value: 4.</p></body></article>""".encode()
        stdout, stderr = io.StringIO(), io.StringIO()
        with mock_response(raw), redirect_stdout(stdout), redirect_stderr(stderr):
            self.assertEqual(main([URL, "--doi", DOI]), 2)
        self.assertEqual(stdout.getvalue(), "")
        self.assertIn("Unresolved JATS XML entity: alpha", stderr.getvalue())


@unittest.skipUnless(importlib.util.find_spec("reportlab"), "reportlab fixture dependency is unavailable")
class PDFSourceTests(unittest.TestCase):
    @staticmethod
    def pdf(*, scanned: bool = False) -> bytes:
        from reportlab.pdfgen import canvas

        buffer = io.BytesIO()
        document = canvas.Canvas(buffer)
        if scanned:
            from PIL import Image, ImageDraw, ImageFont
            from reportlab.lib.utils import ImageReader

            image = Image.new("RGB", (670, 150), "white")
            ImageDraw.Draw(image).text(
                (15, 20), "SYNTHETIC SCANNED DOCUMENT",
                font=ImageFont.load_default(size=35), fill="black",
            )
            document.drawImage(ImageReader(image), 30, 580, width=520, preserveAspectRatio=True)
        else:
            document.drawString(72, 720, "SYNTHETIC FIRST PAGE")
            document.showPage()
            document.drawString(72, 720, "SYNTHETIC SECOND PAGE")
        document.save()
        return buffer.getvalue()

    def test_bounded_worker_parses_pdf_bytes_with_no_local_path(self):
        raw = self.pdf()
        report = parse_bounded(DocumentBytes(raw, ".pdf"), Options(pages="2"))
        self.assertIsNone(report["source"]["path"])
        self.assertEqual(report["source"]["sha256"], hashlib.sha256(raw).hexdigest())
        with self.assertRaisesRegex(ParseError, "max_input_bytes"):
            parse_bounded(DocumentBytes(raw, ".pdf"), Options(max_input_bytes=len(raw) - 1))

    def test_remote_pdf_requires_pages_keeps_selected_text_and_requests_identity_check(self):
        raw = self.pdf()
        with mock_response(raw):
            with self.assertRaisesRegex(ValueError, "Specify a PDF page range"):
                read_source(URL, DOI)
            report = read_source(URL, DOI, pages="2")
        self.assertEqual(report["source_sha256"], hashlib.sha256(raw).hexdigest())
        self.assertEqual(report["identity"], "verify_title_and_doi_against_first_page")
        self.assertEqual(report["total_pages"], 2)
        self.assertEqual([page["page"] for page in report["pages"]], [2])
        self.assertIn("SYNTHETIC SECOND PAGE", report["pages"][0]["text"])

    @unittest.skipUnless(
        shutil.which("tesseract") and importlib.util.find_spec("pypdfium2")
        and importlib.util.find_spec("PIL"),
        "OCR dependencies are unavailable",
    )
    def test_scanned_pdf_uses_ocr_without_promoting_its_evidence_status(self):
        with mock_response(self.pdf(scanned=True)):
            report = read_source(URL, DOI, pages="1", ocr="auto")
        self.assertEqual(report["status"], "extracted_pending_review")
        self.assertFalse(report["pages"][0]["text"].strip())
        self.assertIn("SYNTHETIC", report["pages"][0]["ocr"]["text"])


if __name__ == "__main__":
    unittest.main()
