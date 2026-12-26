"""Optional dblp discovery must preserve provenance and never imply open access."""
from __future__ import annotations

import csv
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from litsearch import access_batch, dblp_keyword as db, discovery, net, public_search as search
from litsearch.article_ids import IdentifierIssue
from scripts.run_synthetic_demo import network_blocked
from tests.test_discovery import FakeClient, article, page


def entry(n=1, **overrides):
    key = f"journals/abc/Method{n}"
    info = dict(title=f"Graph neural network study {n}", year="2025", volume="2", number="3",
                authors={"author": [{"text": "An Example 0001", "@pid": "10/148"},
                                    {"text": "Bo Lin", "@pid": "22/111"}]},
                venue="Sample Journal", type="Journal Articles", doi=f"10.1234/ABC-{n}",
                ee=f"https://doi.org/10.1234/abc-{n}", pages="3-9", key=key)
    info.update(overrides)
    info.setdefault("url", "https://dblp.org/rec/" + info["key"])
    return {"info": info}


def result(rows=(), *, first=0, total=None, term="graph neural network"):
    total = str(len(rows) if total is None else total)
    hits = {"@first": str(first), "@sent": str(len(rows)), "@total": total, "@computed": total}
    if rows:
        hits["hit"] = rows
    return {"result": {"query": " ".join(w + "*" for w in term.split()),
                       "status": {"@code": "200", "text": "OK"}, "hits": hits}}


def read(path):
    return json.loads(path.read_bytes())


class DblpTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.query = search.prepare("Graph neural network", europepmc=False, crossref=False, dblp=True)

    def send(self, query, handler):
        fake = FakeClient(handler)
        with network_blocked(), patch.object(search, "HttpClient", return_value=fake), patch.object(search, "MIN_INTERVAL", 0):
            run = search.run(query, self.root, online=True)
        self.assertEqual(fake.urls, list(query.outgoing()))
        return run

    def test_opt_in_bounded_new_endpoint_with_app_id(self):
        self.assertNotIn("dblp", search.prepare("graph").sources)
        self.assertNotIn("dblp", search.SourceChoices(search.prepare("a-b")).available)
        self.assertIn("dblp", search.SourceChoices(search.prepare("graph")).available)
        self.assertIn(db.APP, self.query.preview())
        self.assertIn("前缀", self.query.preview())
        url = db.url("graph neural network", 20)
        self.assertEqual([url], list(self.query.outgoing()))
        self.assertTrue(discovery._safe_endpoint(url))
        for bad in ("graph|word", "graph*", "a:b", "a  b", "a-b", "a/b", "@my", "AND"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                search.prepare(bad, dblp=True)
        for bad in (url + "&f=0", url + "#x", url.replace("api.dblp.org", "dblp.org"),
                    url.replace("&f=0", "&f=1"), url.replace("&f=0", "&f=60"),
                    url.replace(db.APP, "another"), url.replace("h=20", "h=101")):
            self.assertFalse(discovery._safe_endpoint(bad))
        with self.assertRaises(ValueError):
            db.url("graph", 50, 4)

    def test_shared_pacing_is_applied_to_http_requests(self):
        class Done(Exception):
            pass

        with (network_blocked(), patch.object(net, "_dblp_next", 0.0),
              patch.object(net.time, "monotonic", return_value=123.0),
              patch.object(net.time, "sleep") as sleeper,
              patch("litsearch.net.validate_public_http_url", side_effect=lambda v: v)):
            for address in (db.url("graph", 20), "https://api.crossref.org/works", db.url("graph", 20, 2)):
                client = net.HttpClient(email="", retries=0)
                with patch.object(client.opener, "open", side_effect=Done), self.assertRaises(Done):
                    client.request(address)
            sleeper.assert_called_once_with(1.0)

    def test_complete_citation_title_only_pending_and_offline_replay(self):
        paper = entry(2, type="Conference and Workshop Papers", key="conf/demo/Lin",
                      authors={"author": {"text": "Bo Lin", "@pid": "22/111"}})
        sample = entry(verified=True, review_status="approved", abstract="invented",
                       pdf_urls=["https://example.org/hidden.pdf"])
        run = self.send(self.query, lambda url: result([sample, paper]))
        self.assertEqual((run.checked, run.retained), (1, 2))
        screen = run.report.parent
        records = sorted(read(screen / "literature_records.json"), key=lambda r: r["doi"])
        a, b = records
        self.assertEqual((a["authors"], a["pages"], a["doi"]), (["An Example", "Bo Lin"], "3-9", "10.1234/abc-1"))
        self.assertIn("dblp:conf/demo/Lin", b["source_ids"])
        self.assertIn("proceedings-article", b["publication_types"])
        self.assertIn("journal-article", a["publication_types"])
        self.assertTrue(all(not r["pdf_urls"] and not r["abstract"] and r["review_status"] == "pending" for r in records))
        self.assertNotIn("example.org", run.report.read_text(encoding="utf8"))
        manifest = read(screen / "run_manifest.json")
        self.assertEqual(manifest["counts"]["review_ready"], 0)
        self.assertEqual(manifest["queries"], {"dblp": ["graph neural network"]})
        self.assertEqual(manifest["input"]["dblp_attribution"], db.CREDIT)
        self.assertIn("dblp", run.report.read_text(encoding="utf8"))
        with network_blocked():
            replay = search.run(search.from_folder(run.directory), self.root)
            choices = access_batch.catalog(run.directory).choices
        self.assertTrue(choices)
        self.assertTrue(all(not c.open_index for c in choices))
        self.assertEqual((replay.network, replay.retained), (0, 2))

    def test_metadata_holds_no_untrusted_links_or_version_upgrades(self):
        rows = [entry(1, type="Books"), entry(2, doi=""), entry(3, authors={}),
                entry(4, ee="https://example.org/other"), entry(5, title="Corrigendum to Graph neural network study"),
                entry(6, doi="10.48550/arXiv.2506.12345", ee="https://doi.org/10.48550/arXiv.2506.12345"),
                entry(7, key="journals/corr/abs-1234"), entry(8, retracted=True), entry(9)]
        run = self.send(self.query, lambda u: result(rows))
        self.assertEqual(run.retained, 1)
        with (run.report.parent / "import_issues.csv").open(encoding="utf-8-sig", newline="") as file:
            issues = [row["问题"] for row in csv.DictReader(file)]
        self.assertCountEqual(issues, ["其他出版类型", "缺少 DOI", "题录格式异常", "DOI 与出版链接不符",
                                       "可能有撤稿或更正", "版本待核对", "其他出版类型", "可能有撤稿或更正"])
        payload = db.parse_page(result([rows[-1]]), 1, 20, None, term=self.query.terms[0])[0][0]
        for extra in ({"dblp_key": "conf/test"}, {"verified": True}, {"authors": []},
                      {"doi": "10.48550/arxiv.2506.12345"}, {"title": "Retraction: Graph neural network"}):
            with self.assertRaises(IdentifierIssue):
                db.record(dict(payload, **extra))

    def test_title_stop_only_with_complete_matching_bibliography(self):
        from tests.test_doaj_keyword import entry as paper, result as doaj
        dj = paper(title="Graph neural network study 1")
        previous = self.send(search.prepare("Graph neural network", europepmc=False, crossref=False, doaj=True),
                             lambda _: doaj([dj], term=self.query.terms[0]))
        addition = search.extra_sources(previous.directory).select(("dblp",))
        details = dict(title="Graph neural network study 1.", authors={"author": {"text": "Ana Fox 0002", "@pid": "12/3"}},
                       venue="Example journal", volume="4", number="2", year="2021", pages="10-13",
                       doi="10.1234/art1", ee="https://doi.org/10.1234/art1")
        good = self.send(addition, lambda _: result([entry(**details)]))
        self.assertEqual(good.retained, 1)
        provenance = read(good.report.parent / "discovery_provenance.json")
        self.assertEqual(provenance["candidates"][0]["provider_representation_fields"], ["title"])
        self.assertEqual(len(provenance["observations"]), 2)
        for change in (dict(title="Graph neural network study 1?"), dict(title="Graph neural network study 1.."),
                       dict(title="Graph neural network study +1."), dict(title="Graph neural network study <i>1</i>."),
                       dict(venue="Example J."), dict(pages="10-12"), dict(pages=""), dict(year="2020"),
                       dict(authors={"author": {"text": "Anna Fox", "@pid": "12/3"}}),
                       dict(type="Conference and Workshop Papers", key="conf/test/1")):
            with self.subTest(change=change):
                bad = self.send(addition, lambda _: result([entry(**{**details, **change})]))
                self.assertEqual(bad.retained, 0)

    def test_dblp_terminal_stop_with_exact_mixed_byline_does_not_expand_initials(self):
        from tests.test_doaj_keyword import entry as paper, result as doaj

        def join(names, indexed=None, title="Graph neural network study 1.", pages="10-13"):
            dj = paper(title="Graph neural network study 1", author=[{"name": s} for s in names])
            prev = self.send(search.prepare("Graph neural network", europepmc=False, crossref=False, doaj=True),
                             lambda _: doaj([dj], term=self.query.terms[0]))
            authors = [{"text": s, "@pid": f"12/{i}"} for i, s in enumerate(indexed or names)]
            hit = entry(title=title, authors={"author": authors}, venue="Example journal", volume="4",
                        number="2", year="2021", pages=pages, doi="10.1234/art1", ee="https://doi.org/10.1234/art1")
            return self.send(search.extra_sources(prev.directory).select(("dblp",)), lambda _: result([hit]))

        names = ["Ana Fox", "K. Lin", "J. M. Brown", "Bo Sun"]
        joined = join(names)
        self.assertEqual(joined.retained, 1)
        record, = read(joined.report.parent / "literature_records.json")
        self.assertEqual((record["authors"], record["review_status"]), (names, "pending"))
        meta = read(joined.report.parent / "discovery_provenance.json")
        self.assertEqual(meta["candidates"][0]["provider_representation_fields"], ["title"])
        self.assertEqual(len(meta["observations"]), 2)
        for change in ({"indexed": list(reversed(names))}, {"indexed": [names[0], "Ke Lin", *names[2:]]},
                       {"indexed": [names[0], "L. Lin", *names[2:]]}, {"title": "Graph neural network study 2."},
                       {"pages": "10-14"}):
            with self.subTest(change=change):
                self.assertEqual(join(names, **change).retained, 0)
        for short in (["A. Fox"], names[:3], ["Ana Fox", "Ana Fox", "K. Lin"],
                      ["Ana Fox", "Unknown", "Bo Sun"], ["Ana Fox", "A. B.", "Bo Sun"]):
            with self.subTest(short=short):
                self.assertEqual(join(short).retained, 0)

    def test_notice_blocks_a_duplicate_from_a_second_source(self):
        start = search.prepare("graph neural network", crossref=False)
        old = self.send(start, lambda _: page(rows=[article("114", "Graph neural network study 1", doi="10.1234/abc-1")]))
        self.assertEqual(old.retained, 1)
        added = search.extra_sources(old.directory).select(("dblp",))
        check = self.send(added, lambda _: result([entry(retracted=True)]))
        self.assertEqual((check.network, check.retained), (1, 0))

    def test_query_status_and_cardinality_are_checked_even_on_zero(self):
        zero = self.send(self.query, lambda _: result())
        self.assertEqual((zero.checked, zero.retained, zero.retryable), (1, 0, 0))
        for field, val in (("@computed", "0"), ("@sent", "2"), ("@first", "1"), ("@total", 1),
                           ("@total", "n/a"), ("error", "server error"), ("hit", {})):
            data = result([entry()])
            data["result"]["hits"][field] = val
            with self.assertRaises(ValueError):
                db.parse_page(data, 1, 20, None, term=self.query.terms[0])
        for data in (result(term="other"), result([entry(url="https://example.org/")]),
                     result([entry(key="journals/../test")]), result([entry()], total=2),
                     {"result": dict(result()["result"], status={"@code": "500", "text": "OK"})}):
            with self.assertRaises(ValueError):
                db.parse_page(data, 1, 20, None, term=self.query.terms[0])

    def test_pagination_preserves_the_first_page_and_stops_on_drift(self):
        start = result([entry(i) for i in range(1, 21)], total=21)
        start["result"]["next"] = "https://example.org/untrusted"
        first = self.send(self.query, lambda _: start)
        plan = search.next_page(first.directory)
        self.assertEqual(list(plan.outgoing()), [db.url("graph neural network", 20, 2)])
        for reply in (result([entry()], first=20, total=21), result([entry(21)], first=20, total=22)):
            bad = self.send(plan, lambda _: reply)
            self.assertEqual((bad.retained, bad.checked, bad.retryable), (20, 0, 0))
        final = self.send(plan, lambda _: result([entry(21)], first=20, total=21))
        self.assertEqual((final.retained, final.checked, final.network), (21, 1, 1))
