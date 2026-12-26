"""A third public keyword provider must preserve discovery and review safeguards."""
from __future__ import annotations

import copy
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from litsearch import access_batch, discovery, openalex_keyword as ax, public_search as search
from litsearch.discovery_bridge import convert_discovery
from litsearch.net import NetworkError
from litsearch.topics import keyword_topic, load_topic
from scripts.run_synthetic_demo import network_blocked
from tests.test_discovery import FakeClient, article, crossref_article, crossref_page, page


def item(i=1):
    work = f"https://openalex.org/W{100+i}"
    doi = f"https://doi.org/10.1111/alex{i}"
    return dict(id=work, doi=doi, ids={"openalex": work, "doi": doi},
                title=f"Machine learning study {i}", type="article", publication_year=2024,
                is_retracted=False, open_access={"is_oa": True}, locations=[],
                primary_location={"source": {"display_name": "Test journal"}},
                authorships=[{"author": {"display_name": "Demo Author"}}],
                abstract_inverted_index={"learning": [1, 3], "machine": [0, 2]})


def batch(rows=None, n=1, total=None, size=20):
    rows = [item()] if rows is None else rows
    return {"meta": {"count": len(rows) if total is None else total, "page": n, "per_page": size},
            "results": rows, "group_by": []}


def read(path):
    return json.loads(path.read_bytes())


class OpenAlexSearchTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.parent = Path(temp.name)
        self.query = search.prepare("Machine learning", europepmc=False, crossref=False, openalex=True)

    def run_with(self, query, handler):
        fake = FakeClient(handler)
        with network_blocked(), patch.object(search, "HttpClient", return_value=fake) as client, \
                patch.object(search, "MIN_INTERVAL", 0):
            result = search.run(query, self.parent, online=True)
        client.assert_called_once_with(email="", retries=0, allow_redirects=False)
        return result, fake.urls

    def test_literal_scoped_opt_in_and_protocol_are_bound(self):
        default = search.prepare("machine learning")
        self.assertNotIn("openalex", default.sources)
        self.assertNotIn("openalex", default.preview())
        self.assertIn("api.openalex.org", self.query.preview())
        url, = self.query.outgoing()
        params = parse_qs(urlsplit(url).query)
        self.assertEqual(set(params), {"search.title_and_abstract", "page", "per_page", "filter", "select"})
        self.assertEqual(params["search.title_and_abstract"], ['"machine learning"'])
        self.assertIn("open_access.is_oa:true", params["filter"][0])
        self.assertNotIn("api_key", url)
        for field in ("openalex_filter", "openalex_fields", "openalex_queries"):
            plan = copy.deepcopy(self.query.plan())
            plan[field] = "other"
            with self.assertRaises(ValueError):
                discovery.validate_plan(plan)
        for bad in (None, 1, "true"):
            with self.assertRaises(ValueError):
                search.prepare("test", openalex=bad)
        with self.assertRaises(ValueError):
            discovery.build_plan(load_topic("pantothenate"), [], [], discovery.Budgets(), sources=["openalex"])
        with self.assertRaises(ValueError):
            discovery.build_plan(keyword_topic(["test"]), [], [], discovery.Budgets(page_size=200),
                                 sources=["openalex"])

    def test_import_only_compact_unverified_metadata_and_no_claims(self):
        work = item()
        work.update(review_status="approved", identity_status="verified", pdf_file="other.pdf", evidence=[{}])
        work["ids"]["pmid"] = "https://pubmed.ncbi.nlm.nih.gov/123"
        work["locations"] = [{"id": "pmh:oai:pubmedcentral.nih.gov:100", "pdf_url": "https://invalid.local/"}]
        result, sent = self.run_with(self.query, lambda _: batch([work]))
        self.assertEqual(sent, list(self.query.outgoing()))
        self.assertEqual((result.checked, result.retained), (1, 1))
        folder = result.report.parent
        entry, = read(folder / "literature_records.json")
        self.assertEqual((entry["pmid"], entry["pmcid"]), ("123", "PMC100"))
        self.assertEqual(entry["abstract"], "machine learning machine learning")
        self.assertEqual(entry["journal"], "Test journal")
        self.assertEqual((entry["pdf_urls"], entry["pdf_file"]), ([], ""))
        self.assertTrue(entry["evidence"])
        for excerpt in entry["evidence"]:
            self.assertEqual(excerpt["source_kind"], "unverified_abstract")
            self.assertFalse(excerpt["eligible"])
            self.assertIn(excerpt["quote"], entry["abstract"])
        self.assertNotEqual(entry["identity_status"], "verified")
        self.assertEqual(entry["review_status"], "pending")
        self.assertIn(work["id"], entry["source_ids"])
        self.assertIn("OpenAlex", result.report.read_text(encoding="utf-8"))
        manifest = read(folder / "run_manifest.json")
        self.assertEqual(manifest["queries"], {"openalex": ["machine learning"]})
        route, = manifest["query_coverage"]["routes"]
        self.assertEqual((route["matched"], route["exclusive"], route["candidate_numbers"]), (1, 1, [1]))
        self.assertEqual(access_batch.catalog(folder).suggest(), (1,))
        with network_blocked():
            replay = search.run(search.from_folder(result.directory), self.parent)
            self.assertEqual(replay.network, 0)
            self.assertEqual(replay.retained, result.retained)
            with self.assertRaises(ValueError):
                search.next_page(result.directory)

    def test_multi_provider_dedup_keeps_rank_and_file_access_separate(self):
        query = search.prepare("machine learning", openalex=True, europepmc_open_extra=True)
        def handler(url):
            if "api.openalex.org" in url:
                return batch([item(), item(2)])
            if "api.crossref.org" in url:
                return crossref_page([crossref_article("cr", "Machine learning CR study")])
            return page(rows=[article("117", item()["title"], doi="10.1111/alex1")])

        result, sent = self.run_with(query, handler)
        self.assertEqual(sent, list(query.outgoing()))
        self.assertEqual((result.checked, result.retained), (4, 3))
        manifest = read(result.report.parent / "run_manifest.json")
        plan = query.plan()
        self.assertEqual(manifest["queries"], {"openalex": plan["openalex_queries"], "europepmc": plan["queries"],
                                               "crossref": plan["crossref_queries"]})
        routes = manifest["query_coverage"]["routes"]
        self.assertEqual([r["matched"] for r in routes], [1, 1, 2, 1])
        self.assertEqual(routes[2]["exclusive"], 1)
        self.assertEqual(manifest["counts"]["review_ready"], 0)
        papers = read(result.report.parent / "literature_records.json")
        self.assertEqual(len({m["doi"] for m in papers}), 3)

    def test_bad_page_is_withheld_without_erasing_other_providers(self):
        query = search.prepare("machine learning", openalex=True, europepmc=False)
        def handler(url):
            if "api.openalex.org" in url:
                return batch([item()], total=2)
            return crossref_page([crossref_article("cr", "Machine learning study")])
        result, _ = self.run_with(query, handler)
        self.assertEqual((result.checked, result.total, result.retained, result.retryable), (1, 2, 1, 0))
        routes = read(result.report.parent / "run_manifest.json")["query_coverage"]["routes"]
        self.assertEqual((routes[1]["status"], routes[1]["recovery"]), ("failed", "new_search"))
        with self.assertRaises(ValueError):
            search.next_page(result.directory)

    def test_index_flags_and_wrong_metadata_do_not_import_as_trusted(self):
        bad = [dict(item(), publication_year=True), dict(item(), is_retracted="false"),
               dict(item(), type="preprint"), dict(item(), id="https://openalex.org/W99"),
               dict(item(), doi="10.9999/other"), dict(item(), open_access={"is_oa": "false"}),
               dict(item(), ids={}), dict(item(), locations=[{"error": "bad"}]),
               dict(item(), primary_location={"source": []}), dict(item(), authorships=[{"author": 1}]),
               dict(item(), abstract_inverted_index={"large" * 1000: list(range(60))}),
               dict(item(), locations=[{"id": "pmh:oai:pubmedcentral.nih.gov:123"},
                                       {"id": "pmh:oai:pubmedcentral.nih.gov:124"}])]
        for i, row in enumerate(bad):
            with self.subTest(n=i), self.assertRaises(ValueError):
                ax.parse_page(batch([row]), 1, 20, None)
        for change in ({"count": True}, {"per_page": 19}, {"page": True}, {"error": "partial"}):
            data = batch()
            data["meta"].update(change)
            with self.assertRaises(ValueError):
                ax.parse_page(data, 1, 20, None)
        valid = ax.parse_page(batch([dict(item(), is_retracted=True)]), 1, 20, None)[0][0]
        record, _ = ax.record(valid)
        self.assertEqual(record.source_notices, [{"source": "openalex", "type": "retraction flag"}])
        for change in ({"identity_status": "verified"}, {"review_status": "approved"}, {"evidence": [{}]},
                       {"pmid": "bad"}, {"authors": [None]}, {"year": "99"}):
            with self.assertRaises(ValueError):
                ax.record(dict(valid, **change))

    def test_second_page_replay_rejects_wrong_count_repeated_work_or_unapproved_url(self):
        def first(url):
            return batch([item(i) for i in range(20)], total=21)
        result, sent = self.run_with(self.query, first)
        second = search.next_page(result.directory)
        self.assertEqual(list(second.outgoing()), [ax.url("machine learning", 20, 2)])
        self.assertNotIn(sent[0], second.outgoing())
        good, sent2 = self.run_with(second, lambda _: batch([item(20)], n=2, total=21))
        self.assertEqual((good.retained, len(sent2)), (21, 1))
        with network_blocked():
            self.assertEqual(search.run(search.from_folder(good.directory), self.parent).retained, 21)
        other = item(20)
        other["id"] = other["ids"]["openalex"] = item(3)["id"]
        for answer in (batch([item(20)], n=2, total=22), batch([item(3)], n=2, total=21),
                       batch([other], n=2, total=21), batch([item(20)], n=1, total=21)):
            bad, _ = self.run_with(second, lambda _: answer)
            self.assertEqual((bad.checked, bad.retained), (0, 20))
            with self.assertRaises(ValueError):
                search.next_page(bad.directory)
        index = good.directory / "capture" / "responses.json"
        entries = read(index)
        entries[-1]["url"] += "&api_key=x"
        index.write_text(json.dumps(entries), encoding="utf-8")
        with self.assertRaises(ValueError):
            search.from_folder(good.directory)

    def test_rate_limit_pauses_only_its_source_and_retry_is_targeted(self):
        query = search.prepare("machine learning\nvision", europepmc=False, openalex=True)
        def handler(url):
            if "api.openalex.org" in url:
                return NetworkError("not available", status=429)
            return crossref_page([])
        result, sent = self.run_with(query, handler)
        self.assertEqual(len(sent), 3)
        self.assertEqual(result.retryable, 2)
        resume = search.from_folder(result.directory)
        self.assertEqual(len(resume.outgoing()), 2)
        self.assertTrue(all(url.startswith(ax.BASE) for url in resume.outgoing()))
        finished, retry = self.run_with(resume, lambda _: batch([]))
        self.assertEqual(retry, list(resume.outgoing()))
        self.assertEqual(finished.checked, 4)

    def test_direct_discovery_limits_depth_and_does_not_reuse_foreign_route(self):
        plan = discovery.build_plan(keyword_topic(["machine learning"]), [], [], discovery.Budgets(page_size=1),
                                    sources=["openalex"])
        fake = FakeClient(lambda u: batch([item(len(fake.urls))], n=len(fake.urls), total=40, size=1))
        folder = self.parent / "run"
        result = discovery.execute(plan, folder, client=fake, online=True)
        self.assertEqual(len(fake.urls), 3)
        self.assertEqual(result["coverage"][0]["reason"], "openalex_page_limit")
        result = read(folder / "discovery.json")
        obs = result["candidates"][0]["observations"][0]
        obs["route"]["provider"] = "europepmc"
        altered = self.parent / "altered.json"
        altered.write_text(json.dumps(result), encoding="utf-8")
        imported, meta = convert_discovery(altered)
        self.assertEqual(len(imported), 2)
        self.assertEqual(meta["counts"]["unresolved_observations"], 1)
