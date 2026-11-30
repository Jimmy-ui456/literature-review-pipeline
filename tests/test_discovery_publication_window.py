"""Offline checks for dated keyword requests, source recovery and audit fields."""
import json
from pathlib import Path
import tempfile
import unittest
from urllib.parse import parse_qs, urlsplit

from litsearch.discovery import Budgets, build_plan, execute
from litsearch.discovery_window import PublicationWindow, summarize_dates
from litsearch.net import NetworkError
from litsearch.topics import load_topic
from tests.test_discovery import FakeClient, article, crossref_page, page


class PublicationWindowTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.window = PublicationWindow("2024-11-30", "2026-11-30")

    def plan(self, sources=None, seeds=None):
        return build_plan(load_topic("lysine"), ["retry target"], seeds or [], Budgets(page_size=5),
                          sources=sources, publication_window=self.window)

    def test_filters_keyword_routes_and_keeps_doi_lookup_and_replay(self):
        def respond(url):
            parts = urlsplit(url)
            if "api.crossref.org" == parts.hostname:
                return crossref_page() if parts.query else {"message": {"DOI": "10.1234/example", "reference": []}}
            return page()

        plan = self.plan(sources=["europepmc", "crossref"], seeds=[{"doi": "10.1234/example"}])
        fake = FakeClient(respond)
        current = execute(plan, self.root / "online", online=True, client=fake)
        requests = [parse_qs(urlsplit(url).query) for url in fake.urls]
        seed = [params["query"][0] for params in requests if params.get("query", [""])[0].startswith("DOI:")]
        self.assertEqual(seed, ['DOI:"10.1234/example"'])
        self.assertTrue(any(params.get("query", [""])[0].endswith("FIRST_PDATE:[2024-11-30 TO 2026-11-30]")
                            for params in requests))
        self.assertTrue(any(params.get("filter") == ["from-pub-date:2024-11-30,until-pub-date:2026-11-30"]
                            for params in requests))
        self.assertEqual(execute(plan, self.root / "replay", replay_dir=self.root / "online"), current)

    def test_clues_distinguish_day_boundaries_conflicts_and_missing_dates(self):
        payloads = [
            {"firstPublicationDate": "2024-11-30"},
            {"published-online": {"date-parts": [[2026, 11, 30]]}, "issued": {"date-parts": [[2027, 1, 4]]}},
            {"pubYear": "2026", "published": {"date-parts": [[2026, 2]]}},
            {"published-online": {"date-parts": [[2026, 2, 30]]}},
            {"firstPublicationDate": "2024-11-29"},
        ]
        candidates = [{"observations": [{"payload": entry}]} for entry in payloads]
        self.assertEqual(summarize_dates(candidates, self.window), {
            "window_day_clue": 1, "conflicting_window_clues": 1, "coarse_date_only": 1,
            "missing_date": 1, "outside_day_clue": 1,
        })
        for bounds in [("2024-11-30", "2024-11-29"), ("2024-11", "2026-01-01"), ("2024-02-30", "2025-12-01")]:
            with self.assertRaises(ValueError):
                PublicationWindow(*bounds)

    def test_preflight_pauses_failed_source_without_stopping_other_source(self):
        def respond(url):
            params = parse_qs(urlsplit(url).query)
            if urlsplit(url).hostname == "api.crossref.org":
                return crossref_page()
            if params.get("resultType") == ["idlist"]:
                return page()
            return NetworkError("connection timed out")

        plan = self.plan(sources=["europepmc", "crossref"])
        fake = FakeClient(respond)
        result = execute(plan, self.root / "guarded", online=True, client=fake, preflight=True)
        self.assertEqual(result["transport"]["preflight"], {"europepmc": ["ok"], "crossref": ["ok"]})
        self.assertEqual(len([url for url in fake.urls if "resultType=core" in url]), 2)
        self.assertGreater(result["transport"]["paused_requests"], 0)
        self.assertTrue(any(row["reason"] == "source_paused" for row in result["coverage"]))
        self.assertTrue(any(row["route"]["provider"] == "crossref" and row["pages_validated"]
                            for row in result["coverage"]))

    def test_retry_reuses_good_snapshots_and_requests_invalid_page(self):
        def target(url):
            return parse_qs(urlsplit(url).query)["query"][0].startswith('(TITLE_ABS:"retry target") AND')

        first = FakeClient(lambda url: page(rows=[article("4")], count=0) if target(url) else page())
        plan = self.plan()
        previous = self.root / "partial"
        partial = execute(plan, previous, online=True, client=first)
        self.assertEqual(partial["status"], "partial")
        second = FakeClient(lambda _: page())
        new = execute(plan, self.root / "recovered", online=True, client=second, retry_dir=previous)
        self.assertEqual(new["status"], "bounded_retrieval_finished")
        self.assertEqual(new["transport"]["network_attempts"], 1)
        self.assertEqual(len(second.urls), 1)
        self.assertTrue(target(second.urls[0]))
        self.assertGreater(new["transport"]["reused_responses"], 0)
        response_index = json.loads((self.root / "recovered" / "responses.json").read_text(encoding="utf-8"))
        self.assertEqual(sum(row.get("response_source") == "prior_snapshot" for row in response_index),
                         new["transport"]["reused_responses"])
