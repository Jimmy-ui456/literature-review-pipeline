"""Hints from held index records remain offline and separate from the journal pipeline."""
from __future__ import annotations

import csv
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from litsearch import dblp_keyword, openaire_keyword, public_search
from scripts.run_synthetic_demo import network_blocked
from tests import enter_context
from tests.test_dblp_keyword import entry, result as dblp
from tests.test_discovery import FakeClient
from tests.test_openaire_keyword import item, result as graph, read

BASE = "2305.12345"
TITLE = "Graph neural network models"
TERM = "graph neural network"
HOST = {"key": "opendoar____::6f4922f45568161a8cdf4ad2299f6d23", "value": "arXiv.org e-Print Archive"}


def preprint(key=BASE, title=TITLE):
    row = item()
    row["mainTitle"] = title
    pid = {"scheme": "arXiv", "value": key}
    row["pids"] += [pid, {"scheme": "doi", "value": "10.48550/arxiv." + key}]
    row["instances"].append(dict(type="Preprint", hostedBy=HOST, collectedFrom=HOST, refereed="nonPeerReviewed",
                                  pids=[pid], accessRight=row["bestAccessRight"],
                                  urls=["https://arxiv.org/abs/" + key, "http://arxiv.org/abs/" + key]))
    return row


def corr(key=BASE, title=TITLE, **values):
    source = dict(venue="CoRR", year="20" + key[:2], key="journals/corr/abs-" + key.replace(".", "-"),
                  type="Informal and Other Publications", volume="abs/" + key, title=title, access="open",
                  doi="10.48550/ARXIV." + key, ee="https://doi.org/10.48550/arXiv." + key)
    return entry(**{**source, **values})


