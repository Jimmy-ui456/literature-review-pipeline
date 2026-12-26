"""Regression checks for contributions by query, separate from words in retained text."""
from __future__ import annotations

import csv
import json
import tempfile
import unittest
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from litsearch import cli, discovery
from litsearch.models import Record
from litsearch.query_coverage import QueryCoverage, _Key
from litsearch.topics import keyword_topic
from scripts.run_synthetic_demo import network_blocked
from tests.test_discovery import FakeClient, article, crossref_article, crossref_page, page


class QueryContributionTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)

    def _report(self, terms, handler, *, budgets=None, sources=None, change=None):
        plan = discovery.build_plan(keyword_topic(terms), [], [], budgets or discovery.Budgets(), sources=sources)
        src, dest = self.root / "capture", self.root / "review"
        with network_blocked():
            report = discovery.execute(plan, src, online=True, client=FakeClient(handler))
            if change:
                change(report)
                (src / "discovery.json").write_text(json.dumps(report), encoding="utf-8")
            self.assertEqual(cli.main(["--from-discovery", str(src), "--out-dir", str(dest),
                                       "--skip-pdf-extraction"]), 0)
        self.assertEqual(json.loads((dest / "review_ready.json").read_bytes()), [])
        self.assertEqual(json.loads((dest / "run_manifest.json").read_bytes())["counts"]["review_ready"], 0)
        return (json.loads((dest / "run_manifest.json").read_bytes()),
                (dest / "review_overview.html").read_text(encoding="utf-8"))

    def test_same_term_in_two_sources_counts_once_and_other_term_hits_do_not_inflate_it(self):
        def handler(url):
            first = "fiber" in parse_qs(urlsplit(url).query)["query"][0]
            if "crossref.org" in url:
                if first:
                    return crossref_page([dict(crossref_article("double", "Fiber and waveguide material"),
                                                type="journal-article")])
                return crossref_page([dict(crossref_article("both", "Fiber A"), type="journal-article"),
                                      dict(crossref_article("only", "Fiber B"), type="book-chapter")])
            if not first:
                return page()
            return page(rows=[article("24", "Fiber and waveguide material", doi="10.1234/double",
                                      pubTypeList={"pubType": ["Journal Article"]}),
                              article("25", "Fiber A", doi="10.1234/both"),
                              article("26", "Other synthetic record")])

        manifest, doc = self._report(["fiber", "waveguide"], handler, sources=["europepmc", "crossref"])
        self.assertEqual(manifest["counts"]["retained"], 3)
        self.assertEqual([row["only"] for row in manifest["keyword_counts"]["by_term"]], [2, 0])
        info = manifest["query_coverage"]
        self.assertEqual([row["retained"] for row in info["routes"]], [2, 1, 0, 2])
        group = info["contributions"]
        self.assertTrue(group["comparable"])
        self.assertEqual(group["by_term"], [
            {"term": "fiber", "retained": 2, "exclusive": 1, "exclusive_journals": 1, "exclusive_matching": 1},
            {"term": "waveguide", "retained": 2, "exclusive": 1, "exclusive_journals": 0, "exclusive_matching": 0},
        ])
        with (self.root / "review" / "query_unique.csv").open(encoding="utf-8-sig", newline="") as f:
            by_doi = {row["DOI"]: row for row in csv.DictReader(f)}
        self.assertEqual(set(by_doi), {"10.1234/double", "10.1234/only"})
        self.assertEqual(by_doi["10.1234/double"]["来源"], "Europe PMC | Crossref")
        self.assertEqual(by_doi["10.1234/only"]["题名或摘要含此词"], "否")
        self.assertEqual(by_doi["10.1234/only"]["仅靠此词检得"], "waveguide")
        self.assertIn('href="query_unique.csv"', doc)
        self.assertIn("其中期刊", doc)
        self.assertIn("仅靠此词", doc)

    def test_failed_route_blocks_comparison_and_zero_is_not_failure(self):
        def handler(url):
            if "bad" in url:
                return OSError("unavailable")
            if "empty" in url:
                return page()
            return page(rows=[article("320", "Fiber A")])

        info, doc = self._report(["fiber", "empty", "bad"], handler)
        self._assert_incomplete(info, doc)
        self.assertEqual([r["status"] for r in info["query_coverage"]["routes"]],
                         ["api_reported_end", "zero_hit", "failed"])
        self.assertIn("返回零条", doc)
        self.assertIn("查询失败", doc)

    def _assert_incomplete(self, info, doc):
        self.assertEqual(info["query_coverage"]["contributions"], {"comparable": False})
        self.assertIn("暂不比较", doc)
        self.assertNotIn("query_unique.csv", doc)
        self.assertFalse((self.root / "review" / "query_unique.csv").exists())

    def test_unattempted_route_and_clipped_response_block_comparison(self):
        info, doc = self._report(["fiber", "glass"], lambda _: page(
            rows=[article("41", "Fiber A"), article("42", "Fiber B")]),
            budgets=discovery.Budgets(records=1))
        self._assert_incomplete(info, doc)

    def test_missing_coverage_does_not_become_exclusivity(self):
        info, doc = self._report(["fiber", "glass"], lambda _: page(rows=[article("41", "Fiber A")]),
                                 change=lambda report: report.pop("coverage"))
        self._assert_incomplete(info, doc)

    def test_equal_bounded_samples_include_journal_subset_and_escaped_terms(self):
        def handler(url):
            return page(rows=[article("84", "Fiber result")] if "fiber" in url else
                        [article("88", "Synthetic unrelated")], count=42)

        info, doc = self._report(["fiber", "<i> & material"], handler,
                                 budgets=discovery.Budgets(requests=2, pages=2, page_size=1))
        group = info["query_coverage"]["contributions"]
        self.assertTrue(group["comparable"])
        self.assertEqual([r["exclusive"] for r in group["by_term"]], [1, 0])
        self.assertIn("仅统计本批", doc)
        self.assertIn("&lt;i&gt; &amp; material", doc)
        self.assertNotIn("<i> & material", doc)
        self.assertNotIn("Fiber result", doc)

    def test_seed_or_citation_link_disqualifies_exclusivity(self):
        first, other = _Key("crossref", "fiber"), _Key("crossref", "other")
        row = Record("Fiber A", source_ids=["first", "citation"])
        coverage = QueryCoverage(
            stats={first: {**discovery._empty_term_matches("fiber"), "checked": 1, "either": 1, "title": 1},
                   other: discovery._empty_term_matches("other")},
            statuses={first: ("api_reported_end", 1), other: ("zero_hit", 0)},
            links={"first": first, "citation": None}, recovery={})
        info = coverage.write(self.root, [row], [row])
        first_term = info["contributions"]["by_term"][0]
        self.assertEqual((first_term["retained"], first_term["exclusive"]), (1, 0))
        self.assertNotIn("exclusive_file", info["contributions"])
        self.assertFalse((self.root / "query_unique.csv").exists())

    def test_single_keyword_does_not_claim_incremental_benefit(self):
        info, doc = self._report(["fiber"], lambda _: page(rows=[article("33", "Fiber B")]))
        self.assertNotIn("contributions", info["query_coverage"])
        self.assertNotIn("query_unique.csv", doc)
        self.assertIn("Europe PMC", doc)
