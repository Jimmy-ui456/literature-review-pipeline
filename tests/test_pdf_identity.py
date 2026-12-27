
"""A cited article is not necessarily the PDF in hand. Synthetic material only."""
from __future__ import annotations

import gc
import hashlib
import io
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
import weakref

from litsearch.models import Record
from litsearch.core import safe_pdf_name
from litsearch import pdfs
from litsearch.net import Response
from litsearch.pdfs import download_pdfs, enrich_from_pdfs, extract_text_from_pdf, pdf_matches_record


TITLE = "Reflectance measurements with a compact optical sensor"
DOI = "10.1234/synthetic-optical"
BODY = TITLE + "\nDOI: " + DOI + "\nResults\nThe survey measured visible light at both observation sites."


def example_pdf(heading="", metadata=TITLE, layer=""):
    from reportlab.pdfgen.canvas import Canvas

    out = io.BytesIO()
    canvas = Canvas(out, pagesize=(440, 560), invariant=True)
    canvas.setTitle(metadata)

    def paint():
        from PIL import Image, ImageDraw
        from reportlab.lib.utils import ImageReader

        mark = Image.new("RGBA", (220, 280), (255, 255, 255, 0))
        ImageDraw.Draw(mark).line([(15, 265), (205, 15)], fill=(255, 0, 0, 55), width=9)
        w, h = (66, 84) if layer == "logo" else (440, 560)
        canvas.drawImage(ImageReader(mark), 0, 0, width=w, height=h, mask="auto")

    if layer == "background":
        paint()
    if heading:
        canvas.drawString(25, 520, heading)
    for i, line in enumerate(BODY.splitlines()):
        canvas.drawString(25, 476 - i * 28, line)
    if layer in ("overlay", "logo"):
        paint()
    canvas.save()
    return out.getvalue()


