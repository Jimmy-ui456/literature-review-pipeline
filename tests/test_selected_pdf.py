"""Attach one explicit source only to its original offline selection."""
from __future__ import annotations

import hashlib
import io
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch

from litsearch import cli, pdfs, selected_checks as checks, selected_pdf
from litsearch.models import IDENTIFIER_CONFLICT, Record
from tests import test_selected_checks as fixtures


def pdf_bytes(choice, *, results=True):
    from reportlab.pdfgen.canvas import Canvas

    buf = io.BytesIO()
    page = Canvas(buf, invariant=True)
    page.setTitle(choice.title)
    for index, line in enumerate((choice.title, f"DOI: {choice.doi}", "Results" if results else "Background",
                                  "The photonic fiber was evaluated across three optical measurement sites.")):
        page.drawString(40, 720 - 20 * index, line)
    page.save()
    return buf.getvalue()


class SelectedPdfTests(TestCase):
    def setUp(self):
        fixture = fixtures.SelectedCheckTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        self.root = fixture.root
        self.online = fixture.book.select(fixture.choose(n).choices[0].number for n in (1, 2))
        run, _, _ = fixture.verify(self.online)
        self.saved = checks.SavedSelection(run.directory)
        self.first, self.other = self.online.choices
        self.library = self.root / "papers"
        self.library.mkdir()
        self.path = self.library / "article.pdf"
        self.raw = pdf_bytes(self.first)
        self.path.write_bytes(self.raw)
        self.digest = hashlib.sha256(self.raw).hexdigest()
        self.pdf = selected_pdf.LocalPDF(self.first.number, self.first.doi, self.library, Path("article.pdf"),
                                         self.digest)

    def test_exact_selection_and_cache_only_no_directory_search(self):
        before = checks.run(self.saved, self.root)
        old = before.report.parent
        source = self.saved.folder / "screen" / "run_manifest.json"
        manifest_before = source.read_bytes()
        with patch.object(pdfs.PdfIndex, "build", side_effect=AssertionError), \
                patch.object(cli, "link_existing_pdfs", side_effect=AssertionError), \
                patch.object(cli, "HttpClient", side_effect=AssertionError), \
                patch.object(pdfs, "_read_pdf_snapshot", wraps=pdfs._read_pdf_snapshot) as read:
            result = checks.run(self.saved, self.root, local_pdf=self.pdf)
        read.assert_called_once_with(self.path)
        self.assertEqual(result.network, 0)
        screen = result.report.parent
        a, b = (fixtures.read(s / "run_manifest.json") for s in (old, screen))
        self.assertEqual(a["metadata_cache"], b["metadata_cache"])
        self.assertEqual(a["offline_verification"], b["offline_verification"])
        self.assertEqual(a["counts"]["identity_verified"], b["counts"]["identity_verified"])
        self.assertEqual(b["selected_pdf"], {"number": self.first.number, "doi": self.first.doi,
                                             "sha256": self.digest})
        self.assertFalse(b["arguments"]["skip_pdf_extraction"])
        self.assertEqual(fixtures.read(screen / "review_ready.json"), [])
        self.assertEqual((screen / "raw_records.json").read_bytes(), (old / "raw_records.json").read_bytes())
        rows, new = (fixtures.read(s / "all_screened_records.json") for s in (old, screen))
        index = self.first.number - 1
        self.assertEqual([i for i, (a, b) in enumerate(zip(rows, new, strict=True)) if a != b], [index])
        record = new[index]
        self.assertEqual(record["identity_checks"], rows[index]["identity_checks"])
        self.assertEqual(record["pdf_sha256"], self.digest)
        self.assertEqual(record["review_status"], "pending")
        cards = [c for c in record["evidence"] if c["source_kind"] == "pdf_results"]
        self.assertTrue(cards and all(c["eligible"] and c["pages"] == [1] for c in cards))
        detail = (screen / "selected_review.html").read_text(encoding="utf-8")
        first, other = detail.split('<article id="item-')[1:]
        self.assertIn(f"可送审的正文卡 {len(cards)} 张", first)
        self.assertIn(self.digest, first)
        self.assertIn(fixtures.read(screen / "evidence_cards.json")[index]["record_hash"], first)
        self.assertIn('href="evidence_cards.json"', first)
        self.assertNotIn(self.digest, other)
        self.assertNotIn(self.digest, (old / "selected_review.html").read_text(encoding="utf-8"))
        self.assertNotIn(self.path.name, detail)
        self.assertNotIn(str(self.library), detail)
        self.assertNotIn(cards[0]["quote"], detail)
        self.assertEqual(source.read_bytes(), manifest_before)
        self.assertEqual(self.path.read_bytes(), self.raw)

    def test_matched_file_without_results_does_not_imply_body_evidence(self):
        raw = pdf_bytes(self.first, results=False)
        self.path.write_bytes(raw)
        binding = replace(self.pdf, sha256=hashlib.sha256(raw).hexdigest())
        result = checks.run(self.saved, self.root, local_pdf=binding)
        screen = result.report.parent
        detail = (screen / "selected_review.html").read_text(encoding="utf-8")
        self.assertIn(binding.sha256, detail)
        self.assertIn("未生成可送审的正文卡", detail)
        self.assertEqual(fixtures.read(screen / "review_ready.json"), [])
        self.assertEqual(fixtures.read(screen / "run_manifest.json")["counts"]["with_results"], 0)

    def test_wrong_selection_or_local_path_never_reaches_parser(self):
        external = self.root / "other.pdf"
        external.write_bytes(self.raw)
        for options in (dict(number=True), dict(number=0), dict(number=99), dict(doi=self.other.doi),
                        dict(doi=""), dict(sha256="bad"), dict(file=external), dict(file=Path("../other.pdf")),
                        dict(file=Path(".")), dict(root=self.library / "missing")):
            with self.subTest(options=options), patch.object(pdfs, "_read_pdf_snapshot", side_effect=AssertionError), \
                    self.assertRaises(ValueError):
                checks.run(self.saved, self.root, local_pdf=replace(self.pdf, **options))
        with patch.object(cli, "HttpClient", side_effect=AssertionError), self.assertRaises(ValueError):
            checks.run(self.online, self.root, online=True, local_pdf=self.pdf)

    def test_external_library_is_rejected_before_general_path_resolution(self):
        network = checks.network_path
        resolve = Path.resolve

        def local_only(path, *args, **kwargs):
            self.assertNotEqual(path, self.library)
            return resolve(path, *args, **kwargs)

        with patch.object(checks, "network_path", lambda p: p == self.library or network(p)), \
                patch.object(Path, "resolve", local_only), self.assertRaises(ValueError):
            checks.run(self.saved, self.root, local_pdf=self.pdf)
        with patch.object(selected_pdf, "_redirected", lambda p: p == self.library), \
                patch.object(Path, "resolve", local_only), self.assertRaises(ValueError):
            checks.run(self.saved, self.root, local_pdf=self.pdf)

    def test_changed_during_parse_including_same_size_with_restored_time(self):
        import os
        original = pdfs.extract_text_from_pdf
        info = self.path.stat()

        def replace_after_read(*args, **kwargs):
            value = original(*args, **kwargs)
            self.path.write_bytes(b"?" * len(self.raw))
            os.utime(self.path, ns=(info.st_atime_ns, info.st_mtime_ns))
            return value

        with patch.object(pdfs, "extract_text_from_pdf", replace_after_read), self.assertRaises(ValueError):
            checks.run(self.saved, self.root, local_pdf=self.pdf)
        self.assertEqual(self.path.stat().st_size, len(self.raw))
        self.assertNotEqual(self.path.read_bytes(), self.raw)

    def test_failed_final_read_clears_the_in_memory_match_and_body(self):
        held = []
        original = pdfs.enrich_from_pdfs

        def retain(records, **kwargs):
            events = original(records, **kwargs)
            self.assertEqual(records[0].pdf_identity_status, "matched")
            self.assertTrue(records[0].results_excerpt)
            held.extend(records)
            return events

        with patch.object(pdfs, "enrich_from_pdfs", retain), \
                patch.object(pdfs, "_sha256_file", side_effect=OSError), self.assertRaises(OSError):
            checks.run(self.saved, self.root, local_pdf=self.pdf)
        record, = held
        self.assertEqual(record.pdf_identity_status, "unverified")
        self.assertFalse(record.pdf_file or record.pdf_sha256 or record.results_excerpt or record.results_pages)

    def test_wrong_book_and_wrong_hash_do_not_fall_back_to_other_files(self):
        other = pdf_bytes(self.other)
        (self.library / "other.pdf").write_bytes(self.raw)
        for raw, digest in ((other, hashlib.sha256(other).hexdigest()), (self.raw, "0" * 64)):
            self.path.write_bytes(raw)
            with self.subTest(digest=digest), patch.object(pdfs.PdfIndex, "build", side_effect=AssertionError), \
                    self.assertRaises(ValueError):
                checks.run(self.saved, self.root, local_pdf=replace(self.pdf, sha256=digest))

    def test_wrong_hash_stops_before_parse_and_leaves_no_screened_results(self):
        before = set(self.root.iterdir())
        with patch.object(pdfs, "extract_text_from_pdf", side_effect=AssertionError), self.assertRaises(ValueError):
            checks.run(self.saved, self.root, local_pdf=replace(self.pdf, sha256="0" * 64))
        new, = set(self.root.iterdir()) - before
        self.assertEqual(fixtures.read(new / "screen/run_manifest.json")["status"], "failed")
        self.assertFalse((new / "screen/review_ready.json").exists())
        self.assertFalse((new / "screen/all_screened_records.json").exists())

    def test_success_reads_only_the_snapshot_and_final_digest(self):
        opened = []
        original = Path.open

        def count(path, *args, **kwargs):
            if path == self.path:
                opened.append(path)
            return original(path, *args, **kwargs)

        with patch.object(Path, "open", count), \
                patch.object(pdfs, "extract_text_from_pdf", wraps=pdfs.extract_text_from_pdf) as parse:
            checks.run(self.saved, self.root, local_pdf=self.pdf)
        self.assertEqual(opened, [self.path, self.path])
        parse.assert_called_once()

    def test_digest_cannot_be_applied_to_an_implicit_source_or_batch(self):
        record = Record(self.first.title, pdf_file=str(self.path))
        for rows, root, digest in (([], None, self.digest), ([record, record], None, self.digest),
                                   ([Record(self.first.title)], None, self.digest), ([record], self.library, self.digest),
                                   ([record], None, "")):
            with self.subTest(root=root, size=len(rows)), \
                    patch.object(pdfs, "_read_pdf_snapshot", side_effect=AssertionError), \
                    patch.object(pdfs.PdfIndex, "build", side_effect=AssertionError), self.assertRaises(ValueError):
                pdfs.enrich_from_pdfs(rows, offline_pdf_dir=root, expected_sha256=digest)
        self.assertEqual(pdfs._sha256_file(self.path, max_bytes=len(self.raw)), self.digest)
        with self.assertRaises(ValueError):
            pdfs._sha256_file(self.path, max_bytes=len(self.raw) - 1)

    def test_expired_snapshots_or_changed_replay_do_not_read_pdf(self):
        selected, scope = self.saved.restore()
        changed = replace(selected, choices=(replace(selected.choices[0], title="Changed after selection"),
                                             *selected.choices[1:]))
        with patch.object(pdfs, "_read_pdf_snapshot", side_effect=AssertionError), \
                patch.object(cli, "HttpClient", side_effect=AssertionError):
            with patch("litsearch.verification.datetime", wraps=datetime) as clock, self.assertRaises(ValueError):
                clock.now.return_value = scope.completed + timedelta(days=8)
                checks.run(self.saved, self.root, local_pdf=self.pdf)
            with patch.object(checks.SavedSelection, "restore", return_value=(changed, scope)), \
                    self.assertRaises(ValueError):
                checks.run(self.saved, self.root, local_pdf=self.pdf)

    def test_no_read_on_uncertain_identity_or_new_notice(self):
        original = cli.link_batch_notices
        for cause in ("duplicate", "conflict", "notice", "partial"):
            def link(records, **options):
                result = original(records, **options)
                if options.get("use_checks"):
                    record = records[self.first.number - 1]
                    if cause == "duplicate":
                        records[self.other.number - 1].doi = self.first.doi
                    elif cause == "conflict":
                        record.processing_warnings.append(IDENTIFIER_CONFLICT)
                    elif cause == "notice":
                        record.source_notices.append({"source": "batch", "type": "correction"})
                    else:
                        record.identity_status = "verified_updates_unknown"
                return result

            with self.subTest(cause=cause), patch.object(cli, "link_batch_notices", link), \
                    patch.object(pdfs, "_read_pdf_snapshot", side_effect=AssertionError), self.assertRaises(ValueError):
                checks.run(self.saved, self.root, local_pdf=self.pdf)

    def args(self):
        return [str(self.saved.folder), "--out-parent", str(self.root), "--number", str(self.first.number),
                "--doi", self.first.doi, "--pdf-dir", str(self.library), "--pdf-file", self.path.name,
                "--source-sha256", self.digest.upper()]

    def test_cli_rejects_repeated_or_ambiguous_arguments(self):
        for option in (["--number", "1"], ["--pdf-file", "other.pdf"], ["--doi", self.first.doi],
                       ["--pdf-f", self.path.name], ["--source-sha256", self.digest], ["--pdf-dir", ""]):
            with self.subTest(option=option), redirect_stderr(io.StringIO()):
                with patch.object(checks, "run", side_effect=AssertionError), self.assertRaises(SystemExit) as exc:
                    selected_pdf.main(self.args() + option)
                self.assertEqual(exc.exception.code, 2)

    def test_cli_writes_to_new_output(self):
        with redirect_stdout(io.StringIO()) as stream:
            status = selected_pdf.main(self.args())
        self.assertEqual(status, 0)
        self.assertIn("快照", stream.getvalue())
        self.assertIn("人工复核", stream.getvalue())
        self.assertIn("selected_review.html", stream.getvalue())
