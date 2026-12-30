import csv
import hashlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from litsearch.cli import _validate_args, build_parser, run
from litsearch.core import extract_results_like, safe_pdf_name
from litsearch.evidence import build_evidence_cards
from litsearch.models import Record
from litsearch.net import Response
from litsearch.outputs import write_records_json
from litsearch.pdfs import PdfIndex, download_pdfs, enrich_from_pdfs, extract_text_from_pdf, pdf_matches_record
from litsearch.topics import load_topic


TITLE = "Metabolic engineering for pantothenate production in Escherichia coli"
DOI = "10.1234/pantothenate"
RIGHT_TEXT = f"{TITLE}\nDOI: {DOI}\nResults\nPantothenate production reached 1.2 g/L."


def fake_pdf(marker: bytes) -> bytes:
    return b"%PDF-1.7\n" + marker + b"x" * 1200


class FakeClient:
    def __init__(self, responses):
        self.responses = responses
        self.requested = []

    def get_json(self, url, timeout):
        raise AssertionError("discovery must not use a real client in this test")

    def get_bytes(self, url, timeout, max_bytes):
        self.requested.append(url)
        return Response(self.responses[url], "application/pdf", url + "?redirect=1", 200)


def fake_extract(path, max_pages=80, *, for_identity=False, expected_record=None):
    content = path if isinstance(path, bytes) else Path(path).read_bytes()
    if b"CORRUPT" in content:
        return ""
    if b"WRONG" in content:
        return "An unrelated paper\nDOI: 10.1234/other\nResults\nNo match."
    if b"SUPPLEMENT" in content:
        return f"Supporting Information\n{RIGHT_TEXT}"
    return RIGHT_TEXT


