"""End-to-end consent boundaries for checking a few results of a public search."""
from __future__ import annotations

import csv
import hashlib
import json
import shutil
import sys
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
import tempfile
from threading import Event
import unittest
from unittest.mock import MagicMock, patch
from urllib.parse import parse_qs, urlsplit

from litsearch import public_search as search, search_assistant as window, selected_checks as checks
from litsearch.net import NetworkError
from scripts.run_synthetic_demo import network_blocked
from tests import enter_context
from tests.test_discovery import FakeClient, article, crossref_page, page


def read(path: Path):
    return json.loads(path.read_bytes())


def sample(n: int, doi=True):
    return article(str(1000 + n), f"Photonic fiber sample {n} in waveguides",
                   **({"doi": f"10.1234/fiber-{n}"} if doi else {}))


def registry(url, *, timeout):
    assert timeout == 20
    parts = urlsplit(url)
    if parts.hostname == "www.ebi.ac.uk":
        query = parse_qs(parts.query)["query"][0]
        n = int(query.split("-")[-1][:-1]) if query.startswith("DOI:") else int(query.split(":")[1].split()[0]) - 1000
        return page(rows=[sample(n)])
    if parts.hostname != "api.crossref.org":
        raise AssertionError(url)
    if parts.query:
        return crossref_page()
    row = sample(int(parts.path.split("-")[-1]))
    return {"message": {"DOI": row["doi"], "title": [row["title"]]}}


class SelectedCheckTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        enter_context(self, network_blocked())
        enter_context(self, patch.object(search, "MIN_INTERVAL", 0))
        self.original = self.search([sample(n, n != 7) for n in range(1, 8)])
        self.book = checks.catalog(self.original.directory)

    def search(self, rows):
        client = FakeClient(lambda _: page(rows=rows))
        with patch.object(search, "HttpClient", return_value=client):
            return search.run(search.prepare("photonic fiber", crossref=False), self.root, online=True)

    def choose(self, n):
        return self.book.select([next(c.number for c in self.book.choices if c.pmid == str(1000 + n))])

    def detail(self, result):
        content = result.report.read_text(encoding="utf-8")
        self.assertIn('href="selected_review.html"', content)
        path = result.report.parent / "selected_review.html"
        manifest = read(path.parent / "run_manifest.json")
        self.assertEqual(manifest["selected_checks"]["detail"], path.name)
        page = path.read_text(encoding="utf-8")
        self.assertIn('href="review_overview.html"', page)
        self.assertIn("default-src 'none'", page)
        self.assertNotIn("<script", page.lower())
        self.assertNotIn(str(self.root), page)
        self.assertNotRegex(page, r"""(?i)\b(?:href|src)\s*=\s*["'](?:https?:|file:|//)""")
        return page

    def test_self_contained_detail_shows_only_selection_and_no_abstract_or_private_diagnostics(self):
        selected = self.book.select([self.choose(n).choices[0].number for n in (1, 2)])

        def handler(url, **kwargs):
            result = registry(url, **kwargs)
            if "www.ebi.ac.uk" in url:
                result["resultList"]["result"][0]["abstractText"] = "PRIVATE_ABSTRACT in waveguides"
            if "fiber-2" in url and "/works/" in url:
                raise NetworkError("PRIVATE_ERROR " + str(self.root), status=503)
            return result

        result, _, rows = self.verify(selected, handler)
        document = self.detail(result)
        self.assertEqual(document.count("<article "), 2)
        for row in rows:
            self.assertIn(row["题名"], document)
            self.assertIn(row["核验结果"], document)
        for excluded in ("fiber-3", "sample 3", "PRIVATE_ABSTRACT", "PRIVATE_ERROR"):
            self.assertNotIn(excluded, document)
        self.assertIn("HTTP 503", document)
        self.assertIn("仍需人工复核", document)
        self.assertNotIn("waveguides", result.report.read_text(encoding="utf8"))
        replay = search.run(search.from_folder(self.original.directory), self.root)
        self.assertFalse((replay.report.parent / "selected_review.html").exists())

    def verify(self, selection, handler=registry, **options):
        client = MagicMock()
        client.get_json.side_effect = handler
        with patch.object(search, "HttpClient", return_value=client) as make:
            result = checks.run(selection, self.root, online=True, **options)
        make.assert_called_once_with(email="", retries=0, allow_redirects=False)
        client.request.assert_not_called()
        urls = [a.args[0] for a in client.get_json.call_args_list]
        self.assertEqual(len(urls), len(set(urls)))
        self.assertTrue(set(urls) <= selection.outgoing().keys())
        self.assertEqual(result.network, len(urls))
        screen = result.report.parent
        manifest = read(screen / "run_manifest.json")
        self.assertEqual(manifest["metadata_cache"]["network"], len(urls))
        self.assertEqual(manifest["selected_checks"]["requests"], len(urls))
        self.assertEqual(manifest["counts"]["review_ready"], 0)
        self.assertEqual(read(screen / "review_ready.json"), [])
        self.assertIn("selected_checks.csv", result.report.read_text(encoding="utf8"))
        with (screen / "selected_checks.csv").open(encoding="utf-8-sig", newline="") as handle:
            rows = list(csv.DictReader(handle))
        self.assertEqual(len(rows), len(selection.choices))
        return result, urls, rows

    def test_recheck_button_never_opens_a_network_confirmation(self):
        form, tk = MagicMock(), MagicMock()
        form.job = None
        form.parent.get.return_value = str(self.root)
        tk.filedialog.askdirectory.side_effect = ["", str(self.root)]
        with patch.dict(sys.modules, {"tkinter": tk}):
            window.SearchWindow._recheck(form)
            form._submit.assert_not_called()
            window.SearchWindow._recheck(form)
        request = checks.SavedSelection(self.root)
        form._submit.assert_called_once_with(request, False)
        with patch.object(window, "_confirm", side_effect=AssertionError):
            window.SearchWindow._submit(form, request, False)
        args, options = form.worker.submit.call_args
        self.assertEqual(args, (checks.run, request, self.root))
        self.assertIs(options["online"], False)

    def test_recheck_original_selection_replays_gap_without_using_old_answers(self):
        gap = {**sample(2), "title": "A passive optical device"}
        search_run = self.search([sample(1), gap, sample(3)])
        book = checks.catalog(search_run.directory)
        selected = book.select(c.number for c in book.choices if c.pmid != "1003")

        def lookup(url, *, timeout):
            if "ebi.ac.uk" in url and "fiber-2" in url:
                return page(rows=[{**gap, "abstractText": "This photonic fiber is used in the optical device."}])
            if "fiber-2" in url and "?" not in url:
                return {"message": {"DOI": gap["doi"], "title": [gap["title"]]}}
            return registry(url, timeout=timeout)

        old, urls, _ = self.verify(selected, lookup)
        folder = old.report.parent
        path = folder / "run_manifest.json"
        saved = read(path)
        self.assertEqual(saved["selected_checks"]["recovered"], 1)
        for row in saved["selected_checks"]["records"]:
            row.update(status="metadata_conflict", label="BAD_OLD_ANSWER", abstract_check="")
        path.write_text(json.dumps(saved), encoding="utf-8")
        for name in ("review_ready.json", "all_screened_records.json"):
            (folder / name).write_text("BAD_OLD_ANSWER", encoding="utf-8")
        checks_csv = folder / "selected_checks.csv"
        body = checks_csv.read_text(encoding="utf-8-sig").replace("verified", "BAD_OLD_ANSWER")
        self.assertIn("BAD_OLD_ANSWER", body)
        checks_csv.write_text(body, encoding="utf-8-sig")
        before = {p: p.read_bytes() for p in old.directory.rglob("*") if p.is_file()}
        with patch.object(search, "HttpClient", side_effect=AssertionError("offline")):
            plain = search.run(search.SnapshotReplay(search_run.directory, old.directory), self.root)
            result = checks.run(checks.SavedSelection(old.directory), self.root)
        self.assertEqual(before, {p: p.read_bytes() for p in old.directory.rglob("*") if p.is_file()})
        self.assertEqual(read(plain.report.parent / "run_manifest.json")["counts"]["retained"], 2)
        self.assertEqual(result.network, 0)
        self.assertFalse((result.directory / "cache").exists())
        report = result.report.parent
        manifest = read(report / "run_manifest.json")
        selected_report = manifest["selected_checks"]
        self.assertEqual((selected_report["requests"], selected_report["maximum_requests"]), (0, 0))
        self.assertEqual((selected_report["initial_retained"], selected_report["recovered"]), (2, 1))
        self.assertEqual([c["number"] for c in selected_report["records"]], [c.number for c in selected.choices])
        self.assertEqual(manifest["metadata_cache"]["disk_hits"], len(urls))
        self.assertEqual(manifest["metadata_cache"]["network"], 0)
        self.assertFalse(manifest["arguments"]["verify_online"])
        self.assertEqual(manifest["offline_verification"]["started_at_utc"], saved["started_at_utc"])
        self.assertIn("快照", self.detail(result))
        self.assertNotIn("BAD_OLD_ANSWER", self.detail(result))
        self.assertIn("补回 1", result.message)
        records = {r["pmid"]: r for r in read(report / "literature_records.json")}
        self.assertEqual(records["1003"]["identity_status"], "unverified")
        self.assertEqual(records["1002"]["identity_status"], "verified")
        self.assertTrue(any(c["eligible"] for c in records["1002"]["evidence"]))
        self.assertEqual(read(report / "review_ready.json"), [])

    def test_recheck_rejects_changed_selection_before_output_or_cache_use(self):
        old, _, _ = self.verify(self.book.select([1, 2]))
        replay = checks.SavedSelection(old.directory)
        path = old.report.parent / "run_manifest.json"
        original = path.read_bytes()
        before = set(self.root.iterdir())
        with patch.object(search, "HttpClient", side_effect=AssertionError), \
                patch("litsearch.verification.MetadataStore.get", side_effect=AssertionError):
            for change in ({"number": True}, {"number": 2}, {"number": 6},
                           {"doi": "10.1234/wrong"}, {"pmid": "1007"}):
                altered = json.loads(original)
                altered["selected_checks"]["records"][0].update(change)
                path.write_text(json.dumps(altered), encoding="utf-8")
                with self.subTest(change=change), self.assertRaises(ValueError):
                    checks.run(replay, self.root)
            altered = json.loads(original)
            altered["selected_checks"]["discovery_sha256"] = "0" * 64
            path.write_text(json.dumps(altered), encoding="utf-8")
            with self.assertRaises(ValueError):
                checks.run(replay, self.root)
            path.write_bytes(original)
            with self.assertRaises(ValueError):
                checks.run(replay, self.root, online=True)
            with self.assertRaises(ValueError):
                checks.run(replay, old.directory)
        self.assertEqual(before, set(self.root.iterdir()))

    def test_recheck_rejects_substitution_of_another_valid_pick_from_the_same_search(self):
        old, _, _ = self.verify(self.book.select([1, 2]))
        path = old.report.parent / "run_manifest.json"
        original = path.read_bytes()
        saved = json.loads(original)
        other = self.book.select([3]).choices[0]
        saved["selected_checks"]["records"][1].update(number=3, doi=other.doi, pmid=other.pmid)
        path.write_text(json.dumps(saved), encoding="utf-8")
        replay = checks.SavedSelection(old.directory)
        with self.assertRaises(ValueError):
            replay.restore()
        path.write_bytes(original)
        table = old.report.parent / "selected_checks.csv"
        table.write_text("编号,题名,DOI,PMID\n", encoding="utf-8-sig")
        with self.assertRaises(ValueError):
            replay.restore()

    def test_recheck_refuses_network_paths_before_filesystem_access(self):
        remote = Path("//files.invalid/archive/verify-old")
        form = MagicMock()
        form.job = None
        form.parent.get.return_value = str(remote)
        with patch.object(Path, "lstat", side_effect=AssertionError), \
                patch.object(Path, "is_dir", side_effect=AssertionError):
            window.SearchWindow._submit(form, checks.SavedSelection(self.original.directory), False)
            form.worker.submit.assert_not_called()
            with self.assertRaises(ValueError):
                checks.run(checks.SavedSelection(remote), self.root)
            with self.assertRaises(ValueError):
                checks.run(checks.SavedSelection(self.original.directory), remote)

    def test_recheck_requires_unexpired_snapshots_and_cannot_use_its_own_output(self):
        old, _, _ = self.verify(self.choose(2))
        replay = checks.SavedSelection(old.directory)
        scope = checks.snapshot_scope(old.directory)
        with patch("litsearch.verification.datetime", wraps=datetime) as clock, \
                patch.object(search, "HttpClient", side_effect=AssertionError):
            clock.now.return_value = scope.completed + timedelta(days=8)
            result = checks.run(replay, self.root)
        manifest = read(result.report.parent / "run_manifest.json")
        self.assertEqual(manifest["metadata_cache"]["disk_hits"], 0)
        self.assertGreater(manifest["metadata_cache"]["offline_misses"], 0)
        self.assertEqual(manifest["counts"]["identity_verified"], 0)
        self.assertEqual(manifest["counts"]["review_ready"], 0)
        self.assertIn("快照", self.detail(result))
        self.assertIn("没有可用的本地快照", self.detail(result))
        with self.assertRaises(ValueError):
            checks.run(checks.SavedSelection(result.directory), self.root)

    def test_recheck_cannot_expand_the_scope_or_read_cache_after_a_changed_replay(self):
        prior, _, _ = self.verify(self.choose(2))
        replay = checks.SavedSelection(prior.directory)
        selected, scope = replay.restore()
        changed = replace(selected, choices=(replace(selected.choices[0], title="Changed after selection"),))
        expanded = replace(scope, urls=scope.urls.union(self.choose(3).outgoing()))
        with patch("litsearch.verification.MetadataStore.get", side_effect=AssertionError), \
                patch.object(search, "HttpClient", side_effect=AssertionError):
            for inputs in ((changed, scope), (selected, expanded)):
                with patch.object(checks.SavedSelection, "restore", return_value=inputs), self.assertRaises(ValueError):
                    checks.run(replay, self.root)

    def test_recheck_with_a_broken_notice_response_keeps_the_other_pick_independent(self):
        prior, urls, _ = self.verify(self.book.select([1, 2]))
        reverse = next(url for url in urls if "updates" in url)
        snapshot = prior.directory / "cache" / (hashlib.sha256(reverse.encode()).hexdigest() + ".json")
        self.assertEqual(read(snapshot)["url"], reverse)
        snapshot.write_text("{}", encoding="utf-8")
        with patch.object(search, "HttpClient", side_effect=AssertionError):
            result = checks.run(checks.SavedSelection(prior.directory), self.root)
        manifest = read(result.report.parent / "run_manifest.json")
        self.assertCountEqual([r["status"] for r in manifest["selected_checks"]["records"]],
                              ["verified_updates_unknown", "verified"])
        self.assertEqual(manifest["metadata_cache"]["offline_misses"], 1)
        self.assertEqual(result.network, 0)
        self.assertEqual(read(result.report.parent / "review_ready.json"), [])

    def test_offline_replay_rechecks_raw_snapshots_without_importing_old_decisions(self):
        prior, urls, _ = self.verify(self.choose(2))
        (prior.report.parent / "review_ready.json").write_text("not a review", encoding="utf8")
        source = search.from_folder(self.original.directory)
        before = {p: p.read_bytes() for p in prior.directory.rglob("*") if p.is_file()}
        with patch.object(search, "HttpClient", side_effect=AssertionError("offline")):
            plain = search.run(source, self.root)
            result = search.run(search.SnapshotReplay(self.original.directory, prior.directory), self.root)
        self.assertEqual(result.network, 0)
        self.assertEqual(before, {p: p.read_bytes() for p in prior.directory.rglob("*") if p.is_file()})
        self.assertEqual(read(plain.report.parent / "run_manifest.json")["counts"]["identity_verified"], 0)
        plain_page = plain.report.read_text(encoding="utf8")
        self.assertIn("缺快照的连续记录", plain_page)
        self.assertIn("顺序 1–6", plain_page)
        self.assertNotIn("顺序 1–7", plain_page)
        self.assertNotIn("缺快照的连续记录", result.report.read_text(encoding="utf8"))
        manifest = read(result.report.parent / "run_manifest.json")
        self.assertEqual(manifest["metadata_cache"]["disk_hits"], len(urls))
        self.assertGreater(manifest["metadata_cache"]["outside_selection"], 0)
        self.assertEqual(manifest["metadata_cache"]["network"], 0)
        self.assertEqual(manifest["counts"]["identity_verified"], 1)
        self.assertEqual(manifest["counts"]["review_ready"], 0)
        self.assertNotIn("selected_checks", manifest)
        self.assertEqual(read(result.report.parent / "review_ready.json"), [])
        rows = read(result.report.parent / "all_screened_records.json")
        self.assertEqual([r["pmid"] for r in rows if r["identity_status"] == "verified"], ["1002"])
        with (result.report.parent / "review_queue.csv").open(encoding="utf-8-sig", newline="") as handle:
            others = [row for row in csv.DictReader(handle) if row["PMID"] != "1002"]
        self.assertEqual(len(others), 6)
        for row in others:
            self.assertIn("查询不在所选批次内", row["核验待查项"])
            self.assertNotIn("没有可用的本地快照", row["核验待查项"])
            self.assertIn("核验批次", row["下一步"])
            self.assertNotIn("联网", row["下一步"])
        page_text = result.report.read_text(encoding="utf8")
        self.assertIn("快照", result.message)
        self.assertIn("引用前", page_text)
        self.assertIn("不在所选批次内", page_text)
        self.assertIn("撤稿", page_text)
        self.assertNotIn(str(prior.directory), page_text)
        self.assertNotIn("offline_verification", read(plain.report.parent / "run_manifest.json"))

    def test_replay_refuses_online_mode_wrong_folder_and_writing_into_old_run(self):
        prior, _, _ = self.verify(self.choose(2))
        with patch.object(search, "HttpClient", side_effect=AssertionError("offline")):
            for run, target, online in ((prior.directory, self.root, True),
                                        (prior.directory, prior.directory, False),
                                        (prior.directory / "cache", self.root, False),
                                        (self.original.directory, self.root, False)):
                before = set(target.iterdir())
                with self.subTest(run=run, online=online, target=target), self.assertRaises(ValueError):
                    search.run(search.SnapshotReplay(self.original.directory, run), target, online=online)
                self.assertEqual(set(target.iterdir()), before)

    def test_cache_scope_cannot_expand_to_other_records_or_later_snapshots(self):
        from litsearch.verification import MetadataStore

        prior, urls, _ = self.verify(self.choose(2))
        scope = checks.snapshot_scope(prior.directory)
        store = MetadataStore(scope.directory, None, offline=True, scope=scope)
        unrelated = next(iter(self.choose(3).outgoing()))
        with patch.object(Path, "is_file", side_effect=AssertionError("no filesystem lookup")):
            with self.assertRaisesRegex(NetworkError, "所选批次不含该查询"):
                store.get(unrelated)
        self.assertEqual(store.stats()["offline_misses"], 1)
        self.assertEqual(store.stats()["outside_selection"], 1)
        self.assertEqual(store.stats()["network"], 0)
        record = next(scope.directory.glob("*.json"))
        saved = read(record)
        self.assertIn(saved["url"], urls)
        for changes in ({"url": unrelated}, {"data": {"untrusted": True}},
                        {"fetched_at_utc": (scope.completed + timedelta(seconds=1)).isoformat()},
                        {"fetched_at_utc": (scope.started - timedelta(seconds=1)).isoformat()}):
            with self.subTest(changes=list(changes)):
                record.write_text(json.dumps({**saved, **changes}), encoding="utf8")
                with self.assertRaises(NetworkError):
                    store.get(saved["url"])
        record.write_text(json.dumps(saved), encoding="utf8")
        with patch("litsearch.discovery_bridge._redirected", return_value=True):
            with self.assertRaises(NetworkError):
                store.get(saved["url"])
        store.get(saved["url"])
        self.assertEqual(store.stats()["disk_hits"], 1)
        self.assertEqual(store.stats()["outside_selection"], 1)
        self.assertGreater(store.stats()["offline_misses"], store.stats()["outside_selection"])
        self.assertEqual(store.stats()["network"], 0)

    def test_expired_verification_never_carries_a_previous_pass(self):
        prior, _, _ = self.verify(self.choose(2))
        with patch("litsearch.verification.datetime", wraps=datetime) as clock:
            clock.now.return_value = checks.snapshot_scope(prior.directory).completed + timedelta(days=8)
            result = search.run(search.SnapshotReplay(self.original.directory, prior.directory), self.root)
        manifest = read(result.report.parent / "run_manifest.json")
        self.assertEqual(manifest["counts"]["identity_verified"], 0)
        self.assertEqual(manifest["metadata_cache"]["disk_hits"], 0)
        self.assertEqual(result.network, 0)

    def test_prior_clean_snapshot_cannot_override_a_new_notice_or_mismatched_title(self):
        prior, _, _ = self.verify(self.choose(2))
        for changes, expected in (
            ({"commentCorrectionList": {"commentCorrection": [
                {"type": "Retraction in", "source": "MED", "id": "5578"}]}}, {"retracted", "publication_update"}),
            ({"title": "Photonic fiber design for an unrelated application"}, {"metadata_conflict"}),
        ):
            with self.subTest(changes=list(changes)):
                current = self.search([{**sample(2), **changes}])
                replay = search.run(search.SnapshotReplay(current.directory, prior.directory), self.root)
                row, = read(replay.report.parent / "all_screened_records.json")
                self.assertIn(row["identity_status"], expected)
                self.assertFalse(any(card.get("eligible") for card in row["evidence"]))
                self.assertEqual(read(replay.report.parent / "review_ready.json"), [])
                self.assertEqual(replay.network, 0)

    def test_selected_batch_receipt_must_be_complete_and_have_bounded_valid_ids(self):
        prior, _, _ = self.verify(self.choose(2))
        path = prior.report.parent / "run_manifest.json"
        saved = read(path)
        record, = saved["selected_checks"]["records"]
        for changed in (
            {"schema_version": 3.0},
            {"selected_checks": {"records": []}},
            {"selected_checks": {"records": [record] * (checks.MAX_SELECTED + 1)}},
            {"selected_checks": {"records": [{"doi": "not a DOI", "pmid": ""}]}},
            {"selected_checks": {"records": [{"doi": "", "pmid": 1002}]}},
            {"arguments": {**saved["arguments"], "verify_online": False}},
            {"status": "running"},
            {"completed_at_utc": "9999-01-01T00:00:00+00:00"},
            {"completed_at_utc": "2026-01-01"},
        ):
            with self.subTest(field=list(changed)), self.assertRaises(ValueError):
                path.write_text(json.dumps({**saved, **changed}), encoding="utf8")
                checks.snapshot_scope(prior.directory)
        path.write_text(json.dumps(saved), encoding="utf8")
        with patch.object(checks, "_redirected", side_effect=lambda p: p.name == "cache"):
            with self.assertRaises(ValueError):
                checks.snapshot_scope(prior.directory)

    def test_search_is_preserved_and_only_chosen_ids_are_submitted(self):
        before = {p: p.read_bytes() for p in self.original.directory.rglob("*") if p.is_file()}
        selected = self.choose(2)
        preview = selected.preview()
        for s in ("10.1234/fiber-2", "1002", "www.ebi.ac.uk", "api.crossref.org", "4 次"):
            self.assertIn(s, preview)
        for s in ("10.1234/fiber-1", "1001", "waveguides", str(self.root)):
            self.assertNotIn(s, preview)
        result, urls, rows = self.verify(selected)
        self.assertEqual((result.checked, result.total, len(urls)), (1, 1, 3))
        self.assertTrue(all("fiber-2" in u and "waveguides" not in u for u in urls))
        self.assertEqual(rows[0]["身份核验"], "verified")
        self.assertEqual(rows[0]["核查DOI"], "10.1234/fiber-2")
        records = read(result.report.parent / "all_screened_records.json")
        self.assertEqual(len(records), 7)
        self.assertEqual([r["pmid"] for r in records if r["identity_checks"]], ["1002"])
        self.assertEqual({r["identity_status"] for r in records if r["pmid"] != "1002"}, {"unverified"})
        with (result.report.parent / "review_queue.csv").open(encoding="utf-8-sig", newline="") as handle:
            unselected = [row["PMID"] for row in csv.DictReader(handle) if "未选入本次核验" in row["下一步"]]
        self.assertCountEqual(unselected, [r["pmid"] for r in records if r["pmid"] != "1002"])
        self.assertEqual({r["review_status"] for r in records}, {"pending"})
        self.assertEqual(before, {p: p.read_bytes() for p in self.original.directory.rglob("*") if p.is_file()})
        # A normal replay of the new directory still has no implicit network or trust.
        replay = search.run(search.from_folder(result.directory), self.root)
        self.assertNotIn("selected_checks.csv", replay.report.read_text(encoding="utf8"))
        self.assertTrue(all(r["identity_status"] == "unverified"
                            for r in read(replay.report.parent / "all_screened_records.json")))

    def test_no_second_provider_for_doi_discovered_via_pmid(self):
        selected = self.choose(7)
        self.assertNotIn("api.crossref.org", selected.preview())
        result, urls, rows = self.verify(selected)
        self.assertEqual(len(urls), 1)
        self.assertIn("EXT_ID%3A1007", urls[0])
        self.assertEqual((result.checked, rows[0]["身份核验"]), (0, "verified_updates_unknown"))
        self.assertEqual(rows[0]["新发现未转发的DOI"], "10.1234/fiber-7")
        self.assertFalse(rows[0]["核查DOI"])
        self.assertIn("未发送", rows[0]["核验待查项"])

    def test_missing_abstract_needs_selection_and_full_checks_before_becoming_a_candidate(self):
        early = {**sample(2), "title": "A passive optical device"}
        old = self.search([sample(1), early, {**sample(3), "title": "Missing another abstract"},
                           {**sample(4), "title": "Has text", "abstractText": "Unrelated method"},
                           {**sample(5), "title": "Supplementary material for a study"}])
        before = {p: p.read_bytes() for p in old.directory.rglob("*") if p.is_file()}
        book = checks.catalog(old.directory)
        self.assertEqual({c.pmid for c in book.choices}, {"1001", "1002", "1003"})
        chosen = book.select([next(c.number for c in book.choices if c.pmid == "1002")])
        self.assertTrue(chosen.choices[0].abstract_gap)
        with patch.object(search, "HttpClient", side_effect=AssertionError):
            changed = replace(chosen.choices[0], abstract_gap=False)
            with self.assertRaisesRegex(ValueError, "变化"):
                checks.run(replace(chosen, choices=(changed,)), self.root, online=True)
        self.assertIn("补查摘要", chosen.preview())
        self.assertNotIn("passive", chosen.preview())
        self.assertNotIn("photonic", chosen.preview())

        def lookup(url, *, timeout):
            if "ebi.ac.uk" in url:
                return page(rows=[{**early, "abstractText": "A photonic fiber. PRIVATE_EXTRA."}])
            if "?" not in url:
                return {"message": {"DOI": early["doi"], "title": [early["title"]]}}
            return crossref_page()

        result, urls, rows = self.verify(chosen, lookup)
        self.assertEqual(len(urls), 3)
        self.assertEqual(rows[0]["保留为候选"], "是")
        self.assertIn("补回", rows[0]["摘要补查"])
        self.assertIn("补回", self.detail(result))
        self.assertNotIn("PRIVATE_EXTRA", self.detail(result))
        self.assertNotIn("PRIVATE_EXTRA", result.report.read_text(encoding="utf-8"))
        self.assertEqual(before, {p: p.read_bytes() for p in old.directory.rglob("*") if p.is_file()})
        folder = result.report.parent
        kept = read(folder / "literature_records.json")
        self.assertEqual({r["pmid"] for r in kept}, {"1001", "1002"})
        returned = next(r for r in kept if r["pmid"] == "1002")
        self.assertEqual(returned["abstract"], "")
        self.assertIn("photonic fiber", returned["verified_abstract"])
        self.assertEqual(returned["review_status"], "pending")
        all_rows = read(folder / "all_screened_records.json")
        self.assertEqual([r["pmid"] for r in all_rows if r["identity_checks"]], ["1002"])
        self.assertEqual(read(folder / "run_manifest.json")["selected_checks"]["recovered"], 1)
        self.assertEqual(read(folder / "run_manifest.json")["selected_checks"]["initial_retained"], 1)
        self.assertIn("重放初筛保留 1 条", result.report.read_text(encoding="utf-8"))
        self.assertEqual(read(folder / "run_manifest.json")["keyword_gaps"]["title_only"]["records"], 1)
        replayed = search.run(search.from_folder(result.directory), self.root)
        self.assertEqual([r["pmid"] for r in read(replayed.report.parent / "literature_records.json")], ["1001"])

    def test_existing_updates_on_unselected_articles_are_not_lost_or_queried(self):
        link = {"type": "Erratum in", "source": "MED", "id": "5678"}
        noted = {**sample(2), "commentCorrectionList": {"commentCorrection": [link]}}
        gap = {**noted, "title": "Other study with a notice", "id": "1003", "doi": "10.1234/other"}
        old = self.search([sample(1), noted, gap])
        book = checks.catalog(old.directory)
        self.assertEqual({c.pmid for c in book.choices}, {"1001", "1002"})
        result, urls, _ = self.verify(book.select([next(c.number for c in book.choices if c.pmid == "1001")]))
        self.assertTrue(all("fiber-1" in u for u in urls))
        initial = read(old.report.parent / "literature_records.json")
        article = next(r for r in initial if r["pmid"] == "1002")
        now = read(result.report.parent / "literature_records.json")
        after = next(r for r in now if r["pmid"] == "1002")
        self.assertEqual(article["identity_status"], "publication_update")
        self.assertEqual(after["identity_status"], article["identity_status"])
        self.assertEqual(after["source_notices"], article["source_notices"])
        self.assertFalse(after["identity_checks"])
        self.assertFalse(any(c["eligible"] for c in after["evidence"]))

    def test_gap_lookup_blocks_invalid_updates_notice_conflict_unknown_and_nonmatching_text(self):
        local = {**sample(2), "title": "Optical device"}
        original = self.search([local])
        book = checks.catalog(original.directory)
        selected = book.select([book.choices[0].number])
        for mode in ("unrelated", "missing", "count", "retracted", "different", "offline", "preprint"):
            def handler(url, *, timeout):
                if mode == "offline":
                    raise NetworkError("test offline")
                if "ebi.ac.uk" in url:
                    abstract = {"unrelated": "Healthy match", "missing": ""}.get(mode, "photonic fiber")
                    remote = {**local, "abstractText": abstract}
                    if mode == "different":
                        remote["title"] = "Mismatched paper"
                    if mode == "preprint":
                        remote["pubTypeList"] = {"pubType": ["Preprint"]}
                    return page(rows=[remote])
                if "?" not in url:
                    return {"message": {"DOI": local["doi"], "title": [local["title"]]}}
                if mode == "count":
                    return crossref_page(count="unknown")
                if mode == "retracted":
                    return crossref_page(rows=[{"DOI": "10.1234/note", "update-to": [
                        {"DOI": local["doi"], "type": "retraction"}]}])
                return crossref_page()

            with self.subTest(mode=mode):
                result, _, rows = self.verify(selected, handler)
                self.assertEqual(rows[0]["保留为候选"], "否")
                self.assertTrue(rows[0]["摘要补查"])
                self.assertEqual(read(result.report.parent / "literature_records.json"), [])
                if mode == "count":
                    self.assertEqual(rows[0]["身份核验"], "verified_updates_unknown")
                    self.assertEqual(rows[0]["建议操作"], "补查撤稿和更正")
                    self.assertIn("补查撤稿和更正", (result.report.parent / "review_queue.csv").read_text(encoding="utf-8"))
                if mode == "retracted":
                    self.assertEqual(rows[0]["身份核验"], "retracted")

    def test_gap_and_regular_picks_in_one_request_keep_original_order_and_flags(self):
        local = {**sample(2), "title": "Other device without an abstract"}
        old = self.search([local, sample(3), sample(1)])
        book = checks.catalog(old.directory)
        choices = [c for c in book.choices if c.pmid in ("1002", "1003")]
        selection = book.select([c.number for c in reversed(choices)])

        def handler(url, *, timeout):
            if "fiber-2" not in url:
                return registry(url, timeout=timeout)
            if "ebi.ac.uk" in url:
                return page(rows=[{**local, "abstractText": "Use a photonic fiber."}])
            if "?" in url:
                return crossref_page()
            return {"message": {"DOI": local["doi"], "title": [local["title"]]}}

        result, urls, rows = self.verify(selection, handler)
        self.assertEqual(len(urls), 6)
        self.assertEqual([r["PMID"] for r in rows], [c.pmid for c in choices])
        self.assertEqual([bool(r["摘要补查"]) for r in rows], [c.abstract_gap for c in choices])
        manifest = read(result.report.parent / "run_manifest.json")
        self.assertEqual(manifest["selected_checks"]["initial_retained"], 2)
        self.assertEqual(manifest["selected_checks"]["recovered"], 1)
        self.assertEqual(manifest["counts"]["identity_verified"], 2)
        self.assertEqual(manifest["counts"]["retained"], 3)

    def test_differing_byline_shows_the_affected_position_and_preserves_source_counts(self):
        row = dict(sample(2), authorList={"author": [
            {"fullName": "Li Y", "firstName": "Yi", "lastName": "Li"},
            {"fullName": "Smith A", "firstName": "Ana", "lastName": "Smith"}]})
        selected = checks.catalog(self.search([row]).directory).select([1])

        def handler(url, **kwargs):
            if "www.ebi.ac.uk" in url:
                return page(rows=[row])
            data = registry(url, **kwargs)
            if "/works/" in url:
                data["message"]["author"] = [{"family": "Li", "given": "Yi"}]
            return data

        result, _, rows = self.verify(selected, handler)
        self.assertEqual(rows[0]["身份核验"], "metadata_conflict")
        self.assertIn("作者不一致", rows[0]["核验待查项"])
        report = result.report.read_text(encoding="utf8")
        self.assertIn("第 2 位", report)
        detail = self.detail(result)
        self.assertIn("第 2 位", detail)
        self.assertIn("第 2 位", rows[0]["下一步"])
        self.assertIn("Smith A", detail)
        self.assertIn("未列出这一位", detail)
        self.assertIn("Crossref 署名 1 条", report)
        self.assertIn("Europe PMC 署名 2 条", report)
        with (result.report.parent / "selected_comparison.csv").open(encoding="utf-8-sig", newline="") as handle:
            by_source = {r["来源"]: r["来源值"] for r in csv.DictReader(handle) if r["核对字段"] == "作者"}
        self.assertEqual(by_source, {"Crossref": "Yi Li", "Europe PMC": "Li Y | Smith A"})

    def test_show_original_year_and_both_release_dates_without_erasing_a_conflict(self):
        row = dict(sample(2), pubYear="2025", electronicPublicationDate="2024-11-07",
                   journalInfo={"printPublicationDate": "2025-03-01", "yearOfPublication": 2025})
        source = self.search([row])
        selected = checks.catalog(source.directory).select([1])
        def handler(url, **kwargs):
            if "www.ebi.ac.uk" in url:
                return page(rows=[row])
            data = registry(url, **kwargs)
            if "/works/" in url:
                data["message"].update({"published": {"date-parts": [[2024, 11, 7]]},
                                        "published-online": {"date-parts": [[2024, 11, 7]]},
                                        "published-print": {"date-parts": [[2025, 2, 31]]}})
            return data
        result, _, rows = self.verify(selected, handler)
        self.assertEqual(rows[0]["身份核验"], "metadata_conflict")
        self.assertIn("年份不一致", rows[0]["核验待查项"])
        self.assertIn("在线发表", rows[0]["下一步"])
        report = result.report.read_text(encoding="utf8")
        self.assertIn("初筛年份 2025", report)
        self.assertIn("Crossref 在线 2024-11-07", report)
        self.assertIn("Europe PMC 在线 2024-11-07，纸刊 2025-03-01", report)
        self.assertNotIn("2025-02-31", report)
        detail = self.detail(result)
        for text in ("在线发表", "2024-11-07", "纸刊出版", "2025-03-01", "年份不一致"):
            self.assertIn(text, detail)
        self.assertNotIn("2025-02-31", detail)
        with (result.report.parent / "selected_comparison.csv").open(encoding="utf-8-sig", newline="") as handle:
            by_source = {r["来源"]: r for r in csv.DictReader(handle)}
        self.assertEqual(by_source["Crossref"]["初筛值"], "2025")
        self.assertEqual(by_source["Crossref"]["来源值"], "2024")
        self.assertEqual(by_source["Crossref"]["来源纸刊日期"], "")
        self.assertEqual(by_source["Europe PMC"]["来源纸刊日期"], "2025-03-01")

    def test_comparison_escapes_markup_and_formulas_and_reports_title_and_journal(self):
        row = dict(sample(3), journalInfo={"journal": {"title": "Index label"}})
        selected = checks.catalog(self.search([row]).directory).select([1])
        def handler(url, **kwargs):
            data = registry(url, **kwargs)
            if "/works/" in url:
                data["message"].update({"title": ["=1+1"], "container-title": ["Other <script>title</script>"]})
            return data
        result, _, rows = self.verify(selected, handler)
        self.assertIn("题名、刊名不一致", rows[0]["核验待查项"])
        self.assertIn("刊名", rows[0]["下一步"])
        self.assertIn("题名", rows[0]["下一步"])
        report = result.report.read_text(encoding="utf8")
        self.assertNotIn("<script>", report)
        self.assertIn("selected_comparison.csv", report)
        self.assertIn("初筛刊名 Index label", report)
        detail = self.detail(result)
        self.assertIn("&lt;script&gt;title&lt;/script&gt;", detail)
        self.assertIn("=1+1", detail)
        with (result.report.parent / "selected_comparison.csv").open(encoding="utf-8-sig", newline="") as handle:
            details = list(csv.DictReader(handle))
        self.assertEqual({d["核对字段"] for d in details}, {"题名", "刊名"})
        self.assertTrue(any(d["来源值"] == "'=1+1" for d in details))

    def test_zero_notices_retraction_correction_invalid_response_and_mismatch_are_distinct(self):
        for mode, expected in (("zero", "verified"), ("retraction", "retracted"),
                               ("correction", "publication_update"), ("broken", "verified_updates_unknown"),
                               ("mismatch", "metadata_conflict")):
            def handler(url, **kwargs):
                if "/works?" in url:
                    if mode == "broken":
                        return crossref_page(count="unknown")
                    if mode in ("correction", "retraction"):
                        return crossref_page([{"DOI": "10.1234/notice", "update-to": [
                            {"DOI": "10.1234/fiber-1", "type": mode}]}])
                if mode == "mismatch" and "/works/" in url:
                    return {"message": {"DOI": "10.1234/other", "title": ["Different work"]}}
                return registry(url, **kwargs)
            with self.subTest(mode=mode):
                result, _, rows = self.verify(self.choose(1), handler)
                self.assertEqual(rows[0]["身份核验"], expected)
                self.assertEqual(result.checked, int(expected == "verified"))
                detail = self.detail(result)
                if mode in ("correction", "retraction"):
                    self.assertIn("10.1234/notice", rows[0]["更新通知DOI"])
                    self.assertIn("10.1234/notice", detail)
                if mode == "broken":
                    self.assertIn("返回内容异常", rows[0]["核验待查项"])
                    self.assertIn("反向查询未完成", detail)
                    self.assertNotIn("反向查询返回 0 条", detail)
                if mode == "zero":
                    self.assertIn("反向查询返回 0 条", detail)

    def test_catalog_rejects_edited_titles_and_renumbering_before_showing_choices(self):
        report = self.original.directory / "capture" / "discovery.json"
        original = report.read_bytes()
        missing = read(report)
        missing["candidates"].pop(0)
        missing["counts"]["candidates"] -= 1
        for label, changed in (("title", original.replace(b"sample 1", b"sample X")),
                               ("renumbered", json.dumps(missing).encode())):
            with self.subTest(label=label):
                self.assertNotEqual(original, changed)
                report.write_bytes(changed)
                with self.assertRaises(ValueError):
                    checks.catalog(self.original.directory)
                replay = search.run(search.LocalReplay(self.original.directory), self.root)
                self.assertEqual(replay.network, 0)
                self.assertEqual(checks.catalog(replay.directory).choices, self.book.choices)

    def test_catalog_rejects_malformed_report_hash_but_can_replay_the_responses(self):
        path = self.original.directory / "screen" / "run_manifest.json"
        manifest = read(path)
        for value in (None, ["invalid"], "x" * 1024):
            with self.subTest(value_type=type(value).__name__):
                manifest["input"]["sha256"] = value
                path.write_text(json.dumps(manifest), encoding="utf-8")
                with self.assertRaises(ValueError):
                    checks.catalog(self.original.directory)
                self.assertEqual(search.from_folder(self.original.directory), self.book.search)

    def test_standalone_capture_has_the_same_choices_without_an_optional_screen(self):
        bare = self.root / "standalone" / "capture"
        shutil.copytree(self.original.directory / "capture", bare)
        catalog = checks.catalog(bare)
        self.assertEqual(catalog.choices, self.book.choices)
        self.assertEqual(catalog.source_sha256, self.book.source_sha256)

    def test_selection_limits_explicit_consent_and_unchanged_input(self):
        for numbers in ((), (1, 1), (False,), (True,), (1.0,), (-1,), (9999,), range(1, 7)):
            with self.subTest(numbers=numbers), self.assertRaises(ValueError):
                self.book.select(numbers)
        selection = self.choose(1)
        with patch.object(search, "HttpClient", side_effect=AssertionError):
            for online in (None, "true", 1, False):
                with self.assertRaises(ValueError):
                    checks.run(selection, self.root, online=online)
            with self.assertRaises(ValueError):
                checks.run(selection, self.original.directory, online=True)
            with self.assertRaises(ValueError):
                changed = replace(selection.choices[0], doi="10.1234/other")
                checks.run(replace(selection, choices=(changed,)), self.root, online=True)
            file = self.original.directory / "capture" / "discovery.json"
            raw = file.read_bytes()
            file.write_bytes(raw + b"\n")
            with self.assertRaises(ValueError):
                checks.run(selection, self.root, online=True)
            file.write_bytes(raw)
            (file.parent / "response_0001.json").write_bytes(b"{}")
            with self.assertRaises(ValueError):
                checks.run(selection, self.root, online=True)
        self.assertEqual(list(self.root.iterdir()), [self.original.directory])

    def test_changed_unselected_response_stops_before_verification(self):
        selected = self.choose(1)
        folder = self.original.directory / "capture"
        index = folder / "responses.json"
        entries = read(index)
        path = folder / entries[0]["file"]
        original = path.read_bytes()
        changed = original.replace(b"sample 2", b"sample X")
        self.assertNotEqual(original, changed)
        self.assertEqual(len(changed), entries[0]["bytes"])
        client = MagicMock()
        client.get_json.side_effect = registry

        def change_after_confirmation(_):
            if path.read_bytes() == original:
                path.write_bytes(changed)
                entries[0]["sha256"] = hashlib.sha256(changed).hexdigest()
                index.write_text(json.dumps(entries), encoding="utf8")

        with patch.object(search, "HttpClient", return_value=client):
            with self.assertRaises(ValueError):
                checks.run(selected, self.root, online=True, progress=change_after_confirmation)
        self.assertEqual(path.read_bytes(), changed)
        client.get_json.assert_not_called()

    def test_candidate_change_on_replay_stops_before_network(self):
        real = checks._choices
        def changed(merged, candidates, notices):
            if calls.call_count > 1:
                for rec in merged:
                    rec.title = "Changed after confirmation"
            return real(merged, candidates, notices)
        with patch.object(checks, "_choices", side_effect=changed) as calls, \
                patch.object(search, "HttpClient") as make:
            with self.assertRaisesRegex(ValueError, "变化"):
                checks.run(self.choose(3), self.root, online=True)
        make.return_value.get_json.assert_not_called()

    def test_cancel_and_provider_pause_do_not_generate_phantom_requests(self):
        selected = self.book.select([1, 2, 3])
        stop = Event()
        stop.set()
        result, urls, _ = self.verify(selected, cancelled=stop)
        self.assertEqual((result.network, urls), (0, []))
        stop.clear()
        def stopping(url, **kwargs):
            stop.set()
            return registry(url, **kwargs)
        result, urls, rows = self.verify(selected, stopping, cancelled=stop)
        self.assertEqual(len(urls), 1)
        self.assertEqual(result.checked, 0)
        self.assertTrue(all("已停止" in row["核验待查项"] for row in rows))
        with (result.report.parent / "review_queue.csv").open(encoding="utf-8-sig", newline="") as handle:
            stopped = [r for r in csv.DictReader(handle) if "已停止" in r["核验待查项"]]
        self.assertEqual(len(stopped), 3)
        self.assertTrue(all("identity_audit.csv" in row["下一步"] for row in stopped))
        def paused(url, **kwargs):
            if "api.crossref.org" in url:
                raise NetworkError("busy", status=429)
            return registry(url, **kwargs)
        result, urls, rows = self.verify(selected, paused)
        self.assertEqual(sum("api.crossref.org" in u for u in urls), 1)
        self.assertEqual(sum("www.ebi.ac.uk" in u for u in urls), 3)
        self.assertIn("暂停", result.message)
        self.assertTrue(all(row["身份核验"] == "verified_updates_unknown" for row in rows))

    def test_decline_never_submits_the_verification(self):
        form = MagicMock()
        form.job = None
        form.parent.get.return_value = str(self.root)
        with patch.object(window, "_confirm", return_value=False):
            window.SearchWindow._submit(form, self.choose(1), True)
        form.worker.submit.assert_not_called()

    def test_unconfirmed_endpoint_is_never_sent(self):
        query = self.choose(1)
        with patch.object(search, "HttpClient") as make:
            client = search.ConfirmedClient(query.outgoing(), Event(), lambda _: None)
            for url in ("https://api.crossref.org/works/10.1234%2Fother", "https://example.org/"):
                with self.assertRaises(NetworkError):
                    client.get_json(url)
            make.return_value.get_json.assert_not_called()
            first = next(iter(query.outgoing()))
            client.get_json(first)
            with self.assertRaises(NetworkError):
                client.get_json(first)
            self.assertEqual((client.attempts, make.return_value.get_json.call_count), (1, 1))


if __name__ == "__main__":
    unittest.main()
