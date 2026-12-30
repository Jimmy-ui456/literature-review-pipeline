"""A saved first page may be reused only with its original terms and filters."""
from __future__ import annotations

import hashlib
import json
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from litsearch import discovery, public_search as ps
from litsearch.net import NetworkError
from scripts.run_synthetic_demo import network_blocked
from tests import enter_context
from tests.test_discovery import FakeClient, article, page, crossref_article, crossref_page
from tests.test_doaj_keyword import entry, result as doaj
from tests.test_openalex_keyword import batch as alex
from tests.test_openaire_keyword import item, result as graph


def read(path):
    return json.loads(path.read_bytes())


def digest(folder):
    return {f.relative_to(folder): hashlib.sha256(f.read_bytes()).digest()
            for f in folder.rglob("*") if f.is_file()}


def api(url):
    if "doaj.org/" in url:
        return doaj([entry()], term="robotics" if "robotics" in url else "machine learning")
    if "openaire.eu/" in url:
        return graph([item()])
    if "openalex.org/" in url:
        return alex()
    if "crossref.org/" in url:
        return crossref_page([dict(crossref_article("cat", "Machine learning today"), type="journal-article")])
    return page(rows=[article("114", "Machine learning records", doi="10.1234/original")])


class AdditionalSourceTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.parent = Path(tmp.name)
        enter_context(self, network_blocked())

    def send(self, query, answer=api):
        client = FakeClient(answer)
        with patch.object(ps, "HttpClient", return_value=client), patch.object(ps, "MIN_INTERVAL", 0):
            result = ps.run(query, self.parent, online=True)
        return result, client.urls

    def test_interleaved_sources_reuse_old_responses_and_compare(self):
        original, old = self.send(ps.prepare("Machine learning\nRobotics", journal_only=True))
        before = digest(original.directory)
        choices = ps.extra_sources(original.report.parent)
        selection = choices.select(("openalex", "openaire", "europepmc_open"))
        preview = selection.preview()
        self.assertIn("最多发送 6 次请求", preview)
        self.assertNotIn("Crossref", preview)
        self.assertNotIn("api.crossref.org", preview)
        self.assertIn("补查开放全文", preview)
        self.assertTrue(selection.combined.journal_only)
        finished, sent = self.send(selection)
        self.assertEqual(sent, list(selection.outgoing()))
        self.assertFalse(set(sent).intersection(old))
        self.assertEqual((finished.total, finished.checked, finished.network), (10, 10, 6))
        self.assertEqual(digest(original.directory), before)
        self.assertTrue((finished.report.parent / "source_changes.csv").is_file())
        self.assertIn('href="source_changes.csv"', finished.report.read_text(encoding="utf-8"))
        manifest = read(finished.report.parent / "run_manifest.json")
        delta = manifest["source_changes"]
        self.assertEqual(delta["previous_sources"], ["europepmc", "crossref"])
        self.assertEqual((delta["previous"], delta["current"], delta["counts"]["仅第二轮"]), (2, 4, 2))
        self.assertEqual(manifest["counts"]["review_ready"], 0)
        self.assertFalse(ps.from_folder(finished.directory).outgoing())
        last = ps.extra_sources(finished.directory)
        self.assertEqual(set(last.available), {"doaj", "dblp", "crossref_publishers"})
        final, more = self.send(last.select(("doaj",)))
        self.assertEqual((final.total, final.checked, final.network), (12, 12, 2))
        self.assertEqual(len(set(old + sent + more)), 12)
        self.assertTrue(all("doaj.org/" in url for url in more))
        self.assertEqual(set(ps.extra_sources(final.directory).available), {"dblp", "crossref_publishers"})
        replay = ps.run(ps.from_folder(finished.directory), self.parent)
        self.assertEqual((replay.retained, replay.network), (4, 0))

    def test_open_extra_can_be_added_without_resending_a_single_source(self):
        initial, urls = self.send(ps.prepare("machine learning", crossref=False))
        choices = ps.extra_sources(initial.directory)
        addition = choices.select(("europepmc_open",))
        self.assertEqual(len(addition.outgoing()), 1)
        output, calls = self.send(addition)
        self.assertEqual(len(calls), 1)
        self.assertNotEqual(urls, calls)
        self.assertIn("OPEN_ACCESS", calls[0])
        self.assertEqual(output.retained, 1)
        other = ps.extra_sources(output.directory).select(("crossref",), journal_only=True)
        self.assertIn("仅期刊", other.preview())
        _, added = self.send(other)
        self.assertEqual(len(added), 1)
        self.assertIn("journal-article", added[0])

    def test_unchanged_failed_request_only_retries_on_separate_confirmation(self):
        initial, old = self.send(ps.prepare("machine learning", crossref=False),
                                 lambda _: NetworkError("temporarily unavailable", status=503))
        expanded, sent = self.send(ps.extra_sources(initial.directory).select(("openaire",)))
        self.assertEqual((expanded.network, expanded.checked, expanded.retryable), (1, 1, 1))
        self.assertNotIn(old[0], sent)
        retry = ps.from_folder(expanded.directory)
        self.assertEqual(list(retry.outgoing()), old)
        complete, sent = self.send(retry)
        self.assertEqual(sent, old)
        self.assertEqual(complete.retained, 2)

    def test_conflict_moves_prior_candidate_to_separate_review(self):
        original, _ = self.send(ps.prepare("machine learning", crossref=False),
                                lambda _: page(rows=[article("1001", item()["mainTitle"], doi="10.1234/lab1")]))
        self.assertEqual(original.retained, 1)
        addition = ps.extra_sources(original.directory).select(("openaire",))
        clash = dict(item(), mainTitle="Machine learning study 2")
        new, _ = self.send(addition, lambda _: graph([clash]))
        self.assertEqual(new.retained, 0)
        report = read(new.report.parent / "run_manifest.json")["source_changes"]
        self.assertEqual(report["counts"]["仅第一轮"], 1)
        self.assertEqual(read(original.report.parent / "literature_records.json")[0]["doi"], "10.1234/lab1")

    def test_only_previous_public_terms_sent_after_local_comparison(self):
        original, _ = self.send(ps.prepare("beta-arbutin", crossref=False), lambda _: page(rows=[
            article("123", "Beta-arbutin assay", doi="10.1234/original"),
            article("124", "β-arbutin test", doi="10.1234/alt")]))
        prior = ps.run(ps.spellings(original.directory).select(("β-arbutin",)), self.parent)
        query = ps.extra_sources(prior.directory).select(("openalex",))
        self.assertNotIn("β-arbutin", query.preview())
        result, sent = self.send(query, lambda _: alex([]))
        self.assertIn("beta-arbutin", sent[0])
        self.assertNotIn("%CE%B2", sent[0])
        self.assertEqual(ps.from_folder(result.directory).local_terms, ("β-arbutin",))
        self.assertEqual(result.retained, 2)
        (prior.report.parent / "spelling_changes.csv").unlink()
        with self.assertRaises(ValueError):
            ps.from_folder(prior.directory)

    def test_reject_filter_term_and_snapshot_drift_before_any_request(self):
        initial, _ = self.send(ps.prepare("machine learning", europepmc=False))
        choices = ps.extra_sources(initial.directory)
        for invalid in ((), ("crossref",), ("openalex", "openalex"), ("custom",), ("europepmc_open",)):
            with self.assertRaises(ValueError):
                choices.select(invalid)
        selection = choices.select(("openaire",))
        existing = set(self.parent.iterdir())
        with patch.object(ps, "HttpClient", side_effect=AssertionError):
            with self.assertRaises(ValueError):
                ps.run(selection, self.parent)
            with self.assertRaises(ValueError):
                ps.run(selection, initial.directory, online=True)
            for values in (dict(terms=("different",)), dict(journal_only=True),
                           dict(page_size=50), dict(local_terms=("other",))):
                forged = replace(selection, combined=replace(selection.combined, **values))
                with self.assertRaises(ValueError):
                    ps.run(forged, self.parent, online=True)
            (initial.directory / "capture/response_0001.json").write_bytes(b"{}")
            with self.assertRaises(ValueError):
                ps.run(selection, self.parent, online=True)
        self.assertEqual(existing, set(self.parent.iterdir()))

    def test_mixed_terms_sources_and_later_pages_are_not_appended(self):
        prior = ps.prepare("machine learning", crossref=False, openalex=True, europepmc=False)
        altered = ps.prepare("machine learning\nvision", crossref=False, openalex=True, europepmc=True)
        with self.assertRaises(ValueError):
            discovery._supplement_routes(prior.plan(), altered.plan())
        from tests.test_openalex_keyword import item as work
        first, _ = self.send(prior, lambda _: alex([work(i) for i in range(1, 21)], total=21))
        more, _ = self.send(ps.next_page(first.directory), lambda _: alex([work(21)], n=2, total=21))
        with self.assertRaises(ValueError):
            ps.extra_sources(more.directory)