class LeadTests(unittest.TestCase):
    def test_graph_requires_an_independent_native_id_and_its_own_open_preprint(self):
        def extract(row):
            result = openaire_keyword.parse_page(graph([row]), 1, 20, None)[0][0]
            self.assertIn("openaire_hold", result)
            self.assertNotIn("doi", result)
            return result.get("arxiv_lead")
        self.assertEqual(extract(preprint()), BASE)
        for change in ({"urls": ["https://arxiv.org/abs/" + BASE + "?redirect"]}, {"refereed": "peerReviewed"},
                       {"type": "Article"}, {"hostedBy": {}}, {"collectedFrom": {}}, {"pids": []},
                       {"pids": [{"scheme": "arXiv", "value": "2305.10000"}]}, {"retracted": True},
                       {"accessRight": None}, {"urls": []}, {"urls": [["bad"]]}):
            row = preprint()
            row["instances"][-1].update(change)
            self.assertFalse(extract(row))
        for row in (preprint("2305.12345v1"), preprint("2305.12345.0"), preprint(title="Retraction: " + TITLE)):
            self.assertFalse(extract(row))
        row = preprint()
        row["instances"].append(dict(row["instances"][-1]))
        self.assertFalse(extract(row))
        row = preprint()
        row["pids"].append({"scheme": "arXiv", "value": BASE})
        self.assertFalse(extract(row))

    def test_only_an_exact_dblp_mirror_can_repeat_the_same_arxiv_number(self):
        provider = {"key": "openaire____::d8b68cc0a53121f6f896883a7d60c1db", "value": "DBLP"}
        urls = ["https://dblp.org/rec/journals/corr/abs-2305-12345.html", "https://doi.org/10.48550/arXiv." + BASE]
        mirror = dict(type="Preprint", hostedBy=provider, collectedFrom=provider, refereed="nonPeerReviewed",
                      urls=urls, alternateIdentifiers=[{"scheme": "doi", "value": "10.48550/arxiv." + BASE}])
        row = preprint()
        row["instances"].append(mirror)
        row["pids"].append({"scheme": "doi", "value": "10.1234/other"})
        def summary():
            result = openaire_keyword.parse_page(graph([row]), 1, 20, None)[0][0]
            self.assertNotIn("doi", result)
            self.assertEqual(result["openaire_hold"], "notice" if row["instances"][-1].get("retracted")
                             else "multiple_doi")
            return result.get("arxiv_lead")
        self.assertEqual(summary(), BASE)
        for scheme, number in (("arXiv", "2406.12345"), ("doi", "10.48550/arxiv.2305.12346")):
            for field in ("alternateIdentifiers", "pids"):
                other = row["instances"][0]
                original = other.get(field)
                other[field] = [{"scheme": scheme, "value": number}]
                self.assertFalse(summary())
                other[field] = original
        for change in ({"urls": [urls[0]]}, {"urls": [urls[0], urls[1] + "x"]}, {"urls": [[], None]},
                       {"pids": [{"scheme": "arXiv", "value": BASE}]}, {"hostedBy": {}},
                       {"alternateIdentifiers": []}, {"refereed": "peerReviewed"}, {"retracted": True}):
            row["instances"][-1] = {**mirror, **change}
            self.assertFalse(summary())
        row["instances"].pop()
        self.assertFalse(summary())
        row["instances"].extend((mirror, dict(mirror)))
        self.assertFalse(summary())

    def test_partial_coverage_only_shows_a_checked_rank_and_has_no_credit_for_later_pages(self):
        from litsearch.query_coverage import _author_leads, _Key

        obs = dict(route=dict(kind="query", provider="dblp", route_class="user_keyword", query=TERM),
                   query_rank=1, payload={"title": TITLE + "s", "arxiv_lead": BASE,
                                         "dblp_key": "journals/corr/abs-2305-12345",
                                         "dblp_hold": "other_publication"})
        k = _Key("dblp", TERM)
        stats = {k: dict(term=TERM, checked=20)}
        states = {k: ("partial", 20)}
        self.assertEqual(len(_author_leads([obs], stats, states, {k: 1})), 1)
        self.assertFalse(_author_leads([obs], stats, states, {}))
        for rank in (None, [], True, -1, 0, 21):
            self.assertFalse(_author_leads([{**obs, "query_rank": rank}], stats, states, {k: 1}))
        other = {**obs, "payload": dict(obs["payload"], title="Different graph neural network records")}
        self.assertFalse(_author_leads([obs, other], stats, states, {k: 1}))

    def test_dblp_matches_key_venue_volume_and_doi_never_a_supplied_url(self):
        def extract(row):
            result = dblp_keyword.parse_page(dblp([row]), 1, 20, None, term=TERM)[0][0]
            self.assertEqual(result["dblp_hold"], "other_publication")
            self.assertNotIn("doi", result)
            return result.get("arxiv_lead")
        self.assertEqual(extract(corr()), BASE)
        for change in ({"venue": "Other"}, {"access": "closed"}, {"year": "2020"}, {"volume": "abs/2306.12345"},
                       {"retracted": True}, {"title": "Correction: " + TITLE}, {"ee": "https://example.invalid"},
                       {"doi": "10.48550/arxiv.2305.12346"}, {"key": "2300.12345"}):
            self.assertFalse(extract(corr(**change)))

    def test_local_report_has_one_copyable_number_and_no_journal_or_network_side_effects(self):
        parent = Path(enter_context(self, tempfile.TemporaryDirectory()))
        enter_context(self, network_blocked())
        query = public_search.prepare(TERM, crossref=False, europepmc=False, openaire=True, dblp=True)

        def answer(url):
            if "openaire.eu" in url:
                return graph([preprint()])
            return dblp([corr(), corr("2407.10000", "Another subject"), entry(5)])
        fake = FakeClient(answer)
        with patch.object(public_search, "HttpClient", return_value=fake), patch.object(public_search, "MIN_INTERVAL", 0):
            run = public_search.run(query, parent, online=True)
            self.assertEqual(fake.urls, list(query.outgoing()))
            replay = public_search.run(public_search.from_folder(run.directory), parent)
            self.assertEqual((run.retained, replay.retained, replay.network), (1, 1, 0))
        for result in (run, replay):
            screen = result.report.parent
            meta = read(screen / "run_manifest.json")
            self.assertEqual(meta["counts"]["review_ready"], 0)
            self.assertEqual(meta["query_coverage"]["arxiv_leads"]["count"], 1)
            self.assertNotIn(BASE, str(read(screen / "literature_records.json")))
            page = result.report.read_text("utf8")
            self.assertIn("arXiv:" + BASE, page)
            self.assertIn("arxiv_leads.csv", page)
            self.assertNotIn("2407.10000", page)
            with (screen / "arxiv_leads.csv").open(encoding="utf-8-sig", newline="") as stream:
                row, = csv.DictReader(stream)
            self.assertEqual(row["查询编号"], "arXiv:" + BASE)
            self.assertIn("仅发送编号", page)
            from litsearch.arxiv_search import prepare
            request = prepare("\t".join(list(row.values())[:2]))
            self.assertEqual(request.identifiers, (BASE,))
            self.assertEqual(request.titles, (row["检索平台题名（待核对）"],))
            self.assertNotIn(request.titles[0], request.preview())
            self.assertIn("dblp", row["检索来源"])
            self.assertIn("OpenAIRE", row["检索来源"])
            self.assertNotIn("10.1234", str(row))