class PublicationPdfRecoveryTests(unittest.TestCase):
    def test_offline_cli_does_not_count_missing_or_nonfile_historical_paths(self):
        for nonfile, has_candidate in ((False, False), (True, False), (False, True), (True, True)):
            with self.subTest(nonfile=nonfile, has_candidate=has_candidate), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                library = root / "pdfs"
                library.mkdir()
                historical = library / "historical.pdf"
                if nonfile:
                    historical.mkdir()
                rec = Record(title=TITLE, doi=DOI, pdf_file=str(historical))
                candidate = library / safe_pdf_name(rec)
                if has_candidate:
                    candidate.write_bytes(fake_pdf(b"RIGHT"))
                source, output = root / "input.json", root / "output"
                write_records_json(source, [rec])
                parser = build_parser()
                args = parser.parse_args([
                    "--from-json", str(source), "--out-dir", str(output), "--cache-dir", str(root / "cache"),
                    "--pdf-dir", str(library),
                ])
                _validate_args(parser, args)
                with patch("litsearch.net.HttpClient.get_json", side_effect=AssertionError("unexpected network")), \
                     patch("litsearch.pdfs.extract_text_from_pdf", side_effect=fake_extract):
                    counts = run(args)
                self.assertEqual(counts["with_pdf"], int(has_candidate))
                with (output / "download_coverage.csv").open(encoding="utf-8-sig", newline="") as handle:
                    coverage, = csv.DictReader(handle)
                self.assertEqual(coverage["PDF路径"], str(candidate.resolve()) if has_candidate else "")
                self.assertEqual(coverage["PDF状态"], "已下载/已关联" if has_candidate else "未取得可验证PDF")
                row, = json.loads((output / "all_screened_records.json").read_text(encoding="utf-8"))
                self.assertEqual(row["pdf_file"], coverage["PDF路径"])
                events = [json.loads(line) for line in (output / "events.jsonl").read_text(encoding="utf-8").splitlines()]
                audit = next(event for event in events if event["url"] and Path(event["url"]) == historical)
                self.assertEqual((audit["stage"], audit["status"]), ("pdf_identity", "rejected"))
                self.assertIn("不存在或不是普通文件", audit["message"])

    def test_offline_reuses_a_matching_historical_path_even_after_a_rejection(self):
        for replaced in (False, True):
            with self.subTest(replaced=replaced), tempfile.TemporaryDirectory() as directory:
                library = Path(directory).resolve()
                old = library / "old.pdf"
                body = fake_pdf(b"RIGHT")
                old.write_bytes(body)
                ledger = library / ".litsearch_pdf_rejections.json"
                rejected = fake_pdf(b"WRONG") if replaced else body
                ledger_text = json.dumps({str(old.resolve()): hashlib.sha256(rejected).hexdigest()})
                ledger.write_text(ledger_text, encoding="utf-8")
                rec = Record(title=TITLE, doi=DOI, pdf_file=str(old))
                (library / safe_pdf_name(rec)).write_bytes(fake_pdf(b"CORRUPT"))
                with patch("litsearch.pdfs.extract_text_from_pdf", side_effect=fake_extract) as extract:
                    events = enrich_from_pdfs([rec], offline_pdf_dir=library)
                extract.assert_called_once_with(body, max_pages=80, for_identity=True, expected_record=rec)
                self.assertEqual(Path(rec.pdf_file), old)
                self.assertEqual(rec.pdf_sha256, hashlib.sha256(body).hexdigest())
                self.assertEqual([(event.status, Path(event.url)) for event in events], [("success", old)])
                self.assertEqual(ledger.read_text(encoding="utf-8"), ledger_text)

    def test_offline_failed_candidates_leave_an_accurate_audit_and_no_stale_evidence(self):
        for fallback in (None, b"WRONG", b"CORRUPT"):
            with self.subTest(fallback=fallback), tempfile.TemporaryDirectory() as directory:
                library = Path(directory).resolve()
                old = library / "old.pdf"
                old.write_bytes(fake_pdf(b"WRONG"))
                rec = Record(title=TITLE, doi=DOI, pdf_file=str(old), pdf_sha256="f" * 64,
                             pdf_identity_status="matched", results_excerpt="Stale result", results_pages=[9],
                             evidence=[{"id": "stale", "eligible": True}])
                candidate = library / safe_pdf_name(rec)
                if fallback:
                    candidate.write_bytes(fake_pdf(fallback))
                with patch("litsearch.pdfs.extract_text_from_pdf", side_effect=fake_extract):
                    events = enrich_from_pdfs([rec], offline_pdf_dir=library)
                expected = [("pdf_identity", "rejected", old)]
                if fallback:
                    expected.append(("pdf_extract", "failed", candidate) if fallback == b"CORRUPT"
                                    else ("pdf_identity", "rejected", candidate))
                self.assertEqual([(event.stage, event.status, Path(event.url)) for event in events], expected)
                self.assertEqual(Path(rec.pdf_file), old)
                self.assertEqual(rec.pdf_identity_status, "mismatch_or_unconfirmed")
                self.assertEqual((rec.pdf_sha256, rec.results_excerpt, rec.results_pages, rec.evidence), ("", "", [], []))

    def test_offline_only_reads_in_library_and_verifies_the_replacement(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            library = root / "pdfs"
            library.mkdir()
            outside = root / "external.pdf"
            outside.write_bytes(fake_pdf(b"OUTSIDE"))
            rec = Record(title=TITLE, doi=DOI, pdf_file=str(outside))
            candidate = library / safe_pdf_name(rec)
            candidate.write_bytes(fake_pdf(b"RIGHT"))
            ledger = library / ".litsearch_pdf_rejections.json"
            ledger.write_text(json.dumps({str(candidate.resolve()): hashlib.sha256(candidate.read_bytes()).hexdigest()}),
                              encoding="utf-8")
            with patch("litsearch.pdfs.extract_text_from_pdf", side_effect=fake_extract) as extract:
                events = enrich_from_pdfs([rec], offline_pdf_dir=library)
            extract.assert_called_once_with(candidate.read_bytes(), max_pages=80, for_identity=True, expected_record=rec)
            self.assertEqual(Path(rec.pdf_file), candidate)
            self.assertEqual([(event.status, Path(event.url)) for event in events],
                             [("rejected", outside), ("success", candidate)])

    def test_offline_cli_falls_back_to_matching_local_body_only_when_extracting(self):
        for skip in (False, True):
            with self.subTest(skip=skip), tempfile.TemporaryDirectory() as directory:
                root = Path(directory).resolve()
                library = root / "pdfs"
                library.mkdir()
                old = library / "old.pdf"
                old.write_bytes(fake_pdf(b"WRONG"))
                rec = Record(title=TITLE, doi=DOI, pdf_file=str(old), pdf_identity_status="matched",
                             pdf_sha256="f" * 64, results_excerpt="Stale result", evidence=[{"quote": "stale"}])
                candidate = library / safe_pdf_name(rec)
                good = fake_pdf(b"RIGHT")
                candidate.write_bytes(good)
                ledger = library / ".litsearch_pdf_rejections.json"
                ledger.write_text(json.dumps({str(old.resolve()): hashlib.sha256(old.read_bytes()).hexdigest()}),
                                  encoding="utf-8")
                source, output = root / "input.json", root / "output"
                write_records_json(source, [rec])
                parser = build_parser()
                args = parser.parse_args([
                    "--from-json", str(source), "--out-dir", str(output), "--cache-dir", str(root / "cache"),
                    "--pdf-dir", str(library), *(["--skip-pdf-extraction"] if skip else []),
                ])
                _validate_args(parser, args)
                with patch("litsearch.net.HttpClient.get_json", side_effect=AssertionError("unexpected network")), \
                     patch("litsearch.pdfs.extract_text_from_pdf", side_effect=fake_extract) as extract:
                    run(args)
                row, = json.loads((output / "all_screened_records.json").read_text(encoding="utf-8"))
                self.assertEqual(Path(row["pdf_file"]), old if skip else candidate)
                self.assertEqual(row["pdf_sha256"], "" if skip else hashlib.sha256(good).hexdigest())
                self.assertNotIn("Stale result", row["results_excerpt"])
                self.assertEqual(old.read_bytes(), fake_pdf(b"WRONG"))
                self.assertEqual(candidate.read_bytes(), good)
                if skip:
                    extract.assert_not_called()
                else:
                    events = [json.loads(line) for line in (output / "events.jsonl").read_text(encoding="utf-8").splitlines()]
                    self.assertIn(("rejected", str(old.resolve())), {(e["status"], e["url"]) for e in events})
                    self.assertIn(("success", str(candidate.resolve())), {(e["status"], e["url"]) for e in events})

    def record(self, urls):
        return Record(title=TITLE, doi=DOI, pdf_urls=list(urls))

    def recover(self, root, responses, record=None, **kwargs):
        client = FakeClient(responses)
        rec = record or self.record(list(responses))
        events = download_pdfs([rec], root / "pdfs", client=client, email="", **kwargs)
        return rec, events, client

    def assert_final_is_accepted(self, rec, events, expected_body):
        self.assertTrue(rec.pdf_file)
        path = Path(rec.pdf_file)
        self.assertEqual(path.read_bytes(), expected_body)
        self.assertTrue(pdf_matches_record(rec, fake_extract(path)))
        self.assertEqual(rec.pdf_identity_status, "matched")
        self.assertEqual(rec.pdf_sha256, hashlib.sha256(expected_body).hexdigest())
        rejected = [event for event in events if event.status == "rejected"]
        self.assertTrue(rejected)
        self.assertTrue(any("saved_file=" in event.message or "file=" in event.message or
                            "文件=" in event.message for event in rejected))

    def test_wrong_body_does_not_block_the_next_candidate(self):
        wrong, right = "https://example.test/wrong.pdf", "https://example.test/right.pdf"
        responses = {wrong: fake_pdf(b"WRONG"), right: fake_pdf(b"RIGHT")}
        with tempfile.TemporaryDirectory() as directory, patch(
            "litsearch.pdfs.extract_text_from_pdf", side_effect=fake_extract
        ):
            rec, events, client = self.recover(Path(directory), responses)
            self.assertEqual(client.requested, [wrong, right])
            self.assert_final_is_accepted(rec, events, responses[right])
            self.assertEqual(sum(event.status == "success" and event.stage == "pdf_download" for event in events), 1)
            self.assertNotEqual(Path(rec.pdf_file).parent.name, "_rejected")

    def test_supplement_is_rejected_before_the_body_candidate(self):
        supplement, body = "https://example.test/supplement.pdf", "https://example.test/body.pdf"
        responses = {supplement: fake_pdf(b"SUPPLEMENT"), body: fake_pdf(b"RIGHT")}
        with tempfile.TemporaryDirectory() as directory, patch(
            "litsearch.pdfs.extract_text_from_pdf", side_effect=fake_extract
        ):
            rec, events, client = self.recover(Path(directory), responses)
            self.assertEqual(client.requested, [supplement, body])
            self.assert_final_is_accepted(rec, events, responses[body])
            self.assertIn("补充", "".join(e.message for e in events))

    def test_corrupt_pdf_is_rejected_before_the_body_candidate(self):
        corrupt, body = "https://example.test/corrupt.pdf", "https://example.test/body.pdf"
        responses = {corrupt: fake_pdf(b"CORRUPT"), body: fake_pdf(b"RIGHT")}
        with tempfile.TemporaryDirectory() as directory, patch(
            "litsearch.pdfs.extract_text_from_pdf", side_effect=fake_extract
        ):
            rec, events, client = self.recover(Path(directory), responses)
            self.assertEqual(client.requested, [corrupt, body])
            self.assert_final_is_accepted(rec, events, responses[body])
            self.assertIn("解析", "".join(e.message for e in events))

    def test_invalid_historical_pdf_is_preserved_and_retried(self):
        old, new = "https://example.test/old.pdf", "https://example.test/new.pdf"
        responses = {new: fake_pdf(b"RIGHT")}
        with tempfile.TemporaryDirectory() as directory, patch(
            "litsearch.pdfs.extract_text_from_pdf", side_effect=fake_extract
        ):
            root = Path(directory)
            pdf_dir = root / "pdfs"
            pdf_dir.mkdir()
            rec = self.record([new])
            historical = pdf_dir / safe_pdf_name(rec)
            historical.write_bytes(fake_pdf(b"WRONG"))
            old_bytes = historical.read_bytes()
            rec.pdf_file = str(historical)
            rec.results_excerpt = "stale result"
            rec.pdf_sha256 = "f" * 64
            rec.evidence = [{"quote": "stale"}]
            rec.pdf_identity_status = "matched"
            events = download_pdfs([rec], pdf_dir, client=FakeClient(responses), email="")
            self.assertEqual(historical.read_bytes(), old_bytes)
            self.assertNotEqual(Path(rec.pdf_file), historical)
            self.assertNotIn(historical, PdfIndex.build(pdf_dir).paths)
            self.assertEqual(rec.results_excerpt, "")
            self.assertEqual(rec.evidence, [])
            self.assert_final_is_accepted(rec, events, responses[new])

    def test_failed_record_does_not_spend_success_budget(self):
        bad1, bad2, good = ("https://example.test/bad1.pdf", "https://example.test/bad2.pdf",
                            "https://example.test/good.pdf")
        responses = {bad1: fake_pdf(b"WRONG"), bad2: fake_pdf(b"SUPPLEMENT"), good: fake_pdf(b"RIGHT")}
        first, second = self.record([bad1, bad2]), self.record([good])
        second.doi = DOI
        with tempfile.TemporaryDirectory() as directory, patch(
            "litsearch.pdfs.extract_text_from_pdf", side_effect=fake_extract
        ):
            root = Path(directory)
            events = download_pdfs([first, second], root / "pdfs", client=FakeClient(responses), email="",
                                   max_pdfs=1, max_urls_per_record=2,
                                   log_path=root / "output" / "pdf_download_log.csv")
            self.assertEqual(first.pdf_file, "")
            self.assertTrue(second.pdf_file)
            self.assertEqual(Path(second.pdf_file).read_bytes(), responses[good])
            log = (root / "output" / "pdf_download_log.csv").read_text(encoding="utf-8-sig")
            self.assertIn(bad1, log)
            self.assertIn("rejected", log)
            self.assertEqual(sum(e.status == "success" and e.stage == "pdf_download" for e in events), 1)

    def test_all_failed_candidates_are_logged_without_a_formal_pdf(self):
        wrong = "https://example.test/wrong.pdf"
        responses = {wrong: fake_pdf(b"WRONG")}
        with tempfile.TemporaryDirectory() as directory, patch(
            "litsearch.pdfs.extract_text_from_pdf", side_effect=fake_extract
        ):
            rec, events, _ = self.recover(Path(directory), responses)
            self.assertEqual(rec.pdf_file, "")
            self.assertEqual(rec.pdf_sha256, "")
            rejected = [e for e in events if e.status == "rejected"]
            self.assertEqual(len(rejected), 1)
            self.assertIn(wrong, rejected[0].url)
            self.assertTrue(any(p.name.endswith(".rejected") for p in (Path(directory) / "pdfs").rglob("*.rejected")))

    def test_enrichment_hashes_the_same_accepted_body(self):
        url = "https://example.test/right.pdf"
        body = fake_pdf(b"RIGHT")
        with tempfile.TemporaryDirectory() as directory, patch(
            "litsearch.pdfs.extract_text_from_pdf", side_effect=fake_extract
        ):
            rec, events, _ = self.recover(Path(directory), {url: body})
            enrich_from_pdfs([rec])
            self.assertEqual(rec.pdf_sha256, hashlib.sha256(Path(rec.pdf_file).read_bytes()).hexdigest())
            self.assertEqual(rec.pdf_sha256, hashlib.sha256(body).hexdigest())
            self.assertTrue(rec.results_excerpt)

    def test_enrichment_reads_one_snapshot_for_text_and_hash(self):
        first = RIGHT_TEXT.encode()
        replacement = RIGHT_TEXT.replace("1.2 g/L", "9.5 g/L").encode()

        def reader(source):
            if isinstance(source, str):
                data = Path(source).read_bytes()
            else:
                data = source.read()
            return SimpleNamespace(pages=[SimpleNamespace(extract_text=lambda: data.decode())])

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "body.pdf"
            path.write_bytes(first)
            rec = Record(title=TITLE, doi=DOI, pdf_file=str(path), identity_status="verified")
            with patch.dict("sys.modules", {"pypdf": SimpleNamespace(PdfReader=reader)}):
                self.assertIn("1.2 g/L", extract_text_from_pdf(path, max_pages=1))
            snapshot = io.BytesIO(first)
            with patch.dict("sys.modules", {"pypdf": SimpleNamespace(PdfReader=reader)}), patch.object(
                Path, "open", side_effect=[snapshot, io.BytesIO(replacement)]
            ) as opened, patch.object(snapshot, "read", wraps=snapshot.read) as read:
                self.assertEqual(enrich_from_pdfs([rec]), [])
            self.assertIn("1.2 g/L", rec.results_excerpt)
            self.assertEqual(rec.pdf_sha256, hashlib.sha256(first).hexdigest())
            opened.assert_called_once_with("rb")
            self.assertTrue(read.call_args_list)
            self.assertTrue(all(0 < call.args[0] <= 128 * 1024 for call in read.call_args_list))
            build_evidence_cards(rec, load_topic())
            self.assertTrue(any(card["eligible"] for card in rec.evidence))

    def test_results_page_uses_the_selected_heading_even_when_earlier_text_matches(self):
        front_matter, results = RIGHT_TEXT.split("\nResults\n", 1)
        excerpt = f"Results\n{results}"
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "body.pdf"
            path.write_bytes(fake_pdf(b"BODY"))
            cards = []
            for opening in (front_matter, f"{front_matter}\nGraphical abstract: {excerpt}"):
                rec = Record(title=TITLE, doi=DOI, pdf_file=str(path), identity_status="verified")
                text = f"[[PAGE 1]]\n{opening}\n[[PAGE 2]]\n{excerpt}"
                with patch("litsearch.pdfs.extract_text_from_pdf", return_value=text):
                    self.assertEqual(enrich_from_pdfs([rec]), [])
                self.assertEqual(rec.results_excerpt, excerpt)
                build_evidence_cards(rec, load_topic())
                card = next(card for card in rec.evidence if card["eligible"])
                self.assertEqual(card["page_hint"], 2)
                self.assertEqual(card["pages"], [2])
                self.assertEqual(rec.results_pages, [2])
                cards.append((card["quote"], card["id"]))
            self.assertEqual(cards[0], cards[1])

    def test_wrapped_abbreviation_keeps_evidence_quote_offsets_and_neighbor_ids(self):
        front_matter = RIGHT_TEXT.split("\nResults\n", 1)[0]
        before = "The reference culture served as a control."
        middle = "Engineered E.\ncoli produced pantothenate at 1.2 g/L."
        after = "The final concentration remained stable."
        text = f"[[PAGE 1]]\n{front_matter}\n[[PAGE 2]]\nResults\n{before} {middle} {after}"
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "body.pdf"
            path.write_bytes(fake_pdf(b"BODY"))
            rec = Record(title=TITLE, doi=DOI, pdf_file=str(path), identity_status="verified")
            with patch("litsearch.pdfs.extract_text_from_pdf", return_value=text):
                self.assertEqual(enrich_from_pdfs([rec]), [])
        topic = load_topic()
        legacy_sentences = [f"Results\n{before}", middle.replace("\n", " "), after]
        with patch("litsearch.evidence.split_sentences", return_value=legacy_sentences):
            build_evidence_cards(rec, topic)
        old_ids = {card["quote"]: card["id"] for card in rec.evidence}
        self.assertEqual(set(old_ids), {f"Results\n{before}", after})

        build_evidence_cards(rec, topic)
        self.assertEqual([card["quote"] for card in rec.evidence], [f"Results\n{before}", middle, after])
        for card in rec.evidence:
            self.assertEqual(rec.results_excerpt[card["start"]:card["end"]], card["quote"])
            self.assertEqual((card["page_hint"], card["pages"], card["eligible"]), (2, [2], True))
            if card["quote"] in old_ids:
                self.assertEqual(card["id"], old_ids[card["quote"]])

    def test_printed_page_delimiter_cannot_assert_a_physical_page(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "body.pdf"
            path.write_bytes(fake_pdf(b"BODY"))
            for marker in ("[[PAGE 12]]", "［［PAGE　８］］", "[[PAGE " + "1" * 4500 + "]]"):
                rec = Record(title=TITLE, doi=DOI, pdf_file=str(path), identity_status="verified")
                page = SimpleNamespace(extract_text=lambda: RIGHT_TEXT + "\n" + marker)
                with patch("pypdf.PdfReader", return_value=SimpleNamespace(pages=[page])):
                    events = enrich_from_pdfs([rec])
                self.assertEqual((rec.results_excerpt, rec.results_pages, rec.pdf_sha256), ("", [], ""))
                self.assertNotEqual(rec.pdf_identity_status, "matched")
                self.assertIn("页码标记冲突", events[0].message)

    def test_results_pages_preserve_existing_section_selection(self):
        front_matter, results = RIGHT_TEXT.split("\nResults\n", 1)
        second_result = "The production rate increased during fermentation."
        cases = (
            (f"[[PAGE 1]]\n{front_matter}\n  Results\n{results}\nMethods\nOther text", [1]),
            (f"[[PAGE 1]]\n{front_matter}\nResults\n[[PAGE 2]]\n  Results\n{results}\n"
             f"[[PAGE 3]]\nResults\n{second_result}\nMethods\nOther text", [2, 3]),
            (RIGHT_TEXT, []),
        )
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "body.pdf"
            path.write_bytes(fake_pdf(b"BODY"))
            for text, pages in cases:
                with self.subTest(pages=pages):
                    rec = Record(title=TITLE, doi=DOI, pdf_file=str(path), identity_status="verified")
                    with patch("litsearch.pdfs.extract_text_from_pdf", return_value=text):
                        self.assertEqual(enrich_from_pdfs([rec]), [])
                    self.assertEqual(rec.results_pages, pages)
                    expected = f"Results\n{results}"
                    if len(pages) == 2:
                        expected += f"\n[[PAGE 3]]\nResults\n{second_result}"
                    self.assertEqual(rec.results_excerpt, expected)
                    self.assertEqual(extract_results_like(text), expected)

    def test_unreadable_and_oversize_pdfs_leave_no_verified_extract(self):
        cap = 64
        oversized = io.BytesIO(b"x" * (cap + 30))
        exhausted = io.BytesIO()
        oversize_read = Mock(wraps=oversized.read)
        oversized.read = oversize_read
        exhausted.read = Mock(side_effect=MemoryError)
        for name, file_or_error in (("unreadable", PermissionError()), ("oversize", oversized),
                                    ("memory", exhausted)):
            with self.subTest(name=name), patch("litsearch.pdfs._MAX_PDF_READ_BYTES", cap), patch(
                "litsearch.pdfs._PDF_READ_CHUNK_BYTES", 16
            ), patch.object(
                Path, "open", side_effect=[file_or_error]
            ) as opened, patch("litsearch.pdfs.extract_text_from_pdf") as extract:
                rec = Record(title=TITLE, doi=DOI, pdf_file="body.pdf", identity_status="verified",
                             pdf_identity_status="matched", pdf_sha256="f" * 64,
                             results_excerpt="Previous result", results_pages=[1])
                events = enrich_from_pdfs([rec])
                self.assertEqual([(event.stage, event.status) for event in events], [("pdf_extract", "failed")])
                self.assertEqual(rec.pdf_identity_status, "unverified")
                self.assertEqual((rec.pdf_sha256, rec.results_excerpt, rec.results_pages), ("", "", []))
                opened.assert_called_once_with("rb")
                extract.assert_not_called()
        self.assertEqual([call.args[0] for call in oversize_read.call_args_list], [16, 16, 16, 16, 1])

    def test_enrichment_requires_a_complete_first_page_doi(self):
        doi = "10.1234/material-study"
        for printed_doi, matched in (
            (doi + "-v2", False),
            (doi + ".v2", False),
            (doi + "_v2", False),
            (doi + "(v2)", False),
            (doi + "?source=publisher", False),
            (doi + "?", False),
            (doi + "#abstract", False),
            ("https://doi.org/" + doi + "-v2?source=publisher", False),
            ("https://doi.org/" + doi + ".?source=publisher", False),
            ("https://doi.org/" + doi + "!#abstract", False),
            ("https://doi.org/" + doi + "%3Fsource=publisher", False),
            ("https://doi.org/" + doi + "%23abstract", False),
            (doi, True),
            ("https://doi.org/" + doi + "?source=publisher", True),
            ("http://dx.doi.org/" + doi + "#abstract", True),
            ('"https://doi.org/' + doi + '".', True),
            ("‘https://doi.org/" + doi + "’", True),
            ("“https://doi.org/" + doi + "?source=publisher”", True),
            ("(" + doi + ").", True),
            (doi + ",", True),
            ("\n" + doi.replace("-", "–"), True),
        ):
            with self.subTest(printed_doi=printed_doi), tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / "body.pdf"
                path.write_bytes(fake_pdf(b"BODY"))
                rec = Record(title=TITLE, doi=doi, pdf_file=str(path), identity_status="verified")
                with patch("litsearch.pdfs.extract_text_from_pdf", return_value=RIGHT_TEXT.replace(DOI, printed_doi)):
                    events = enrich_from_pdfs([rec])
                build_evidence_cards(rec, load_topic())
                self.assertEqual(any(card["eligible"] for card in rec.evidence), matched)
                self.assertEqual(rec.pdf_identity_status, "matched" if matched else "mismatch_or_unconfirmed")
                self.assertEqual(bool(rec.pdf_sha256), matched)
                self.assertEqual([(event.stage, event.status) for event in events],
                                 [] if matched else [("pdf_identity", "rejected")])

    def test_pdf_identity_preserves_punctuation_within_the_registered_doi(self):
        doi = "10.1234/2000(01)<12:study>;2-a"
        rec = Record(title=TITLE, doi=doi)
        self.assertTrue(pdf_matches_record(rec, f"{TITLE}\n(https://doi.org/{doi})."))
        self.assertFalse(pdf_matches_record(rec, f"{TITLE}\n(https://doi.org/{doi}-v2)."))

    def test_doi_display_text_and_link_path_use_different_escape_rules(self):
        for doi, other in (("10.1234/a%23b", "10.1234/a#b"), ("10.1234/Δ", "10.1234/δ"),
                           ("10.1234/a%ff", "10.1234/a%fe"), ("10.1234/a&copy;b", "10.1234/a©b")):
            rec = Record(title=TITLE, doi=doi)
            self.assertTrue(pdf_matches_record(rec, f"{TITLE}\n{doi}"))
            self.assertFalse(pdf_matches_record(rec, f"{TITLE}\n{other}"))
        rec = Record(title=TITLE, doi="10.1234/a%23b")
        self.assertTrue(pdf_matches_record(rec, f"{TITLE}\nhttps://doi.org/10.1234/a%2523b."))
        self.assertFalse(pdf_matches_record(rec, f"{TITLE}\nhttps://doi.org/10.1234/a%23b"))
        self.assertFalse(pdf_matches_record(Record(title=TITLE, doi="10.1234/a-b"),
                                            f"{TITLE}\nhttps://doi.org/10.1234/a–b"))

    def test_encoded_url_path_punctuation_is_part_of_the_doi(self):
        doi = "10.1234/material-study"
        for encoded, decoded in (("%21", "!"), ("%29", ")"), ("%3F", "?"), ("%2E", "."), ("%23", "#")):
            with self.subTest(encoded=encoded):
                text = f'{TITLE}\n"https://doi.org/{doi}{encoded}?source=publisher#abstract".'
                self.assertFalse(pdf_matches_record(Record(title=TITLE, doi=doi), text))
                self.assertTrue(pdf_matches_record(Record(title=TITLE, doi=doi + decoded), text))

    def test_url_delimiter_preserves_punctuation_at_the_end_of_the_path(self):
        doi = "10.1234/material-study"
        for punctuation, tail in ((".", "?source=publisher"), ("!", "#abstract")):
            with self.subTest(punctuation=punctuation):
                text = f'{TITLE}\n"https://doi.org/{doi}{punctuation}{tail}".'
                self.assertFalse(pdf_matches_record(Record(title=TITLE, doi=doi), text))
                self.assertTrue(pdf_matches_record(Record(title=TITLE, doi=doi + punctuation), text))


if __name__ == "__main__":
    unittest.main()