class PdfIdentityTests(unittest.TestCase):
    def test_batch_releases_one_snapshot_before_reading_the_next(self):
        class Snapshot(bytearray):
            pass

        previous = []
        read = pdfs._read_pdf_snapshot

        def read_snapshot(path):
            if previous:
                gc.collect()
                self.assertIsNone(previous[-1]())
            data = Snapshot(read(path))
            previous.append(weakref.ref(data))
            return data

        def text_for(record, data, max_pages, cache):
            if data == b"conflict.pdf":
                raise pdfs.PageMarkerConflict("marker")
            return BODY

        names = ("first.pdf", "conflict.pdf", "last.pdf")
        with tempfile.TemporaryDirectory() as temp:
            records = []
            for name in names:
                path = Path(temp, name)
                path.write_bytes(name.encode())
                records.append(Record(TITLE, doi=DOI, pdf_file=str(path)))
            with patch.object(pdfs, "_read_pdf_snapshot", read_snapshot), patch.object(pdfs, "_identity_text", text_for):
                events = enrich_from_pdfs(records)
        self.assertEqual([event.status for event in events], ["failed"])
        self.assertEqual([rec.pdf_sha256 for rec in records],
                         [hashlib.sha256(b"first.pdf").hexdigest(), "", hashlib.sha256(b"last.pdf").hexdigest()])

    def test_input_stream_stays_open_for_lazy_pages_and_closes_on_return(self):
        release = Mock()

        def reader(source):
            def last_page():
                source.seek(0)
                return source.read().decode()

            return SimpleNamespace(close=release, pages=[SimpleNamespace(extract_text=lambda: "Opening"),
                                                         SimpleNamespace(extract_text=last_page)])

        with patch("pypdf.PdfReader", side_effect=reader) as opened:
            self.assertIn("[[PAGE 2]]\nFinal page", extract_text_from_pdf(b"Final page"))
            self.assertTrue(opened.call_args.args[0].closed)
            release.assert_called_once_with()

    def test_input_stream_closes_on_unreadable_or_held_pdf(self):
        with self.subTest(error="unreadable"):
            with patch("pypdf.PdfReader", side_effect=ValueError("broken input")) as opened:
                self.assertEqual(extract_text_from_pdf(b"bad"), "")
                self.assertTrue(opened.call_args.args[0].closed)
        for reason, error in ((pdfs.PdfIdentityHold("notice"), pdfs.PdfIdentityHold),
                              ("[[PAGE 9]]", pdfs.PageMarkerConflict),
                              (pdfs.FormTextHold(), None)):
            page = SimpleNamespace(extract_text=Mock(side_effect=[reason]))
            reader = SimpleNamespace(close=Mock(), pages=[SimpleNamespace(extract_text=lambda: BODY), page])
            with self.subTest(error=error), patch("pypdf.PdfReader", return_value=reader) as opened:
                if error:
                    with self.assertRaises(error):
                        extract_text_from_pdf(b"sample", for_identity=True)
                else:
                    partial = extract_text_from_pdf(b"sample", for_identity=True)
                    self.assertEqual(partial.held_page, 2)
                    self.assertIn(BODY, partial)
                self.assertTrue(opened.call_args.args[0].closed)
                reader.close.assert_called_once_with()

    @staticmethod
    def offline_client():
        client = Mock()
        client.get_json.return_value = {}
        client.get_bytes.side_effect = AssertionError("no URLs in this fixture")
        return client

    def test_download_budget_limits_requests_but_not_checks_of_local_files(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            url = "https://example.org/article.pdf"
            client = self.offline_client()
            client.get_bytes.side_effect = [Response(example_pdf(), "application/pdf", url, 200)]
            records = [Record(TITLE, doi=DOI, pdf_urls=[url]), Record(TITLE, doi=DOI),
                       Record(TITLE, doi="10.1234/missing", pdf_urls=[url],
                              pdf_identity_status="matched", review_status="approved",
                              evidence=[{"quote": "stale"}], pdf_sha256="a" * 64)]
            download_pdfs(records, root, client=client, email="", max_pdfs=1)
            self.assertEqual(client.get_bytes.call_count, 1)
            self.assertEqual(records[0].pdf_file, records[1].pdf_file)
            self.assertTrue(records[1].pdf_sha256)
            self.assertFalse(records[2].pdf_sha256 or records[2].evidence)
            self.assertNotEqual(records[2].review_status, "approved")

    def test_wrong_historical_association_cannot_hide_a_body_from_its_own_article(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            correct = Record(TITLE, doi=DOI)
            path = root / safe_pdf_name(correct)
            path.write_bytes(example_pdf())
            wrong = Record(TITLE, doi="10.1234/different", pdf_file=str(path))
            download_pdfs([wrong], root, client=self.offline_client(), email="")
            self.assertFalse(wrong.pdf_file)
            download_pdfs([correct], root, client=self.offline_client(), email="")
            self.assertEqual(correct.pdf_file, str(path.resolve()))
            self.assertEqual(correct.pdf_identity_status, "matched")

    def test_online_alternate_with_the_same_name_is_tried_after_the_first_is_rejected(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            rec = Record(TITLE, doi=DOI)
            (root / "a").mkdir()
            (root / "b").mkdir()
            first = root / "a" / safe_pdf_name(rec)
            other = root / "b" / safe_pdf_name(rec)
            first.write_bytes(example_pdf(heading="CORRECTION"))
            other.write_bytes(example_pdf())
            client = self.offline_client()
            events = download_pdfs([rec], root, client=client, email="")
            self.assertEqual([e.status for e in events if e.stage == "pdf_identity"], ["rejected", "success"])
            self.assertEqual(rec.pdf_file, str(other.resolve()))
            client.get_json.assert_not_called()

    def test_replaced_during_parse_cannot_be_approved_with_the_replacement_hash(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "old.pdf"
            path.write_bytes(example_pdf())
            rec = Record(TITLE, doi=DOI, pdf_file=str(path))

            def parse_and_replace(source, *args, **kwargs):
                text = extract_text_from_pdf(source, *args, **kwargs)
                path.write_bytes(example_pdf(heading="CORRECTION"))
                return text

            with patch.object(pdfs, "extract_text_from_pdf", side_effect=parse_and_replace):
                events = download_pdfs([rec], path.parent, client=self.offline_client(), email="")
            self.assertFalse(rec.pdf_file or rec.pdf_sha256)
            self.assertNotEqual(rec.pdf_identity_status, "matched")
            self.assertTrue(any(e.status == "rejected" and "变" in e.message for e in events))

    def test_bad_imported_path_does_not_cancel_other_identity_checks(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            rec = Record(TITLE, doi=DOI, pdf_file="broken\x00name.pdf")
            path = root / safe_pdf_name(rec)
            path.write_bytes(example_pdf())
            download_pdfs([rec], root, client=self.offline_client(), email="")
            self.assertEqual(rec.pdf_file, str(path.resolve()))
            self.assertTrue(rec.processing_warnings)

    def test_text_reuse_is_bound_to_current_bytes_and_page_limit_never_to_the_filename(self):
        cache = pdfs.PdfTextCache()
        with tempfile.TemporaryDirectory() as temp, patch.object(
            pdfs, "extract_text_from_pdf", wraps=extract_text_from_pdf
        ) as extract:
            root = Path(temp)
            rec = Record(TITLE, doi=DOI)
            path = root / safe_pdf_name(rec)
            path.write_bytes(example_pdf())
            download_pdfs([rec], root, client=self.offline_client(), email="", text_cache=cache)
            enrich_from_pdfs([rec], text_cache=cache)
            self.assertTrue(rec.results_excerpt)
            self.assertEqual(extract.call_count, 1)
            wrong = Record(TITLE, doi="10.1234/different", pdf_file=str(path))
            enrich_from_pdfs([wrong], text_cache=cache)
            self.assertEqual(wrong.pdf_identity_status, "mismatch_or_unconfirmed")
            self.assertFalse(wrong.results_excerpt or wrong.pdf_sha256)
            self.assertEqual(extract.call_count, 1)
            enrich_from_pdfs([rec], max_pages=1, text_cache=cache)
            self.assertEqual(extract.call_count, 2)
            path.write_bytes(example_pdf(metadata="RETRACTED: " + TITLE))
            enrich_from_pdfs([rec], text_cache=cache)
            self.assertEqual(extract.call_count, 3)
            self.assertFalse(rec.results_excerpt or rec.pdf_sha256)
            self.assertNotEqual(rec.pdf_identity_status, "matched")

    def test_no_cache_space_still_checks_each_snapshot(self):
        cache = pdfs.PdfTextCache(max_chars=1)
        body = example_pdf()
        with patch.object(pdfs, "extract_text_from_pdf", wraps=extract_text_from_pdf) as extract:
            self.assertEqual(cache.extract(body, 80), cache.extract(body, 80))
            self.assertEqual(extract.call_count, 2)

    def test_unrelated_cover_stops_identity_extraction_but_public_text_still_reads_later_pages(self):
        for heading in (BODY.replace(DOI, DOI + "-other"), BODY.replace(TITLE, "Different title"),
                        "Correction:\n" + BODY, ""):
            with self.subTest(heading=heading):
                first = SimpleNamespace(extract_text=lambda: heading)
                tail = Mock(return_value=BODY)
                reader = SimpleNamespace(pages=[first, SimpleNamespace(extract_text=tail)])
                with patch("pypdf.PdfReader", return_value=reader):
                    rec = Record(TITLE, doi=DOI)
                    self.assertTrue(pdfs._pdf_rejection_reason(rec, example_pdf(), text_cache=pdfs.PdfTextCache()))
                    tail.assert_not_called()
                    self.assertIn(BODY, extract_text_from_pdf(example_pdf()))
                    tail.assert_called_once()

    def test_matching_first_page_keeps_later_page_delimiter_checks(self):
        reader = SimpleNamespace(pages=[SimpleNamespace(extract_text=lambda: BODY),
                                        SimpleNamespace(extract_text=lambda: "[[PAGE 98]]")])
        with patch("pypdf.PdfReader", return_value=reader):
            reason = pdfs._pdf_rejection_reason(Record(TITLE, doi=DOI), example_pdf())
            self.assertIn("页码标记冲突", reason)

    def test_redirected_output_folder_does_not_receive_an_accepted_or_rejected_download(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve() / "library"
            root.mkdir()
            outside = root.parent / "other-project"
            outside.mkdir()
            resolve = Path.resolve

            def redirected(path, *args, **kwargs):
                if path in (root / "_litsearch_accepted", root / "_litsearch_rejected"):
                    return outside
                return resolve(path, *args, **kwargs)

            urls = ["https://example.org/update", "https://example.org/article"]
            client = self.offline_client()
            client.get_bytes.side_effect = [Response(body, "application/pdf", url, 200) for body, url in
                                            zip((example_pdf(heading="CORRECTION"), example_pdf()), urls)]
            rec = Record(TITLE, doi=DOI, pdf_urls=urls)
            with patch.object(Path, "resolve", redirected):
                events = download_pdfs([rec], root, client=client, email="")
            self.assertFalse(rec.pdf_file or rec.pdf_sha256)
            self.assertEqual(list(outside.iterdir()), [])
            self.assertEqual(list(root.iterdir()), [])
            self.assertEqual(sum(e.status == "failed" and "重定向" in e.message for e in events), 2)

    def test_notice_citing_the_original_is_not_the_article_even_if_both_identifiers_match(self):
        for prefix in ("Correction: ", "AUTHOR CORRECTION\n", "Publisher Correction to: ",
                       "Corrigendum to\n“", "Erratum for: ", "RETRACTION\n", "Retraction Note: ",
                       "WITHDRAWN: ", "RETRACTED\n", "Editorial Expression of Concern: ",
                       "Notice of republication\n", "Comment on: ", "Reply to “", "Table of Contents\n",
                       "更正声明\n", "撤稿通知：", "勘误\n", "目录\n"):
            for record in (Record(TITLE, doi=DOI), Record(TITLE, pmid="1234567")):
                with self.subTest(prefix=prefix, doi=record.doi):
                    text = "[[PAGE 1]]\nJournal header\n" + prefix + BODY + "\nPMID: 1234567"
                    self.assertFalse(pdf_matches_record(record, text))

    def test_explicit_status_labels_cannot_lend_the_original_their_pdf(self):
        for heading in ("RETRACTED ARTICLE:", "Withdrawn paper:", "ARTICLE RETRACTED",
                        "This publication has been retracted.", "This article was formally withdrawn.",
                        "R E T R A C T E D", "W\nI\nT\nH\nD\nR\nA\nW\nN", "RE\u00adTRACTED", "RE\u200bTRACTED",
                        "Publisher’s Correction:", "Author's correction to:", "Erratum in:",
                        "Editor's Note of Concern:", "Notice of correction:", "CORRECTION NOTICE", "勘误表",
                        "【已撤稿】", "本文已撤回。", "撤稿文章：", "编辑部更正声明",
                        "撤 稿 声 明：", "RE TRAC TED:", "WITH-\nDRAWN PAPER:", "ERR ATUM:"):
            for join in ("\n", " "):
                with self.subTest(heading=heading, join=join):
                    page = "Journal of Light\n" + heading + join + BODY
                    self.assertFalse(pdf_matches_record(Record(TITLE, doi=DOI), page))
        for suffix in (" [RETRACTED]", " (Withdrawn article)", "【已撤稿】"):
            with self.subTest(suffix=suffix):
                self.assertFalse(pdf_matches_record(Record(TITLE, doi=DOI), BODY.replace(TITLE, TITLE + suffix)))

    def test_status_words_in_prose_or_a_research_title_are_not_stamps(self):
        for header in ("R E T R A C T E D samples were excluded.", "Withdrawn samples were analysed.",
                       "Article retracted samples were excluded.", "Retraction dynamics in a mechanical probe",
                       "Author's correction factor for optical sensors", "This paper has been cited previously.",
                       "Correction of detector noise in optical systems", "本文已接收", "撤回材料的拉力", "勘误表的编制方式"):
            with self.subTest(header=header):
                page = header + "\n" + BODY + "\nPublisher’s Correction:\nR E T R A C T E D"
                self.assertTrue(pdf_matches_record(Record(TITLE, doi=DOI), page))

    def test_reference_section_must_not_supply_the_only_identity(self):
        for label in ("Reference", "References:", "Literature cited", "参考文献", "2. Bibliography"):
            with self.subTest(label=label):
                body = TITLE + "\nSome unrelated text.\n" + label + "\nhttps://doi.org/" + DOI
                self.assertFalse(pdf_matches_record(Record(TITLE, doi=DOI), body))

    def test_whole_title_boundaries_even_when_only_the_first_or_last_token_changes(self):
        for x, y in (("sonic", "ultrasonic"), ("visible", "invisible"), ("5", "≤ 5"), ("2", "-2")):
            with self.subTest(field=x):
                record = Record(x + " response of an optical sensor in low light", doi=DOI)
                other = y + " response of an optical sensor in low light\nDOI: " + DOI
                self.assertFalse(pdf_matches_record(record, other))
        record = Record(TITLE, doi=DOI)
        self.assertFalse(pdf_matches_record(record, TITLE + "s\nDOI: " + DOI))
        self.assertTrue(pdf_matches_record(record, TITLE + "s\n" + BODY))
        self.assertTrue(pdf_matches_record(record, BODY.replace("compact optical", "compactoptical")))
        self.assertFalse(pdf_matches_record(record, "Correction of " + BODY))

    def test_symbols_cannot_supply_missing_title_characters(self):
        for title in ("X" + "/" * 40, "Optical/optical/optical/ABC", "5% " * 14):
            with self.subTest(title=title):
                self.assertFalse(pdf_matches_record(Record(title, doi=DOI), title + "\nDOI: " + DOI))

    def test_contents_as_the_first_word_of_a_wrapped_research_title(self):
        title = "Contents and structure of an optical reference library"
        rec = Record(title, doi=DOI)
        self.assertTrue(pdf_matches_record(rec, title.replace(" ", "\n", 1) + "\nDOI: " + DOI))
        self.assertFalse(pdf_matches_record(rec, "Contents\nJournal index\n" + title + "\nDOI: " + DOI))

    def test_technical_terms_body_discussion_and_wrapped_titles_are_allowed(self):
        for title in ("Error correction for optical measurements under dim light",
                      "Correction of detector gain using optical measurements",
                      "Measuring the retraction of a mechanical probe",
                      "A response to heating in optical fiber",
                      "Response to heating in optical fiber",
                      "Optical reference standards for image correction"):
            record = Record(title, doi=DOI)
            opening = title.replace("optical measurements", "optical\nmeasurements")
            with self.subTest(title=title):
                self.assertTrue(pdf_matches_record(record, "Original research\n" + opening + "\nDOI: " + DOI +
                                                   "\nAbstract\nCorrection: an example in the discussion."))

    def test_cover_signals_are_independent_of_text_and_hold_only_the_pdf(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "candidate.pdf"
            for kind, options, accept in (
                    ("article", {}, True), ("correction", {"heading": "AUTHOR CORRECTION"}, False),
                    ("stored title", {"metadata": "RETRACTED: " + TITLE}, False),
                    ("retracted article", {"metadata": "RETRACTED ARTICLE: " + TITLE}, False),
                    ("spaced stamp", {"heading": "R E T R A C T E D"}, False),
                    ("in prose", {"heading": "Withdrawn samples were analysed."}, True),
                    ("unknown stamp", {"layer": "overlay"}, False),
                    ("background", {"layer": "background"}, True), ("logo", {"layer": "logo"}, True)):
                with self.subTest(kind=kind):
                    raw = example_pdf(**options)
                    path.write_bytes(raw)
                    self.assertIn(TITLE, extract_text_from_pdf(path))
                    row = Record(TITLE, doi=DOI, pdf_file=str(path), identity_status="verified",
                                 review_status="approved", evidence=[{"id": "old", "eligible": True}],
                                 corresponding_author="Old PDF contact")
                    events = enrich_from_pdfs([row])
                    self.assertEqual(row.identity_status, "verified")
                    self.assertEqual(row.pdf_identity_status, "matched" if accept else "mismatch_or_unconfirmed")
                    self.assertEqual(row.pdf_sha256, hashlib.sha256(raw).hexdigest() if accept else "")
                    self.assertEqual(bool(row.results_excerpt), accept)
                    self.assertEqual(row.evidence, [])
                    self.assertNotEqual(row.corresponding_author, "Old PDF contact")
                    self.assertNotEqual(row.review_status, "approved")
                    if not accept:
                        self.assertTrue(any(event.stage == "pdf_identity" and event.status == "rejected"
                                            for event in events))
                        self.assertIn("核对", " ".join(row.processing_warnings))

    def test_rejected_notice_does_not_spend_the_download_success_budget(self):
        notice, article = example_pdf(heading="RETRACTION"), example_pdf()
        urls = ["https://example.org/notice.pdf", "https://example.org/article.pdf"]
        client = Mock()
        client.get_json.side_effect = AssertionError("No further lookup needed")
        client.get_bytes.side_effect = [Response(body, "application/pdf", url, 200)
                                        for body, url in zip((notice, article), urls)]
        record = Record(TITLE, doi=DOI, pdf_urls=urls)
        with tempfile.TemporaryDirectory() as temp:
            events = download_pdfs([record], Path(temp), client=client, email="", max_pdfs=1)
            self.assertEqual(client.get_bytes.call_count, 2)
            self.assertEqual(Path(record.pdf_file).read_bytes(), article)
            self.assertTrue(any("通知" in e.message for e in events if e.status == "rejected"))
            self.assertFalse(any("通知" in warning for warning in record.processing_warnings))

    def test_download_rejection_survives_extraction_without_a_body_and_clears_after_repair(self):
        url = "https://example.org/notice.pdf"
        rec = Record(TITLE, doi=DOI, pdf_urls=[url])
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            client = self.offline_client()
            client.get_bytes.side_effect = [Response(example_pdf(heading="RETRACTION"), "application/pdf", url, 200)]
            download_pdfs([rec], root, client=client, email="")
            enrich_from_pdfs([rec])
            self.assertFalse(rec.pdf_file or rec.pdf_sha256 or rec.results_excerpt)
            self.assertEqual(rec.pdf_identity_status, "mismatch_or_unconfirmed")
            self.assertTrue(any("通知" in warning for warning in rec.processing_warnings))
            (root / safe_pdf_name(rec)).write_bytes(example_pdf())
            enrich_from_pdfs([rec], offline_pdf_dir=root)
            self.assertEqual(rec.pdf_identity_status, "matched")
            self.assertFalse(any("通知" in warning for warning in rec.processing_warnings))
