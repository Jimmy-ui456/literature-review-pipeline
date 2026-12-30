"""Crossref publication leads stay separate from unfiltered keyword results."""
from __future__ import annotations

import copy
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from litsearch import access_batch, discovery, public_search as ps, search_collection
from litsearch.query_coverage import QueryCoverage
from litsearch.net import NetworkError
from scripts.run_synthetic_demo import network_blocked
from tests import enter_context
from tests.test_discovery import FakeClient, crossref_page
from tests.test_source_expansion import digest, read


def query(**kw):
    return ps.prepare("machine learning", europepmc=False, crossref_publisher_extra=True, **kw)


def answer(url, *, count=2):
    params = parse_qs(urlsplit(url).query)
    term = params["query"][0]
    if not params.get("filter", [""])[0].startswith("prefix:"):
        return crossref_page([{"DOI": "10.1111/abc", "title": [term + " in practice"], "type": "journal-article"}])
    rows = [{"DOI": f"10.1371/journal.pone.{3000000+i}", "title": [f"{term} paper {i}"],
             "type": "journal-article", "prefix": "10.1371"} for i in range(min(int(params["rows"][0]), count))]
    page = crossref_page(rows, count=count, query=term)
    page["message"]["query"]["start-index"] = 0
    return page


class PublisherExtraTests(unittest.TestCase):
    def setUp(self):
        self.parent = Path(enter_context(self, tempfile.TemporaryDirectory()))
        enter_context(self, network_blocked())

    def send(self, search, response=answer):
        api = FakeClient(response)
        with patch.object(ps, "HttpClient", return_value=api), patch.object(ps, "MIN_INTERVAL", 0):
            result = ps.run(search, self.parent, online=True)
        self.assertEqual(api.urls, list(search.outgoing()))
        return result

    def test_first_round_remains_first_budget_and_filter_sealed(self):
        terms = "neural network\nmachine learning"
        previous = ps.prepare(terms, europepmc_open_extra=True)
        self.assertNotIn("crossref_publisher_extra", previous.plan())
        it = ps.prepare(terms, europepmc_open_extra=True, crossref_publisher_extra=True)
        urls = list(it.outgoing())
        self.assertEqual(urls[:-2], list(previous.outgoing()))
        self.assertEqual((len(urls), it.plan()["budgets"]["records"]), (8, 160))
        self.assertIn("补查出版平台", it.preview())
        self.assertIn("ACL", it.preview())
        for term, url in zip(it.terms, urls[-2:], strict=True):
            params = parse_qs(urlsplit(url).query)
            self.assertEqual(params["query"], [term])
            self.assertEqual(set(params["filter"][0].split(",")),
                             {"prefix:" + prefix for prefix in discovery.PUBLISHER_PREFIXES})
        plan = it.plan()
        plan["crossref_publisher_extra"].append("10.5678")
        with self.assertRaises(ValueError):
            discovery.validate_plan(plan)
        for bad in (True, 1, "yes"):
            with self.assertRaises(ValueError):
                ps.prepare("test", crossref=False, crossref_publisher_extra=bad)
        with self.assertRaises(ValueError):
            query(crossref=False)
        limited = query(journal_only=True)
        self.assertNotIn("ACL", limited.preview())
        self.assertNotIn("10.18653", str(limited.outgoing()))
        self.assertTrue(all("type%3Ajournal-article" in url for url in limited.outgoing()))

    def test_combined_runs_separate_repeated_queries_without_double_counting(self):
        first = self.send(ps.prepare("machine learning", europepmc=False))
        second = self.send(query())
        folders = (first.directory, second.directory)
        result = search_collection.run(folders, self.parent)
        manifest = read(result.report.parent / "run_manifest.json")
        coverage = manifest["query_coverage"]
        self.assertEqual((result.network, result.retained, coverage["unconfirmed_routes"]), (0, 3, 0))
        routes = coverage["routes"]
        self.assertEqual([r["batch"] for r in routes], [1, 2, 2])
        self.assertEqual([r["checked"] for r in routes], [1, 1, 2])
        self.assertEqual([r["exclusive"] for r in routes], [0, 0, 2])
        self.assertEqual(routes[0]["candidate_numbers"], routes[1]["candidate_numbers"])
        self.assertEqual(len({n for r in routes for n in r["candidate_numbers"]}), 3)
        for path in (result.report, result.report.parent / "query_coverage.csv"):
            doc = path.read_text(encoding="utf8")
            for batch in (1, 2):
                self.assertIn(f"第 {batch} 批", doc)
        single = read(first.report.parent / "run_manifest.json")["query_coverage"]["routes"][0]
        self.assertNotIn("batch", single)

        # A broken association must not borrow the other batch's coverage.
        saved = search_collection.load([str(p) for p in folders]).provenance
        for invalid in (True, 0, 1.0, 3, "1", [], None):
            damaged = copy.deepcopy(saved)
            damaged["input_metadata"]["coverage"][0]["batch"] = invalid
            audit = QueryCoverage.from_provenance(damaged)
            self.assertEqual([v[0] == "unknown" for v in audit.statuses.values()], [True, False, False])

    def test_add_without_resending_overview_and_replay(self):
        old = self.send(ps.prepare("machine learning", europepmc=False))
        snapshot = digest(old.directory)
        extra = ps.extra_sources(old.directory).select(("crossref_publishers",))
        self.assertEqual(len(extra.outgoing()), 1)
        added = self.send(extra)
        self.assertEqual((added.network, added.checked, added.retained), (1, 2, 3))
        self.assertEqual(snapshot, digest(old.directory))
        manifest = read(added.report.parent / "run_manifest.json")
        routes = manifest["query_coverage"]["routes"]
        self.assertEqual([r["retained"] for r in routes], [1, 2])
        self.assertNotIn("publisher_extra", routes[0])
        self.assertTrue(routes[1]["publisher_extra"])
        self.assertEqual(routes[1]["exclusive"], 2)
        self.assertEqual(manifest["counts"]["review_ready"], 0)
        self.assertIn("补查出版平台", added.report.read_text(encoding="utf8"))
        self.assertIn("补查出版平台", (added.report.parent / "query_coverage.csv").read_text(encoding="utf8"))
        saved = ps.from_folder(added.directory)
        self.assertTrue(saved.crossref_publisher_extra)
        self.assertNotIn("crossref_publishers", ps.extra_sources(added.directory).available)
        replay = ps.run(saved, self.parent)
        self.assertEqual((replay.network, replay.retained), (0, 3))
        cat = access_batch.catalog(added.directory)
        selected = cat.select(cat.suggest(2, prefer_open=True))
        self.assertTrue(all(c.doi.startswith("10.1371/") for c in selected.choices))

    def test_legacy_doi_keeps_its_number_and_never_inherits_a_publisher_file_url(self):
        def legacy(url, **overwrite):
            response = answer(url)
            if "prefix%3A" in url:
                old = response["message"]["items"][-1]
                old.update(DOI="10.3181/example", prefix="10.3389", member="1965",
                           publisher="Frontiers Media SA", source="Crossref",
                           URL="https://doi.org/10.3181/example")
                old.update(overwrite)
            return response

        search = query(journal_only=True)
        result = self.send(search, legacy)
        self.assertEqual((result.checked, result.retained), (2, 3))
        found = {c.doi: c for c in access_batch.catalog(result.directory).choices}
        self.assertEqual(found["10.3181/example"].reading_hint(True).label, "")
        self.assertNotIn("10.3389/example", found)
        route = read(result.report.parent / "run_manifest.json")["query_coverage"]["routes"][-1]
        self.assertEqual(route["different_doi_prefix"], 1)
        self.assertIn("原 DOI", (result.report.parent / "query_coverage.csv").read_text(encoding="utf8"))
        replay = ps.run(ps.from_folder(result.directory), self.parent)
        self.assertEqual((replay.network, replay.retained), (0, 3))
        for change in (dict(prefix="10.1111"), dict(prefix=[]), dict(member="340"), dict(member=True),
                       dict(publisher=""), dict(source=""), dict(URL="https://doi.org/10.3181/other"),
                       dict(URL="https://doi.org/10.3181/example?next=elsewhere"),
                       dict(DOI="10.1371/journal.pone.123", URL="https://doi.org/10.1371/journal.pone.123")):
            with self.subTest(change=change):
                rejected = self.send(search, lambda url: legacy(url, **change))
                self.assertEqual((rejected.checked, rejected.retained), (1, 1))

    def test_failed_and_wrong_prefix_never_mix_into_other_route(self):
        for field, value in (("DOI", "10.1000/wrong"), ("prefix", "10.8888"), ("prefix", None),
                             ("type", "proceedings-article"), ("query", None), ("query", {}),
                             ("query", {"search-terms": "another", "start-index": 0}),
                             ("query", {"search-terms": "machine learning", "start-index": False})):
            def bad(url):
                response = answer(url)
                if "prefix%3A" in url:
                    if field == "query":
                        response["message"]["query"] = value
                    else:
                        response["message"]["items"][-1][field] = value
                return response

            with self.subTest(field=field, value=value):
                result = self.send(query(journal_only=True), bad)
                self.assertEqual((result.checked, result.retained), (1, 1))
                self.assertFalse(ps.from_folder(result.directory).outgoing())
                self.assertEqual(len(access_batch.catalog(result.directory).choices), 1)

    def test_pagination_continues_the_filtered_route_only(self):
        def full(url):
            return answer(url, count=23)
        initial = self.send(query(), full)
        more = ps.next_page(initial.directory)
        url, = more.outgoing()
        self.assertIn("prefix%3A", url)
        self.assertIn("rows=40&offset=0", url)
        self.assertIn("补查出版平台", more.preview())
        final = self.send(more, full)
        self.assertEqual((final.network, final.checked, final.retained), (1, 2, 24))
        self.assertEqual(ps.run(ps.from_folder(final.directory), self.parent).retained, 24)

    def test_retry_is_explicit_and_bound_to_the_filtered_url(self):
        first = self.send(query(), lambda url: NetworkError("temporary", status=503)
                          if "prefix%3A" in url else answer(url))
        retry = ps.from_folder(first.directory)
        self.assertEqual(len(retry.outgoing()), 1)
        self.assertIn("出版平台", retry.preview())
        self.assertEqual(self.send(retry).retained, 3)

    def test_shared_doi_is_counted_once_and_not_exclusive(self):
        def shared(url):
            prepared = answer(next(reversed(query().outgoing())))
            if "prefix%3A" in url:
                return prepared
            return crossref_page([copy.deepcopy(prepared["message"]["items"][0])])
        result = self.send(query(), shared)
        manifest = read(result.report.parent / "run_manifest.json")
        routes = manifest["query_coverage"]["routes"]
        self.assertEqual(result.retained, 2)
        self.assertEqual(routes[-1]["exclusive"], 1)
        self.assertEqual([r["matched"] for r in routes], [1, 2])
