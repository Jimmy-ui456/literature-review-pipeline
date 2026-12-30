"""Previous reading lists are optional local hints, never a substitute for a current choice."""
from __future__ import annotations

import hashlib
import io
import json
from contextlib import redirect_stderr, redirect_stdout
from copy import deepcopy
from dataclasses import replace
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from litsearch import access_batch, access_history
from litsearch.net import NetworkError
from litsearch.open_access import main
from scripts.run_synthetic_demo import network_blocked
from tests import enter_context
from tests.test_access_batch import records, save
from tests.test_access_integrity import object_url, response
from tests.test_open_access import XML, manifest


class ReadingLists(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        enter_context(self, network_blocked())
        self.parent = Path(tmp.name).resolve()
        self.run = self.parent / "search"
        save(self.run / "screen", records())
        self.catalog = access_batch.catalog(self.run)
        client = Mock()
        client.get_json.side_effect = [dict(manifest(), xml_url=object_url("xml", XML)),
                                       NetworkError("connection error", status=502)]
        client.request.return_value = response(XML)
        with patch("litsearch.access_batch.ReadingClient", return_value=client):
            first = access_batch.run(self.catalog.select([2, 3]), self.parent, online=True)
        self.directory = first.directory
        self.index = self.directory / "summary.json"
        self.original = self.index.read_bytes()
        self.paper = self.directory / "paper-0002"
        self.receipt = self.paper / "access.json"

    def inspect(self):
        return access_history.inspect(self.catalog, self.directory)

    def _set_reason(self, receipt, reason):
        data = json.loads(self.original)
        row = json.loads(receipt.read_bytes())
        row["reason"] = data["items"][1]["reason"] = reason
        receipt.write_text(json.dumps(row), encoding="utf-8")
        data["items"][1]["receipt_sha256"] = hashlib.sha256(receipt.read_bytes()).hexdigest()
        self.index.write_text(json.dumps(data), encoding="utf-8")

    def _pdf_variant(self, name, pdf, *, raw=None, reason=None):
        import shutil
        directory = self.parent / name
        shutil.copytree(self.directory, directory)
        path = directory / "paper-0002" / "access.json"
        info = json.loads(path.read_bytes())
        summary = json.loads(self.original)
        first = summary["items"][0]
        summary["with_pdf"] = True
        info["pdf"] = first["pdf"] = pdf
        if raw is not None:
            path.with_name("article.pdf").write_bytes(raw)
            info["files"]["article.pdf"] = {"bytes": len(raw), "sha256": hashlib.sha256(raw).hexdigest()}
            first["files"].append("article.pdf")
        if reason:
            info["attempts"].append({"platform": "PMC Open Data", "stage": "pdf",
                                     "status": "unconfirmed", "reason": reason})
        first["attempts"] = info["attempts"]
        path.write_text(json.dumps(info), encoding="utf-8")
        first["receipt_sha256"] = hashlib.sha256(path.read_bytes()).hexdigest()
        (directory / "summary.json").write_text(json.dumps(summary), encoding="utf-8")
        return directory


class HistoryTests(ReadingLists):
    def test_changed_lengths_in_screen_or_history_are_rejected(self):
        screen = self.run / "screen"
        index = (screen / "run_manifest.json").stat().st_size
        rows = (screen / "literature_records.json").stat().st_size
        for delta in (-1, 1):
            for sizes in ([index + delta], [index, rows + delta]):
                with patch("os.fstat", side_effect=[Mock(st_size=n) for n in sizes]), self.assertRaises(ValueError):
                    access_batch.catalog(self.run)
            with patch("os.fstat") as stat, self.assertRaises(ValueError):
                stat.return_value.st_size = self.index.stat().st_size + delta
                self.inspect()

    def test_local_suggestion_preserves_manual_picks_and_full_original_numbering(self):
        history = self.inspect()
        self.assertEqual(history.published, {2})
        self.assertEqual(history.attempted, {3})
        self.assertFalse(history.unchecked)
        self.assertEqual(access_history.inspect(self.catalog, self.directory, history), history)
        self.assertEqual(self.catalog.suggest(history=history), (4,))
        self.assertEqual(self.catalog.suggest(history=history, keep=[2], prefer_open=True), (2, 4))
        self.assertEqual(self.catalog.suggest(history=history, visible=[2, 3]), ())
        self.assertEqual(len(self.catalog.select((2, 3)).choices), 2)
        self.assertEqual(set(self.catalog.suggest()), {2, 3, 4})
        self.assertEqual(self.index.read_bytes(), self.original)
        self.assertEqual(self.catalog, access_batch.catalog(self.run))

    def test_damaged_publication_is_not_skipped_or_mistaken_for_verified(self):
        article = self.paper / "article.xml"
        for changed in (b"", b"x" + XML[1:]):
            with self.subTest(size=len(changed)):
                article.write_bytes(changed)
                history = self.inspect()
                self.assertEqual(history.unchecked, {2})
                self.assertNotIn(2, history.skip)
                self.assertIn(2, self.catalog.suggest(history=history))

    def test_bad_inventory_cannot_poison_suggestions_or_link_another_screen(self):
        with self.assertRaises(ValueError):
            access_history.inspect(replace(self.catalog, source_sha256="0" * 64), self.directory)
        for key, value in (("doi", "10.5555/unrelated"), ("number", True), ("title", "other"),
                           ("year", "2001"), ("number", 200)):
            with self.subTest(key=key, value=value):
                data = json.loads(self.original)
                data["items"][0][key] = value
                self.index.write_text(json.dumps(data), encoding="utf-8")
                with self.assertRaises(ValueError):
                    self.inspect()
        for invalid in (b'{"x":1,"x":2}', b"{}", b"[]", b"x" * 2100000):
            self.index.write_bytes(invalid)
            with self.assertRaises(ValueError):
                self.inspect()
        self.assertEqual(set(self.catalog.suggest()), {2, 3, 4})

    def test_receipt_paths_are_fixed_and_integrity_is_checked_independently(self):
        for key, value in (("receipt", "../secret"), ("receipt", "https://invalid.test"),
                           ("receipt_sha256", ""), ("files", ["other.pdf"])):
            with self.subTest(change=key):
                data = json.loads(self.original)
                data["items"][0][key] = value
                self.index.write_text(json.dumps(data), encoding="utf-8")
                self.assertEqual(self.inspect().unchecked, {2})
        self.index.write_bytes(self.original)
        self.receipt.write_bytes(self.receipt.read_bytes() + b" ")
        self.assertEqual(self.inspect().unchecked, {2})
        with patch("litsearch.access_history._redirected", side_effect=lambda p: p.name == "summary.json"):
            with self.assertRaises(ValueError):
                self.inspect()

    def test_not_started_and_stopped_rows_remain_available(self):
        data = json.loads(self.original)
        data["items"][1]["status"] = "not_started"
        self.index.write_text(json.dumps(data), encoding="utf-8")
        self.assertEqual(self.inspect().skip, {2})
        self.assertFalse(self.inspect().unfinished)  # Contradictory receipt and request fields.
        receipt = self.directory / "paper-0003" / "access.json"
        for reason in ("provider_paused", "cancelled", "outside_selection"):
            self._set_reason(receipt, reason)
            self.assertEqual(self.inspect().skip, {2})
            self.assertEqual(self.inspect().unfinished, {3})

    def _pending(self, numbers=(2, 3, 4), *, stopped=True):
        folder = self.parent / "stopped"
        folder.mkdir(exist_ok=True)
        data = access_batch._summary(self.catalog.select(numbers), [], stopped)
        (folder / "summary.json").write_text(json.dumps(data), encoding="utf-8")
        return folder

    def test_unfinished_follows_selected_rows_and_respects_later_results_in_either_order(self):
        for stopped in (False, True):
            folder = self._pending(stopped=stopped)
            pending = access_history.inspect(self.catalog, folder).check_pending()
            self.assertEqual(pending.unfinished, {2, 3, 4})
            self.assertIn("未开始", pending.label(4))
            self.assertFalse(pending.skip)
            self.assertEqual(self.catalog.suggest(history=pending), self.catalog.suggest())
            for first, second in ((folder, self.directory), (self.directory, folder)):
                history = access_history.inspect(self.catalog, first)
                history = access_history.inspect(self.catalog, second, history)
                self.assertEqual(history.check_pending().unfinished, {4})
                self.assertEqual(history.skip, {2, 3})
                self.assertEqual(history.missing_pdf, {2})
                self.assertEqual(history.attempted, {3})

    def test_unfinished_excludes_cross_batch_copies_alerts_and_unchecked_files(self):
        past = self._pdf_variant("past", {"status": "matched_pending_review"}, raw=b"%PDF-checked")
        folder = self._pending()
        pending = access_history.inspect(self.catalog, folder)
        other = access_history.skip_existing_pdfs(self.catalog, past)
        self.assertEqual(access_history.inspect(self.catalog, folder, other).check_pending().unfinished, {3, 4})
        self.assertEqual(access_history.skip_existing_pdfs(self.catalog, past, pending).check_pending().unfinished, {3, 4})
        self._set_reason(self.directory / "paper-0003" / "access.json", "retracted")
        self.receipt.write_bytes(b"bad")
        for first, second in ((folder, self.directory), (self.directory, folder)):
            history = access_history.inspect(self.catalog, second, access_history.inspect(self.catalog, first))
            self.assertEqual(history.check_pending().unfinished, {4})
            self.assertEqual(history.alerts, {3})
            self.assertEqual(history.unchecked, {2})

    def test_unfinished_does_not_turn_a_malformed_pending_row_into_a_retry(self):
        folder = self._pending()
        index = folder / "summary.json"
        data = json.loads(index.read_bytes())
        for change in ({"files": ["article.pdf"]}, {"requests": 0}, {"reason": "notice"},
                       {"receipt": "paper-0003/access.json"}, {"attempts": []}):
            with self.subTest(change=change):
                changed = deepcopy(data)
                changed["items"][1].update(change)
                index.write_text(json.dumps(changed), encoding="utf-8")
                self.assertEqual(access_history.inspect(self.catalog, folder).check_pending().unfinished, {2, 4})
                for first, second in ((folder, self.directory), (self.directory, folder)):
                    history = access_history.inspect(self.catalog, second, access_history.inspect(self.catalog, first))
                    self.assertEqual(history.skip, {2, 3})
                    self.assertEqual(history.check_pending().unfinished, {4})

    def test_unfinished_holds_orphan_results_without_opening_them(self):
        folder = self._pending()
        before = access_history.inspect(self.catalog, folder)
        self.assertEqual(access_history.inspect(self.catalog, folder, before), before)
        self.assertFalse(before.unfinished)
        orphan = folder / "paper-0003"
        orphan.mkdir()
        (orphan / "access.json").write_bytes(b"partial")
        with patch.object(access_history, "_status", side_effect=AssertionError):
            history = before.check_pending()
        self.assertEqual(history.unfinished, {2, 4})
        self.assertIn("待核对", history.label(3))
        self.assertFalse(history.skip)
        self.assertIs(history.check_pending(), history)
        with patch.object(access_history, "_local_directory", return_value=False):
            self.assertFalse(before.check_pending().unfinished)

    def test_unfinished_holds_incomplete_or_contradictory_interruption_details(self):
        receipt = self.directory / "paper-0003" / "access.json"
        self._set_reason(receipt, "provider_paused")
        original = json.loads(receipt.read_bytes())
        summary = json.loads(self.index.read_bytes())
        folder = self._pending((3,))
        for changes in ({"pdf": {"status": "unavailable", "reason": "removed"}},
                        {"attempts": [{"reason": "notice"}]},
                        {"attempts": [{"status": "unconfirmed", "stage": "manifest",
                                       "reason": "license_unconfirmed"}]}):
            with self.subTest(changes=changes):
                receipt.write_text(json.dumps({**original, **changes}), encoding="utf-8")
                data = deepcopy(summary)
                data["items"][1].update(**changes, receipt_sha256=hashlib.sha256(receipt.read_bytes()).hexdigest())
                self.index.write_text(json.dumps(data), encoding="utf-8")
                for first, second in ((folder, self.directory), (self.directory, folder)):
                    history = access_history.inspect(self.catalog, second, access_history.inspect(self.catalog, first))
                    self.assertFalse(history.check_pending().unfinished)
                    self.assertIn("待核对", history.label(3))

    def test_unfinished_cli_filters_display_and_suggestions_only_and_empty_means_empty(self):
        folder = self._pending((2, 4))
        args = ["--run", str(self.run), "--unfinished"]
        previous = ["--previous", str(folder)]
        with patch("litsearch.access_batch.ReadingClient", side_effect=AssertionError):
            for extra in ([], ["--list"], [*previous, "--shelf"], [*previous, "--list", "--online"],
                          [*previous, "--list", "--missing-pdf"], [*previous, "--numbers", "2", "--online"]):
                with self.subTest(args=extra), redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                    main([*args, *extra])
            for number, wanted in ((4, "4"), (3, "")):
                self._pending((2, number))
                output = io.StringIO()
                with redirect_stdout(output):
                    self.assertEqual(main([*args, *previous, "--list", "--previous", str(self.directory),
                                           "--suggest-count", "1", "--with-pdf", "--prefer-open"]), 0)
                message = output.getvalue()
                self.assertNotIn(" 2. ", message)
                self.assertNotIn(" 3. ", message)
                if wanted:
                    self.assertIn("★ 4. ", message)
                    self.assertIn("--numbers 4 --with-pdf", message)
                else:
                    self.assertNotIn(" 4. ", message)
                    self.assertNotIn("--numbers", message)

    def test_pdf_suggestions_are_separate_offline_and_keep_original_selection(self):
        history = self.inspect()
        self.assertEqual(history.missing_pdf, {2})
        self.assertEqual(history.with_pdf, set())
        self.assertEqual(self.catalog.suggest(history=history, missing_pdf=True), (2,))
        self.assertEqual(self.catalog.suggest(history=history, keep=(4,), missing_pdf=True), (4, 2))
        self.assertEqual(self.catalog.suggest(history=history, visible=[3], missing_pdf=True), ())
        self.assertEqual(self.catalog.suggest(missing_pdf=True), ())
        self.assertEqual(self.catalog.suggest(history=history), (4,))
        self.assertIn("待补 PDF", history.label(2))
        output = io.StringIO()
        args = ["--run", str(self.run), "--list", "--missing-pdf"]
        with patch("litsearch.access_batch.ReadingClient", side_effect=AssertionError), redirect_stdout(output):
            self.assertEqual(main([*args, "--previous", str(self.directory)]), 0)
            with redirect_stderr(io.StringIO()):
                for bad in (args, args + ["--previous", str(self.directory), "--online"],
                            ["--run", str(self.run), "--numbers", "2", "--missing-pdf"]):
                    with self.assertRaises(SystemExit):
                        main(bad)
        self.assertIn("--numbers 2 --with-pdf", output.getvalue())
        self.assertNotIn("--numbers 4", output.getvalue())
        self.assertEqual(self.index.read_bytes(), self.original)

    def test_pdf_history_checks_every_file_and_merges_in_either_order(self):
        good = self._pdf_variant("good", {"status": "matched_pending_review"}, raw=b"%PDF-captured bytes")
        xml = self.inspect()
        for first, second in ((good, self.directory), (self.directory, good)):
            history = access_history.inspect(self.catalog, first)
            history = access_history.inspect(self.catalog, second, history)
            self.assertEqual(history.with_pdf, {2})
            self.assertFalse(history.missing_pdf)
            self.assertFalse(self.catalog.suggest(history=history, missing_pdf=True))
        path = good / "paper-0002/article.pdf"
        path.write_bytes(b"%PDF-tampered bytes")
        for previous in (xml, access_history.History()):
            history = access_history.inspect(self.catalog, good, previous)
            self.assertEqual(history.published, {2})
            self.assertEqual(history.pdf_attention, {2})
            self.assertFalse(history.with_pdf | history.missing_pdf)
        path.unlink()
        self.assertIn(2, access_history.inspect(self.catalog, good).pdf_attention)
        (self.paper / "article.pdf").write_bytes(b"unlisted")
        self.assertIn(2, self.inspect().pdf_attention)

    def test_publication_alert_cannot_be_hidden_by_a_download_in_either_order(self):
        client = Mock()
        client.get_json.return_value = {**manifest(), "is_retracted": True}
        with patch("litsearch.access_batch.ReadingClient", return_value=client):
            alert = access_batch.run(self.catalog.select([2]), self.parent, online=True).directory
        client.request.assert_not_called()
        good = self._pdf_variant("pdf", {"status": "matched_pending_review"}, raw=b"%PDF-example")
        for earlier in [self.directory, good]:
            for a, b in [(earlier, alert), (alert, earlier)]:
                with self.subTest(a=a.name, b=b.name):
                    history = access_history.inspect(self.catalog, a)
                    history = access_history.inspect(self.catalog, b, history)
                    self.assertNotIn(2, history.published)
                    self.assertNotIn(2, history.with_pdf | history.missing_pdf)
                    self.assertIn(2, history.skip)
                    self.assertIn("撤稿", history.label(2))
                    self.assertIn("先核对", history.note())
                    self.assertNotIn(2, self.catalog.suggest(history=history, missing_pdf=True))
                    self.assertNotIn(2, self.catalog.suggest(history=history))
                    self.assertEqual(self.catalog.suggest(1, history=history, keep=(2,)), (2,))
                    again = access_history.skip_existing_pdfs(self.catalog, good, history)
                    self.assertEqual(history, again)
        prior = access_history.skip_existing_pdfs(self.catalog, good)
        self.assertEqual(prior.other_pdf, {2})
        history = access_history.inspect(self.catalog, alert, prior)
        self.assertFalse(history.other_pdf)
        self.assertIn("撤稿", history.label(2))
        output = io.StringIO()
        with redirect_stdout(output):
            self.assertEqual(main(["--run", str(self.run), "--list", "--missing-pdf",
                                   "--previous", str(self.directory), "--previous", str(alert)]), 0)
        self.assertIn("先核对", output.getvalue())
        self.assertNotIn("--numbers", output.getvalue())
        self.assertEqual(self.index.read_bytes(), self.original)
        self.assertEqual((good / "paper-0002/article.pdf").read_bytes(), b"%PDF-example")

    def test_alert_needs_a_verified_receipt_and_only_affects_its_paper(self):
        old = self.inspect()
        for code in ("notice", "removed", "retracted"):
            with self.subTest(code=code):
                self._set_reason(self.directory / "paper-0003/access.json", code)
                verified = self.inspect()
                self.assertIn("先核对", verified.label(3))
                self.assertEqual(verified.missing_pdf, old.missing_pdf)
                data = json.loads(self.index.read_bytes())
                data["items"][1]["receipt_sha256"] = "0" * 64
                self.index.write_text(json.dumps(data), encoding="utf-8")
                self.assertNotIn("先核对", self.inspect().label(3))
                self.assertEqual(self.inspect().unchecked, {3})

    def test_only_unrequested_or_interrupted_transfers_are_suggested(self):
        for reason in ("timeout", "connection", "incomplete_response", "access_denied", "provider_paused",
                       "rate_limited", "checksum_mismatch", "missing_file", "pdf_identity", "license_conflict"):
            with self.subTest(reason=reason):
                pdf = dict(status="unavailable", reason=reason)
                directory = self._pdf_variant(reason, pdf, reason=reason)
                history = access_history.inspect(self.catalog, directory, self.inspect())
                self.assertIn(2, history.published)
                self.assertFalse(history.with_pdf)
                if reason in ("timeout", "connection", "incomplete_response"):
                    self.assertEqual(history.missing_pdf, {2})
                else:
                    self.assertEqual(history.pdf_attention, {2})
                    self.assertEqual(access_history.inspect(self.catalog, self.directory, history), history)
        mixed = self._pdf_variant("mixed", dict(status="unavailable", reason="timeout"), reason="access_denied")
        self.assertEqual(access_history.inspect(self.catalog, mixed).pdf_attention, {2})

    def test_saved_pdf_failure_can_only_suggest_an_interrupted_transfer(self):
        for error, expected in ((NetworkError("timeout", category="timeout"), {2}),
                                (NetworkError("denied", status=403), set()),
                                (NetworkError("wait", status=429), set())):
            client = Mock()
            client.get_json.return_value = manifest()
            client.request.side_effect = [response(XML), error]
            with patch("litsearch.access_batch.ReadingClient", return_value=client):
                selection = self.catalog.select([2], include_pdf=True)
                result = access_batch.run(selection, self.parent, online=True)
            reread = access_history.inspect(self.catalog, result.directory)
            self.assertEqual(reread.published, {2})
            self.assertEqual(reread.missing_pdf, expected)
            self.assertEqual(reread.pdf_attention, {2} - expected)
            self.assertFalse(reread.with_pdf)
        for invalid in (1, "true", ()):
            with self.assertRaises(ValueError):
                self.catalog.suggest(history=reread, missing_pdf=invalid)

    def test_cross_batch_matches_exact_doi_title_year_not_number_or_approval(self):
        past = self._pdf_variant("past", {"status": "matched_pending_review"}, raw=b"%PDF-checked")
        other = self.parent / "other"
        rows = records()
        rows[1], rows[3] = rows[3], rows[1]
        save(other, rows)
        catalog = access_batch.catalog(other)
        with self.assertRaises(ValueError):
            access_history.inspect(catalog, past)
        old = access_history.skip_existing_pdfs(catalog, past)
        self.assertEqual(old.skip, {4})
        self.assertFalse(old.published | old.with_pdf | old.attempted | old.missing_pdf)
        self.assertEqual(set(catalog.suggest(history=old)), {2, 3})
        self.assertEqual(catalog.suggest(1, history=old, keep=[4]), (4,))
        with patch.object(access_history, "_complete", side_effect=AssertionError("redundant file check")):
            self.assertEqual(access_history.skip_existing_pdfs(catalog, past, old), old)
        self.assertFalse(access_history.skip_existing_pdfs(catalog, self.directory).skip)
        for conflict in (dict(year="1901"), dict(title="A new version"), dict(pmcid="PMC888"),
                         dict(doi="10.5555/unrelated")):
            changed = replace(catalog, choices=tuple(replace(c, **conflict) if c.number == 4 else c
                                                     for c in catalog.choices))
            self.assertFalse(access_history.skip_existing_pdfs(changed, past).skip)
        (past / "paper-0002/article.pdf").write_bytes(b"%PDF-edited!")
        self.assertFalse(access_history.skip_existing_pdfs(catalog, past).skip)

    def test_same_screen_suggestions_check_originals_and_leave_text_links_to_the_shelf(self):
        checked = []
        original = access_history._complete

        def count(path, entry, expected):
            checked.append(path.name)
            return original(path, entry, expected)

        with patch.object(access_history, "_complete", new=count):
            history = self.inspect()
        self.assertEqual(checked, ["article.xml"])
        self.assertEqual(history.missing_pdf, {2})
        self.assertIn("reading.txt", access_history.checked_items(self.catalog, self.directory)[0].files)
        text = self.paper / "reading.txt"
        text.write_bytes(b"x" * text.stat().st_size)
        self.assertEqual(self.inspect(), history)
        self.assertEqual(access_history.checked_items(self.catalog, self.directory)[0].files, ("article.xml",))
        xml = self.paper / "article.xml"
        xml.write_bytes(b"x" * xml.stat().st_size)
        self.assertEqual(self.inspect().unchecked, {2})

    def test_match_a_required_subset_without_rechecking_derivatives_or_other_papers(self):
        choice = next(c for c in self.catalog.choices if c.number == 2)
        required = {choice.doi: replace(choice, number=901)}
        checked = []
        original = access_history._complete

        def observe(path, entry, expected):
            checked.append(path.name)
            return original(path, entry, expected)

        with patch.object(access_history, "_complete", side_effect=observe):
            result = access_history.matching_items(required, self.directory)
        self.assertEqual(list(result), [choice.doi])
        self.assertEqual(checked, ["article.xml"])
        self.assertEqual(result[choice.doi].number, 2)
        self.assertEqual(result[choice.doi].files, ("article.xml",))
        self.assertEqual(result[choice.doi].state, "missing")
        # The reading shelf still validates and supplies its text download.
        self.assertIn("reading.txt", access_history.checked_items(self.catalog, self.directory)[0].files)
        self.assertEqual(self.index.read_bytes(), self.original)

    def test_cross_batch_skip_checks_the_original_files_only(self):
        past = self._pdf_variant("past", {"status": "matched_pending_review"}, raw=b"%PDF-checked")
        with patch.object(access_history, "_complete", wraps=access_history._complete) as check:
            old = access_history.skip_existing_pdfs(self.catalog, past)
        self.assertEqual(old.other_pdf, {2})
        self.assertEqual([call.args[0].name for call in check.call_args_list], ["article.xml", "article.pdf"])
        body_only = self._pdf_variant("body", {"status": "unavailable", "reason": "timeout"}, reason="timeout")
        with patch.object(access_history, "_complete", side_effect=AssertionError("no PDF to check")):
            self.assertFalse(access_history.skip_existing_pdfs(self.catalog, body_only).skip)

    def test_conflicting_receipt_identifier_cannot_supply_a_cross_batch_copy(self):
        past = self._pdf_variant("past", {"status": "matched_pending_review"}, raw=b"%PDF-checked")
        receipt = past / "paper-0002" / "access.json"
        index = past / "summary.json"
        info = json.loads(receipt.read_bytes())
        summary = json.loads(index.read_bytes())
        info["pmid"] = "12345"
        summary["items"][0]["pmid"] = "54321"
        receipt.write_text(json.dumps(info), encoding="utf-8")
        summary["items"][0]["receipt_sha256"] = hashlib.sha256(receipt.read_bytes()).hexdigest()
        index.write_text(json.dumps(summary), encoding="utf-8")
        choice = next(c for c in self.catalog.choices if c.number == 2)
        found = access_history.matching_items({choice.doi: replace(choice, pmid="54321")}, past)
        self.assertEqual(found[choice.doi], access_history.Checked(2, "unchecked"))

    def test_cross_batch_mismatches_stay_visible_as_unchecked(self):
        choice = next(c for c in self.catalog.choices if c.number == 2)
        with patch.object(access_history, "_complete", side_effect=AssertionError("irrelevant file")):
            for change in (dict(year="1801"), dict(title="New title"), dict(doi="10.5555/unrelated")):
                found = access_history.matching_items({choice.doi: replace(choice, **change)}, self.directory)
                self.assertEqual(found[choice.doi], access_history.Checked(2, "unchecked"))
        (self.paper / "article.xml").write_bytes(b"changed")
        matches = access_history.matching_items({choice.doi: choice}, self.directory)
        self.assertEqual(matches[choice.doi].state, "unchecked")

    def test_cross_batch_pause_and_publication_alerts_are_separate_from_files(self):
        choice = next(c for c in self.catalog.choices if c.number == 3)
        receipt = self.directory / "paper-0003" / "access.json"
        for reason, state in (("provider_paused", "interrupted"), ("retracted", "attempted")):
            self._set_reason(receipt, reason)
            matched = access_history.matching_items({choice.doi: choice}, self.directory)[choice.doi]
            self.assertEqual((matched.state, matched.reason, matched.files), (state, reason, ()))
        self.assertFalse(access_history.skip_existing_pdfs(self.catalog, self.directory).skip)

    def test_contradictory_success_cannot_hide_an_article_or_pdf_notice(self):
        for place in ("article", "pdf"):
            folder = self._pdf_variant(place, {"status": "matched_pending_review"}, raw=b"%PDF-ok")
            path = folder / "paper-0002" / "access.json"
            index = folder / "summary.json"
            manifest, data = json.loads(index.read_bytes()), json.loads(path.read_bytes())
            row = manifest["items"][0]
            for record in (row, data):
                target = record if place == "article" else record["pdf"]
                target["reason"] = "retracted"
            path.write_text(json.dumps(data), encoding="utf-8")
            row["receipt_sha256"] = hashlib.sha256(path.read_bytes()).hexdigest()
            index.write_text(json.dumps(manifest), encoding="utf-8")
            with self.subTest(place=place):
                status = access_history.inspect(self.catalog, folder)
                self.assertEqual(status.alerts, {2})
                self.assertFalse(status.published)
                self.assertFalse(access_history.skip_existing_pdfs(self.catalog, folder).other_pdf)

    def test_unexpected_doi_spelling_cannot_silently_hide_a_cross_batch_row(self):
        inventory = json.loads(self.original)
        inventory["items"][0]["doi"] = "https://doi.org/" + inventory["items"][0]["doi"]
        self.index.write_text(json.dumps(inventory), encoding="utf-8")
        with self.assertRaises(ValueError):
            access_history.matching_items({}, self.directory)

    def test_delayed_matching_binds_the_summary_and_rechecks_the_directory(self):
        index = access_history.reading_list(self.directory)
        self.assertEqual(index.sha256, hashlib.sha256(self.original).hexdigest())
        with patch.object(access_history, "_redirected", side_effect=lambda path: path == self.directory):
            with self.assertRaises(ValueError):
                access_history.matching_items({}, index)

    def test_cross_batch_never_imports_files_into_history_or_follows_links(self):
        past = self._pdf_variant("past", {"status": "matched_pending_review"}, raw=b"%PDF-checked")
        cross = access_history.skip_existing_pdfs(self.catalog, past)
        combined = access_history.inspect(self.catalog, self.directory, cross)
        self.assertEqual(combined, access_history.skip_existing_pdfs(self.catalog, past, self.inspect()))
        self.assertEqual(combined.missing_pdf, {2})
        self.assertFalse(combined.with_pdf)
        self.assertFalse(self.catalog.suggest(history=combined, missing_pdf=True))
        index = past / "summary.json"
        original = index.read_bytes()
        for data_name in ("source", "repeat", "number", "doi"):
            data = json.loads(original)
            if data_name == "source":
                data["source_sha256"] = "missing"
            elif data_name == "repeat":
                data["items"].append(data["items"][0])
            else:
                data["items"][0][data_name] = True
            index.write_text(json.dumps(data), encoding="utf-8")
            with self.subTest(case=data_name), self.assertRaises(ValueError):
                access_history.skip_existing_pdfs(self.catalog, past)
        for change in ({"receipt": "../paper-0002/access.json"}, {"receipt_sha256": "3" * 64}):
            data = json.loads(original)
            data["items"][0].update(change)
            index.write_text(json.dumps(data), encoding="utf-8")
            self.assertFalse(access_history.skip_existing_pdfs(self.catalog, past).skip)

    def test_cross_batch_list_only_and_bounded_count(self):
        past = self._pdf_variant("past", {"status": "matched_pending_review"}, raw=b"%PDF-checked")
        args = ["--run", str(self.run), "--skip-pdf-from", str(past), "--suggest-count", "1"]
        output = io.StringIO()
        with patch("litsearch.access_batch.ReadingClient", side_effect=AssertionError), redirect_stdout(output):
            self.assertEqual(main([*args, "--list", "--with-pdf", "--spread-platforms"]), 0)
            for more in (["--online"], ["--list", "--online"], ["--shelf", "--previous", str(past)],
                         ["--numbers", "2"], ["--list", "--suggest-count", "0"], ["--list", "--suggest-count", "11"]):
                with self.subTest(flags=more), redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                    main([*args, *more])
        self.assertIn("跨批去重命中 1 篇", output.getvalue())
        self.assertIn("跨批已有出版版 PDF", output.getvalue())
        self.assertIn("--numbers 3 --with-pdf", output.getvalue())

    def test_cli_previous_is_offline_only(self):
        output = io.StringIO()
        args = ["--run", str(self.run), "--previous", str(self.directory)]
        with patch("litsearch.access_batch.ReadingClient", side_effect=AssertionError), redirect_stdout(output):
            self.assertEqual(main([*args, "--list", "--prefer-open"]), 0)
            with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                main([*args, "--numbers", "4", "--online", "--out-dir", str(self.parent / "never")])
        self.assertIn("已有出版版", output.getvalue())
        self.assertIn("--numbers 4", output.getvalue())
        self.assertFalse((self.parent / "never").exists())


if __name__ == "__main__":
    unittest.main()
