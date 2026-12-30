"""DOAJ is an optional source of bibliographic leads, never automatic file access."""
from __future__ import annotations

import csv
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from litsearch import discovery, doaj_keyword as dj, public_search as search
from litsearch.article_ids import IdentifierIssue
from litsearch.net import NetworkError
from scripts.run_synthetic_demo import network_blocked
from tests.test_discovery import FakeClient, article, page


def entry(n=1, **overrides):
    body = dict(title=f"Machine learning study {n}", abstract="Learning methods.", author=[{"name": "Ana Fox"}],
                identifier=[{"type": "doi", "id": f"10.1234/art{n}"}, {"type": "eissn", "id": "1234-5679"}],
                journal={"title": "Example journal", "volume": "4", "number": "2", "issns": ["1234-5679"]},
                start_page="10", end_page="13", year="2021", link=[{"url": "https://example.org/article"}])
    return {"id": f"{n:032x}", "bibjson": {**body, **overrides}}


def result(rows, term="machine learning", n=1, total=None):
    return dict(query=f'bibjson.title:"{term}" OR bibjson.abstract:"{term}"',
                results=rows, total=len(rows) if total is None else total, page=n, pageSize=20)


def read(path):
    return json.loads(path.read_bytes())


class DOAJTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.query = search.prepare("Machine learning", europepmc=False, crossref=False, doaj=True)

    def send(self, query, handler):
        fake = FakeClient(handler)
        with network_blocked(), patch.object(search, "HttpClient", return_value=fake), patch.object(search, "MIN_INTERVAL", 0):
            run = search.run(query, self.root, online=True)
        self.assertEqual(fake.urls, list(query.outgoing()))
        return run

    def test_consent_bound_to_canonical_literal_path_and_paging_limits(self):
        self.assertNotIn("doaj", search.prepare("machine learning").sources)
        self.assertIn("DOAJ", self.query.preview())
        url, = self.query.outgoing()
        self.assertEqual(url, dj.BASE + "bibjson.title%3A%22machine%20learning%22%20OR%20"
                         "bibjson.abstract%3A%22machine%20learning%22?page=1&pageSize=20")
        for bad in (url + "&key=secret", url + "#fragment", url.replace("articles", "journals"),
                    url.replace("page=1", "page=4"), url.replace("pageSize=20", "pageSize=51"),
                    url.replace("title", "subject"), url.replace("learning", "%2e%2e%2f"),
                    url.replace("doaj.org", "doaj.org.example.com"), url.replace("machine", "%22%20OR%20x")):
            with self.subTest(url=bad):
                self.assertFalse(discovery._safe_endpoint(bad))
        self.assertTrue(discovery._safe_endpoint(dj.url("β-arbutin", 50, 3)))
        for term in ("x/../private", 'x" OR "a', "error:", "a*"):
            with self.assertRaises(ValueError):
                dj.url(term, 20)
        with self.assertRaises(ValueError):
            search.prepare("data", doaj=1)
        with self.assertRaises(ValueError):
            discovery.validate_plan(dict(self.query.plan(), doaj_fields="everything"))
        with self.assertRaises(ValueError):
            search.prepare("one", doaj=True, page_size=50)._plan(108)

    def test_cli_uses_compatible_page_size_and_offline_default(self):
        destination = self.root / "plan"
        with network_blocked():
            code = discovery.main(["--keyword", "test", "--source", "doaj", "--out-dir", str(destination)])
        self.assertEqual(code, 0)
        plan = read(destination / "plan.json")
        self.assertEqual(plan["budgets"]["page_size"], 20)
        self.assertEqual(plan["doaj_queries"], ["test"])
        self.assertFalse(read(destination / "responses.json"))

    def test_result_cannot_supply_verification_links_or_approval(self):
        item = entry(review_status="approved", verified=True, pdf_urls=["https://example.org/file.pdf"])
        output = self.send(self.query, lambda _: result([item, entry(2, year="")]))
        self.assertEqual(output.retained, 2)
        screen = output.report.parent
        a, b = sorted(read(screen / "literature_records.json"), key=lambda r: r["doi"])
        self.assertEqual((a["review_status"], a["pdf_urls"], a["pages"], b["year"]), ("pending", [], "10-13", ""))
        self.assertIn("DOAJ:" + item["id"], a["source_ids"])
        manifest = read(screen / "run_manifest.json")
        self.assertEqual(manifest["counts"]["review_ready"], 0)
        self.assertEqual(manifest["queries"], {"doaj": ["machine learning"]})
        self.assertEqual(manifest["input"]["doaj_attribution"], dj.CREDIT)
        overview = output.report.read_text(encoding="utf8")
        self.assertIn("DOAJ", overview)
        self.assertNotIn("example.org", overview)
        payload = dj.parse_page(result([item]), 1, 20, None, term="machine learning")[0][0]
        for extra in ({"verified": True}, {"doaj_article": "invalid"}, {"doi": ""}, {"review_status": "approved"}):
            with self.assertRaises(IdentifierIssue):
                dj.record(dict(payload, **extra))
        with network_blocked():
            replay = search.run(search.from_folder(output.directory), self.root)
        self.assertEqual((replay.network, replay.retained), (0, 2))

    def test_ambiguous_doi_missing_doi_conflict_and_notice_have_no_automatic_match(self):
        mixed = entry(2)
        mixed["bibjson"]["identifier"].append(dict(type="doi", id="10.1234/other"))
        conflict = entry(3)
        conflict["bibjson"]["journal"]["issns"] = ["2345-6712"]
        rows = [entry(identifier=[]), mixed, conflict, entry(4, retracted=True), entry(5)]
        output = self.send(self.query, lambda _: result(rows))
        self.assertEqual(output.retained, 1)
        with (output.report.parent / "import_issues.csv").open(encoding="utf-8-sig", newline="") as file:
            issues = {row["问题"]: row for row in csv.DictReader(file)}
        self.assertEqual(issues.keys(), {"多个 DOI", "刊号待核对", "缺少 DOI", "可能有撤稿或更正"})
        self.assertEqual(issues["多个 DOI"]["DOI"], "")
        self.assertEqual(issues["多个 DOI"]["待核对 DOI"], "10.1234/art2 | 10.1234/other")
        self.assertIn("暂停引用", issues["可能有撤稿或更正"]["下一步"])

    def test_matching_titles_still_require_corroborated_full_names_for_indexed_initials(self):
        from litsearch import access_batch
        med = article("1001", "Machine learning study 1", doi="10.1234/art1", pmid="1001", pubYear="2021",
                      pageInfo="10-13", journalInfo={"volume": "4", "issue": "2",
                      "journal": {"title": "Example journal", "issn": "1234-5679"}},
                      authorList={"author": [{"firstName": "Ana", "lastName": "Fox", "initials": "A",
                                              "fullName": "Fox A"}]})
        query = search.prepare("machine learning", crossref=False, doaj=True)
        for name, match in (("Ana Fox", True), ("Anna Fox", False), ("A. Fox", False)):
            data = entry(author=[{"name": name}])
            out = self.send(query, lambda u: result([data]) if "doaj.org" in u else page(rows=[med]))
            with self.subTest(name=name):
                if not match:
                    with self.assertRaisesRegex(ValueError, "没有可选"):
                        access_batch.catalog(out.directory)
                else:
                    self.assertEqual(len(access_batch.catalog(out.directory).choices), 1)
                    paper, = read(out.report.parent / "literature_records.json")
                    self.assertEqual(paper["authors"], ["Ana Fox"])
                    self.assertEqual(paper["pmid"], "1001")
                    self.assertEqual(paper["review_status"], "pending")

    def test_title_stop_requires_same_ordered_names_and_article_locator(self):
        med = article("1001", "Machine learning study 1.", doi="10.1234/art1", pmid="1001", pubYear="2021",
                      pageInfo="10-13", journalInfo={"volume": "4", "issue": "2",
                      "journal": {"title": "Example journal", "issn": "1234-5679"}},
                      authorList={"author": [{"firstName": "Ana", "lastName": "Fox", "initials": "A"}]})
        original = self.send(search.prepare("machine learning", crossref=False), lambda _: page(rows=[med]))
        add = search.extra_sources(original.directory).select(("doaj",))
        self.assertEqual(self.send(add, lambda _: result([entry()])).retained, 1)
        for item in (entry(author=[{"name": "Alex Fox"}]), entry(year="2022"), entry(start_page=""),
                     entry(title="Machine learning study 1?"), entry(title="Machine learning study −1"),
                     entry(start_page="11"), entry(retracted=True), entry(title="Correction: Machine learning study 1")):
            with self.subTest(item=item):
                output = self.send(add, lambda _: result([item]))
                self.assertEqual(output.retained, 0)

    def test_page_envelope_must_match_request(self):
        good = result([entry()])
        for bad in (dict(good, total=True), dict(good, total=0), dict(good, page=True), dict(good, pageSize=50),
                    dict(good, results=[dict(entry(), id="bad")]), dict(good, results=[]),
                    dict(good, query="other"), dict(good, error="upstream")):
            with self.assertRaises(ValueError):
                dj.parse_page(bad, 1, 20, None, term="machine learning")
        out = self.send(self.query, lambda _: result([entry(1), entry(1)]))
        self.assertEqual((out.checked, out.retained), (0, 0))

    def test_continuation_rebuilds_its_own_url_and_rejects_duplicates(self):
        start = result([entry(i) for i in range(1, 21)], total=21)
        start["next"] = "https://example.org/untrusted"
        first = self.send(self.query, lambda _: start)
        next_page = search.next_page(first.directory)
        self.assertEqual(list(next_page.outgoing()), [dj.url("machine learning", 20, 2)])
        bad = self.send(next_page, lambda _: result([entry(1)], n=2, total=21))
        self.assertEqual((bad.retained, bad.checked, bad.retryable), (20, 0, 0))
        fail = self.send(next_page, lambda _: NetworkError("temporarily unavailable", category="timeout"))
        self.assertEqual((fail.retained, fail.retryable), (20, 1))
        recovered = self.send(search.from_folder(fail.directory).retry((1,)), lambda _: result([entry(21)], n=2, total=21))
        self.assertEqual((recovered.retained, recovered.retryable, recovered.network), (21, 0, 1))
