"""Other forms can be inspected and applied locally without widening any saved request."""
from __future__ import annotations

import csv
from dataclasses import replace
import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from litsearch import access_batch, local_spellings, public_search as ps, selected_checks
from litsearch.models import IDENTIFIER_CONFLICT, Record, SOURCE_QUARANTINE
from litsearch.topics import keyword_topic
from scripts.run_synthetic_demo import network_blocked
from tests import enter_context
from tests.test_discovery import FakeClient, article, page


def _digest(folder):
    return {p.relative_to(folder): hashlib.sha256(p.read_bytes()).digest()
            for p in folder.rglob("*") if p.is_file()}


def _rows():
    return [
        article("120", "Beta-arbutin in tea", doi="10.1234/source"),
        article("121", "β-Arbutin in berries", doi="10.1234/first"),
        article("122", "Plant extracts", abstractText="β-arbutin in plants", doi="10.1234/second"),
        article("123", "Arbutin concentrations", doi="10.1234/broad"),
        article("124", "Alpha-arbutin comparison", doi="10.1234/different"),
    ]


class LocalSpellingTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        enter_context(self, network_blocked())

    def capture(self, term="beta-arbutin", rows=None, **kw):
        query = ps.prepare(term, crossref=False, **kw)
        client = FakeClient(lambda _: page(rows=_rows() if rows is None else rows))
        with patch.object(ps, "HttpClient", return_value=client), patch.object(ps, "MIN_INTERVAL", 0):
            return ps.run(query, self.root, online=True)

    def test_local_recovers_only_attested_variant_and_replays_without_new_requests(self):
        original = self.capture(europepmc_open_extra=True)
        self.assertEqual(original.retained, 1)
        self.assertIn("补筛写法", original.message)
        old = _digest(original.directory)
        options = ps.spellings(original.report.parent)
        self.assertEqual([(x.term, x.records, x.titles) for x in options.choices], [("β-arbutin", 2, 1)])
        chosen = options.select(("β-arbutin",))
        with patch.object(ps, "HttpClient", side_effect=AssertionError):
            result = ps.run(chosen, self.root)
            self.assertEqual((result.retained, result.network), (3, 0))
            self.assertIn("新增 2 条", result.message)
            self.assertIn("spelling_changes.csv", result.report.read_text(encoding="utf-8"))
            screen = result.report.parent
            data = json.loads((screen / "run_manifest.json").read_bytes())
            self.assertEqual(data["counts"]["review_ready"], 0)
            delta = data["local_spelling"]
            self.assertEqual((delta["before"], delta["after"], delta["lost"]), (1, 3, 0))
            self.assertEqual(delta["gained_by_term"], {"β-arbutin": 2})
            with (screen / delta["file"]).open(encoding="utf-8-sig", newline="") as f:
                rows = list(csv.DictReader(f))
            self.assertEqual({x["DOI"] for x in rows}, {"10.1234/first", "10.1234/second"})
            self.assertTrue(all(x["补筛序号"] and not x["原词初筛序号"] for x in rows))
            saved = ps.from_folder(result.directory)
            self.assertEqual(saved.local_terms, ("β-arbutin",))
            self.assertEqual(saved.plan(), options.search.plan())
            self.assertEqual(saved.outgoing(), options.search.outgoing())
            replay = ps.run(saved, self.root)
            self.assertEqual((replay.network, replay.retained), (0, 3))
            self.assertEqual(selected_checks.catalog(replay.directory).search.local_terms, saved.local_terms)
            self.assertEqual(len(access_batch.catalog(result.directory).choices), 3)
            seen = ps.spellings(replay.directory)
            with self.assertRaisesRegex(ValueError, "已在本机补筛"):
                seen.select(("β-arbutin",))
            self.assertEqual(seen.supplement(("β-arbutin",)).fresh.terms, ("β-arbutin",))
        self.assertEqual(old, _digest(original.directory))

    def test_cannot_send_a_trial_or_select_an_unobserved_form(self):
        result = self.capture()
        opts = ps.spellings(result.directory)
        before = set(self.root.iterdir())
        with patch.object(ps, "HttpClient", side_effect=AssertionError):
            for invalid in ((), ("arbutin",), ("alpha-arbutin",), ("βarbutin",), ("β-arbutin",) * 2,
                            ("β-arbutin", "other"), ("β-arbutin\nother",), (None,), ("https://example.org",)):
                for remote in (True, False):
                    with self.subTest(invalid=invalid, remote=remote), self.assertRaises(ValueError):
                        opts.select(invalid, new_search=remote)
            trial = opts.select(("β-arbutin",))
            with self.assertRaises(ValueError):
                ps.run(trial, self.root, online=True)
            with self.assertRaises(ValueError):
                ps.run(replace(trial, additions=("arbutin",)), self.root)
            with self.assertRaises(ValueError):
                ps.run(replace(opts.search, local_terms=("arbutin",)), self.root)
            with self.assertRaises(ValueError):
                ps.run(trial, result.directory)
        self.assertEqual(before, set(self.root.iterdir()))

    def test_explicit_supplement_uses_only_selected_phrases_and_original_settings(self):
        original = self.capture(page_size=50, europepmc_open_extra=True)
        opts = ps.spellings(original.directory / "capture")
        fresh = opts.select(("β-arbutin",), new_search=True)
        self.assertEqual(fresh, ps.prepare("β-arbutin", crossref=False, page_size=50,
                                           europepmc_open_extra=True))
        self.assertNotIn("beta-arbutin", fresh.preview())
        self.assertIn("β-arbutin", fresh.preview())
        with self.assertRaises(ValueError):
            ps.run(fresh, self.root)
        self.assertIsNone(fresh.capture)

    def test_supplement_sends_only_new_terms_and_combines_saved_records_even_after_a_trial(self):
        original = self.capture(europepmc_open_extra=True)
        rescreen = ps.run(ps.spellings(original.directory).select(("β-arbutin",)), self.root)
        before = _digest(rescreen.directory)
        opts = ps.spellings(rescreen.directory)
        request = opts.supplement(("β-arbutin",))
        self.assertTrue(request.combine)
        self.assertIn("合并去重", request.preview())
        self.assertNotIn("beta-arbutin", request.preview())
        with patch.object(ps, "HttpClient", side_effect=AssertionError):
            with self.assertRaises(ValueError):
                ps.run(request, self.root)
            for bad in (replace(request, fresh=ps.prepare("arbutin")),
                        replace(request, fresh=replace(request.fresh, page_size=50))):
                with self.assertRaises(ValueError):
                    ps.run(bad, self.root, online=True)
            with self.assertRaises(ValueError):
                ps.run(request, rescreen.directory, online=True)
        extra = [_rows()[1], article("150", "Novel β-arbutin study", doi="10.1234/extra")]
        client = FakeClient(lambda _: page(rows=extra))
        with patch.object(ps, "HttpClient", return_value=client), patch.object(ps, "MIN_INTERVAL", 0):
            result = ps.run(request, self.root, online=True)
        self.assertEqual(client.urls, list(request.fresh.outgoing()))
        self.assertTrue(set(client.urls).isdisjoint(opts.search.routes()))
        self.assertEqual((result.network, result.retained, result.checked), (2, 4, 4))
        self.assertIn("复用 2 份", result.message)
        saved = ps.from_folder(result.directory)
        self.assertEqual(saved.terms, ("beta-arbutin", "β-arbutin"))
        self.assertFalse(saved.local_terms)
        replay = ps.run(saved, self.root)
        self.assertEqual((replay.network, replay.retained), (0, 4))
        self.assertEqual(_digest(rescreen.directory), before)
        self.assertEqual(len(access_batch.catalog(result.directory).choices), 4)

    def test_supplement_never_resends_a_failed_original_url(self):
        from litsearch.net import NetworkError

        def answer(url):
            if "OPEN_ACCESS" in url:
                return NetworkError("unused", category="timeout")
            return page(rows=_rows())

        with patch.object(ps, "HttpClient", return_value=FakeClient(answer)), patch.object(ps, "MIN_INTERVAL", 0):
            original = ps.run(ps.prepare("beta-arbutin", crossref=False, europepmc_open_extra=True),
                              self.root, online=True)
        opts = ps.spellings(original.directory)
        self.assertEqual(len(opts.search.failures), 1)
        request = opts.supplement(("β-arbutin",))
        client = FakeClient()
        with patch.object(ps, "HttpClient", return_value=client), patch.object(ps, "MIN_INTERVAL", 0):
            combined = ps.run(request, self.root, online=True)
        self.assertEqual(client.urls, list(request.fresh.outgoing()))
        self.assertEqual(combined.retryable, 1)
        self.assertEqual(ps.from_folder(combined.directory).failures, opts.search.failures)

    def test_supplement_separate_when_previous_query_at_term_limit(self):
        original = self.capture("beta-arbutin\nx1\nx2\nx3\nx4\nx5")
        request = ps.spellings(original.directory).supplement(("β-arbutin",))
        self.assertFalse(request.combine)
        self.assertIn("单独保存", request.preview())
        client = FakeClient(lambda _: page(rows=[_rows()[1]]))
        with patch.object(ps, "HttpClient", return_value=client):
            extra = ps.run(request, self.root, online=True)
        self.assertEqual(extra.network, 1)
        self.assertEqual(ps.from_folder(extra.directory).terms, ("β-arbutin",))

    def test_form_counts_are_non_additive_and_never_follow_editable_suggestions(self):
        original = self.capture("photonic fiber", [article("120", "Photonic fiber A"),
            article("121", "Photonic fibres and photonic fibers", doi="10.1234/sample")])
        (original.report.parent / "keyword_gaps.csv").write_text("unrelated", encoding="utf-8")
        opts = ps.spellings(original.directory)
        forms = tuple(x.term for x in opts.choices)
        self.assertCountEqual(forms, ["photonic fibres", "photonic fibers"])
        trial = ps.run(opts.select(forms), self.root)
        self.assertEqual(trial.retained, 2)
        data = json.loads((trial.report.parent / "run_manifest.json").read_bytes())
        self.assertEqual(data["local_spelling"]["gained"], 1)
        self.assertEqual(sum(data["local_spelling"]["gained_by_term"].values()), 2)

    def test_held_notices_and_conflicts_are_not_suggested(self):
        topic = keyword_topic(["graph neural network"])
        rows = [Record(title="Graph neural networks in text", relevance_status="out_of_scope")]
        self.assertEqual(local_spellings.options(topic, (), rows)[0].term, "graph neural networks")
        for values in (dict(source_notices=["notice"]), dict(processing_warnings=[IDENTIFIER_CONFLICT]),
                       dict(processing_warnings=[SOURCE_QUARANTINE]), dict(identity_status="retracted"),
                       dict(review_status="excluded")):
            self.assertFalse(local_spellings.options(topic, (), [replace(rows[0], **values)]))
        with self.assertRaises(ValueError):
            local_spellings.expand(keyword_topic(["d-panthenol"]), ("panthenol",))

    def test_local_screen_and_response_hashes_are_checked_before_use(self):
        original = self.capture()
        trial = ps.spellings(original.directory).select(("β-arbutin",))
        result = ps.run(trial, self.root)
        index = result.report.parent / "run_manifest.json"
        original_index = index.read_bytes()
        for key in ("terms", "topic_hash", "source"):
            data = json.loads(original_index)
            with self.subTest(key=key):
                if key == "terms":
                    data["local_spelling"]["added_terms"] = ["arbutin"]
                elif key == "source":
                    data["input"]["sha256"] = "0" * 64
                else:
                    data["topic_hash"] = "0" * 64
                index.write_text(json.dumps(data), encoding="utf-8")
                with self.assertRaises(ValueError):
                    ps.from_folder(result.directory)
        (original.directory / "capture/response_0001.json").write_text("{}", encoding="utf-8")
        with self.assertRaises(ValueError):
            ps.run(trial, self.root)


if __name__ == "__main__":
    unittest.main()
