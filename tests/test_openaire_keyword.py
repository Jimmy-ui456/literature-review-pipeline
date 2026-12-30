"""OpenAIRE is a source of leads. Graph versions or alerts cannot clear an article for review."""
from __future__ import annotations

import copy
import csv
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from litsearch import access_batch, discovery, openaire_keyword as oa, public_search as search
from litsearch.net import NetworkError
from litsearch.topics import keyword_topic
from scripts.run_synthetic_demo import network_blocked
from tests.test_discovery import FakeClient, article, page, crossref_page
from tests.test_openalex_keyword import batch as alex_page


def item(n=1):
    rights = dict(label="OPEN", code="c_abf2")
    ids = [dict(scheme="doi", value=f"10.1234/lab{n}"), dict(scheme="pmid", value=str(1000 + n))]
    instance = dict(type="Article", accessRight=rights, refereed="peerReviewed", pids=copy.deepcopy(ids))
    return dict(id=f"doi_________::{n:032x}", mainTitle=f"Machine learning study {n}",
                publicationDate="2023-11-03", authors=[dict(fullName="Ana Fox", rank=1)],
                pids=ids, type="publication", bestAccessRight=rights, instances=[instance],
                descriptions=["Machine learning with multiple inputs."],
                container=dict(name="Test Journal", vol="3", sp="10", ep="13", issnPrinted="1234-5679"))


def result(rows, *, total=None, n=1, size=20):
    header = dict(numFound=len(rows) if total is None else total, page=n, pageSize=size)
    return dict(header=header, results=rows)


def read(path):
    return json.loads(path.read_bytes())


class OpenAIRETests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.query = search.prepare("Machine learning", europepmc=False, crossref=False, openaire=True)

    def run_with(self, query, handler):
        fake = FakeClient(handler)
        with network_blocked(), patch.object(search, "HttpClient", return_value=fake) as client, \
                patch.object(search, "MIN_INTERVAL", 0):
            output = search.run(query, self.root, online=True)
        client.assert_called_once_with(email="", retries=0, allow_redirects=False)
        return output, fake.urls

    def test_scoped_opt_in_only(self):
        self.assertNotIn("openaire", search.prepare("machine learning").sources)
        self.assertIn("OpenAIRE Graph", self.query.preview())
        self.assertIn("CC BY", self.query.preview())
        url, = self.query.outgoing()
        self.assertEqual(urlsplit(url).netloc, "api.openaire.eu")
        params = parse_qs(urlsplit(url).query)
        self.assertEqual(set(params), {"select", "search", "filter", "page", "page_size"})
        self.assertEqual(params["search"], ['"machine learning"'])
        self.assertIn("accessRight:Open Access", params["filter"][0])
        for field in ("openaire_fields", "openaire_filter", "openaire_queries"):
            plan = self.query.plan()
            plan[field] = "bad"
            with self.assertRaises(ValueError):
                discovery.validate_plan(plan)
        with self.assertRaises(ValueError):
            search.prepare("test", openaire=1)
        with self.assertRaises(ValueError):
            oa.url("test", 20, 4)
        many = search.prepare("one\ntwo\nthree\nfour\nfive\nsix", openalex=True, openaire=True,
                              europepmc_open_extra=True, page_size=50)
        self.assertEqual(len(many.outgoing()), 30)
        self.assertEqual(many._plan(90)["budgets"]["records"], 4500)

    def test_import_discards_trust_and_urls_and_preserves_attribution_on_replay(self):
        row = dict(item(), pdf_urls=["https://example.org/a.pdf"], review_status="approved", verified=True)
        row["instances"][0]["urls"] = ["https://example.org/b.pdf"]
        row["descriptions"].append("different abstract")
        out, urls = self.run_with(self.query, lambda _: result([row, item(2)]))
        self.assertEqual(urls, list(self.query.outgoing()))
        self.assertEqual(out.retained, 2)
        folder = out.report.parent
        a, b = sorted(read(folder / "literature_records.json"), key=lambda r: r["doi"])
        self.assertIn("OpenAIRE:" + row["id"], a["source_ids"])
        self.assertEqual((a["pmid"], a["review_status"], a["pdf_urls"], a["abstract"]), ("1001", "pending", [], ""))
        self.assertNotEqual(a["identity_status"], "verified")
        self.assertEqual(b["abstract"], item()["descriptions"][0])
        self.assertTrue(all(not card["eligible"] for card in b["evidence"]))
        self.assertIn("CC BY", out.report.read_text(encoding="utf-8"))
        manifest = read(folder / "run_manifest.json")
        self.assertEqual(manifest["queries"], {"openaire": ["machine learning"]})
        self.assertEqual(manifest["input"]["openaire_attribution"], oa.CREDIT)
        self.assertEqual(manifest["counts"]["review_ready"], 0)
        route, = manifest["query_coverage"]["routes"]
        self.assertEqual((route["exclusive"], route["retained"]), (2, 2))
        self.assertEqual(set(access_batch.catalog(folder).suggest()), {1, 2})
        with network_blocked():
            replay = search.run(search.from_folder(out.directory), self.root)
        self.assertEqual((replay.network, replay.retained), (0, 2))

    def test_zenodo_hint_carries_only_a_confirmable_archive_number(self):
        from litsearch.article_ids import IdentifierIssue

        row = item()
        journal, = row["instances"]
        host = {"key": "opendoar____::358aee4cc897452c00244351e4d91f69", "value": "ZENODO"}
        identifiers = [{"scheme": "oai", "value": "oai:zenodo.org:910712"},
                       {"scheme": "doi", "value": "10.1234/lab1"}]
        deposit = dict(type="Article", refereed="nonPeerReviewed", license="CC BY", hostedBy=host,
                       collectedFrom=host, alternateIdentifiers=identifiers, accessRight=row["bestAccessRight"],
                       publicationDate=row["publicationDate"],
                       urls=["http://dx.doi.org/10.1234/lab1", "https://zenodo.org/records/910712"])
        row["instances"].append(deposit)
        out, urls = self.run_with(self.query, lambda _: result([row]))
        self.assertEqual(urls, list(self.query.outgoing()))
        record = access_batch.selected_record(out.directory, 1)
        self.assertIn("OpenAIRE-Zenodo:910712", record.source_ids)
        self.assertFalse(record.pdf_urls)
        compact = oa._compact(row)
        self.assertNotIn("zenodo.org", str(compact))
        self.assertEqual(oa.record(compact)[1], ["doi:10.1234/lab1"])
        for bad in (None, True, 4, "../4", "4/extra", "00045", "9999999999999"):
            with self.assertRaises(IdentifierIssue):
                oa.record(dict(compact, openaire_zenodo=bad))

        for change in (dict(hostedBy={}), dict(collectedFrom={"error": True}), dict(license="CC BY ND"),
                       dict(refereed="peerReviewed"), dict(accessRight=None), dict(publicationDate="2024-02-20"),
                       dict(urls=["https://zenodo.org/records/42"]), dict(urls=["https://example.test/records/910712"]),
                       dict(alternateIdentifiers=identifiers[:1]), dict(alternateIdentifiers=identifiers * 2),
                       dict(alternateIdentifiers=[identifiers[0], {"scheme": "doi", "value": "10.1234/lab2"}])):
            with self.subTest(change=change):
                payload = oa._compact(dict(row, instances=[journal, dict(deposit, **change)]))
                self.assertEqual(payload.get("doi"), "10.1234/lab1")
                self.assertNotIn("openaire_zenodo", payload)
        for instances in ([journal, deposit, deposit], [dict(journal, license="CC BY NC"), deposit]):
            self.assertNotIn("openaire_zenodo", oa._compact(dict(row, instances=instances)))

    def test_multiple_versions_and_bad_identifiers_held_without_losing_clean_neighbor(self):
        bad = [item(i) for i in range(11)]
        bad[0]["pids"].append({"scheme": "doi", "value": "10.2345/other"})
        bad[1]["instances"][0]["pids"][0]["value"] = "10.4444/other"
        bad[2]["instances"][0]["type"] = "Preprint"
        bad[3]["instances"][0]["refereed"] = "unknown"
        bad[4]["instances"][0]["accessRight"] = {"label": "OPEN", "code": "closed"}
        bad[5]["instances"][0]["publicationDate"] = "2017-01-01"
        bad[6]["authors"][0]["rank"] = True
        bad[7]["pids"][1]["value"] = "PMID 2"
        bad[8]["instances"].append({"type": "Preprint"})
        bad[9]["pids"] = []
        bad[10]["instances"].append({"error": "bad record"})
        out, _ = self.run_with(self.query, lambda _: result(bad + [item(11)]))
        self.assertEqual(out.retained, 1)
        trace = read(out.directory / "capture/discovery.json")
        self.assertEqual(len(trace["unresolved_references"]), len(bad))
        self.assertEqual(len(trace["candidates"]), 1)
        self.assertEqual(read(out.report.parent / "literature_records.json")[0]["doi"], "10.1234/lab11")
        with (out.report.parent / "import_issues.csv").open(encoding="utf-8-sig", newline="") as stream:
            rows = list(csv.DictReader(stream))
        self.assertEqual(len(rows), len(bad))
        self.assertTrue(all(row["问题"] != "未能导入" for row in rows))
        self.assertEqual(rows[0]["问题"], "多个 DOI")
        self.assertEqual(rows[0]["DOI"], "")
        self.assertEqual(rows[0]["待核对 DOI"], "10.1234/lab0 | 10.2345/other")
        self.assertEqual(rows[0]["平台编号"], bad[0]["id"])
        self.assertEqual(rows[2]["问题"], "版本待核对")
        self.assertIn("开放期刊", rows[3]["问题"])
        self.assertIn("另查题名", rows[3]["下一步"])
        self.assertIn("多个 DOI", out.report.read_text(encoding="utf-8"))

    def test_same_doi_notice_from_graph_also_blocks_other_index(self):
        base = article("1001", item()["mainTitle"], doi="10.1234/lab1")
        query = search.prepare("machine learning", crossref=False, openaire=True)
        for danger in (dict(item(), mainTitle="Correction: Machine learning study 1"),
                       dict(item(), isRetracted=True), dict(item(), instances=[{"type": "Retraction"}])):
            out, _ = self.run_with(query, lambda u: result([danger]) if u.startswith(oa.BASE) else page(rows=[base]))
            self.assertEqual(out.retained, 0)
            self.assertEqual(read(out.report.parent / "run_manifest.json")["counts"]["review_ready"], 0)
            with (out.report.parent / "import_issues.csv").open(encoding="utf-8-sig", newline="") as stream:
                notices = list(csv.DictReader(stream))
            self.assertTrue(notices)
            self.assertTrue(all("暂停引用" in notice["下一步"] for notice in notices))

    def test_reversed_full_names_need_matching_citation_and_every_contributor(self):
        graph = item()
        graph["authors"] = [dict(fullName="Fox, Ana", rank=1), dict(fullName="Chan-Lee, Paul", rank=2)]
        publisher = {"DOI": "10.1234/lab1", "title": [graph["mainTitle"]], "type": "journal-article",
                     "ISSN": ["1234-5679"], "container-title": ["Test Journal"], "volume": "3", "page": "10-13",
                     "issued": {"date-parts": [[2023]]},
                     "author": [dict(given="Ana", family="Fox"), dict(given="Paul", family="Chan-Lee")]}
        query = search.prepare("machine learning", europepmc=False, openaire=True)

        def run(other):
            out, _ = self.run_with(query, lambda u: result([graph]) if u.startswith(oa.BASE)
                                   else crossref_page([other]))
            return out.report.parent

        directory = run(publisher)
        paper, = read(directory / "literature_records.json")
        self.assertEqual(paper["authors"], ["Ana Fox", "Paul Chan-Lee"])
        self.assertEqual(paper["review_status"], "pending")
        self.assertNotEqual(paper["identity_status"], "verified")
        self.assertEqual(paper["pmid"], "1001")
        audit = read(directory / "discovery_provenance.json")
        self.assertEqual(audit["candidates"][0]["provider_representation_fields"], ["authors"])
        self.assertIn("Fox, Ana", json.dumps(audit["observations"]))
        first, second = publisher["author"]
        for changes in (dict(author=[first, dict(second, given="P.")]),
                        dict(author=[first, dict(second, family="Lee-Chan")]),
                        dict(author=[first, dict(second, suffix="Jr.")]), dict(author=[second, first]),
                        dict(author=[first, dict(second, given="Pablo")]), dict(page=""), dict(volume=""),
                        dict(type="posted-content"), dict(ISSN=[]), dict(page="10-14")):
            with self.subTest(changes=changes):
                path = run(dict(publisher, **changes))
                with self.assertRaisesRegex(ValueError, "没有可选"):
                    access_batch.catalog(path.parent)
                self.assertNotIn("provider_representation_fields",
                                 read(path / "discovery_provenance.json")["candidates"][0])

    def test_complete_graph_names_can_align_with_a_matching_doaj_byline(self):
        from tests.test_doaj_keyword import entry, result as doaj_page
        graph = item()
        graph["authors"] = [dict(fullName="Fox, Ana", rank=1), dict(fullName="Chan, Paul", rank=2)]
        query = search.prepare("machine learning", europepmc=False, crossref=False, openaire=True, doaj=True)
        for names, match in ((("Ana Fox", "Paul Chan"), True), (("A. Fox", "Paul Chan"), False),
                             (("Ana Fox", "Paul Wong"), False), (("Paul Chan", "Ana Fox"), False)):
            data = entry(year="2023", author=[dict(name=n) for n in names],
                         journal=dict(title="Test Journal", volume="3", issns=["1234-5679"]),
                         identifier=[dict(type="doi", id="10.1234/lab1"), dict(type="eissn", id="1234-5679")])
            output, _ = self.run_with(query, lambda u: result([graph]) if u.startswith(oa.BASE)
                                      else doaj_page([data]))
            with self.subTest(names=names):
                if match:
                    self.assertEqual(len(access_batch.catalog(output.directory).choices), 1)
                else:
                    with self.assertRaisesRegex(ValueError, "没有可选"):
                        access_batch.catalog(output.directory)

    def test_graph_title_display_needs_the_complete_same_citation(self):
        from tests.test_doaj_keyword import entry, result as doaj_page
        graph = item()
        graph.update(mainTitle="Study on machine learning",
                     authors=[dict(fullName="Ana Fox", rank=1), dict(fullName="Paul Chan", rank=2)])
        graph["container"]["iss"] = "2"
        authors = [dict(name="Ana Fox"), dict(name="Paul Chan")]
        journal = dict(title="Test Journal", volume="3", number="2", issns=["1234-5679"])
        article = entry(title="\ufeffStudy on machine learning.", year="2023", author=authors, journal=journal,
                        identifier=[dict(type="doi", id="10.1234/lab1"), dict(type="eissn", id="1234-5679")])
        publisher = {"DOI": "10.1234/lab1", "title": ["Study on machine learning"], "type": "journal-article",
                     "ISSN": ["1234-5679"], "container-title": ["Test Journal"], "volume": "3", "issue": "2",
                     "page": "10-13", "issued": {"date-parts": [[2023]]}, "source": "Crossref",
                     "author": [dict(given="Ana", family="Fox"), dict(given="Paul", family="Chan")]}

        def run(changes, work=None):
            query = search.prepare("machine learning", europepmc=False, crossref=work is not None,
                                   openaire=True, doaj=True)
            row = dict(article, bibjson=dict(article["bibjson"], **changes))
            output, _ = self.run_with(query, lambda url: result([graph]) if url.startswith(oa.BASE)
                                      else crossref_page([work]) if "crossref.org" in url else doaj_page([row]))
            return output.report.parent

        for work in (None, publisher):
            with self.subTest(publisher=bool(work)):
                path = run({}, work)
                paper, = read(path / "literature_records.json")
                self.assertEqual(paper["authors"], ["Ana Fox", "Paul Chan"])
                self.assertEqual(paper["review_status"], "pending")
                self.assertNotEqual(paper["identity_status"], "verified")
                audit = read(path / "discovery_provenance.json")
                self.assertEqual(audit["candidates"][0]["provider_representation_fields"], ["title"])
                self.assertIn(article["bibjson"]["title"], [x["observation"]["payload"]["title"]
                                                           for x in audit["observations"]])
        for changes in (dict(title="Study on Machine learning."), dict(title="Study on machine-learning."),
                        dict(title="Study on machine learning.."), dict(title="Study on machine learning 2."),
                        dict(author=authors[::-1]), dict(author=[authors[0], dict(name="P. Chan")]),
                        dict(journal=dict(journal, number="4")), dict(journal=dict(journal, title="Other Journal")),
                        dict(start_page=""), dict(end_page=""), dict(year="2022")):
            with self.subTest(changes=changes):
                self.assertEqual(read(run(changes) / "literature_records.json"), [])
        for changes in (dict(type="posted-content"), dict(title=["Study on machine learning", "part two"]),
                        dict(author=[publisher["author"][0], dict(given="Paul", family="Chan", suffix="II")])):
            with self.subTest(changes=changes):
                self.assertEqual(read(run({}, dict(publisher, **changes)) / "literature_records.json"), [])

    def test_med_punctuation_requires_full_author_and_locator_match(self):
        base = article("1001", item()["mainTitle"] + ".", doi="10.1234/lab1", pmid="1001",
                       pubYear="2023", pageInfo="10-13", journalInfo={"volume": "3",
                       "journal": {"title": "Test Journal", "issn": "1234-5679"}},
                       authorList={"author": [{"firstName": "Ana", "lastName": "Fox",
                                               "fullName": "Fox A", "initials": "A"}]})
        query = search.prepare("machine learning", crossref=False, openaire=True)
        def run(graph):
            out, _ = self.run_with(query, lambda u: result([graph]) if u.startswith(oa.BASE) else page(rows=[base]))
            return out
        for bad in (dict(item(), authors=[{"rank": 1, "fullName": "Ari Fox"}]),
                    dict(item(), authors=[{"rank": 1, "fullName": "A Fox"}]),
                    dict(item(), publicationDate="2024-01-01"),
                    dict(item(), container=dict(item()["container"], vol="5")),
                    dict(item(), mainTitle="Machine learning study −1"),
                    dict(item(), mainTitle="Machine learning study 1?")):
            with self.subTest(graph=bad):
                self.assertEqual(run(bad).retained, 0)
        both = run(item())
        self.assertEqual(both.retained, 1)
        paper, = read(both.report.parent / "literature_records.json")
        self.assertEqual(paper["authors"], ["Ana Fox"])
        self.assertEqual(paper["review_status"], "pending")

    def test_bad_headers_bad_items_and_incomplete_pages_fail_closed(self):
        clean = result([item()])
        for bad in (dict(clean, errors=[]), dict(clean, status="error"), dict(clean, results="wrong"),
                    result([dict(item(), id="bad")]), result([dict(item(), bestAccessRight={})]),
                    result([item()], total=2), result([item()], total=True), result([], total=-1),
                    result([], n=True), result([], size=True), result([dict(item(), type="dataset")])):
            with self.assertRaises(ValueError):
                oa.parse_page(bad, 1, 20, None)
        self.assertEqual(oa.parse_page(result([]), 1, 20, None), ([], 0))
        query = search.prepare("machine learning", openalex=True, openaire=True, europepmc=False, crossref=False)
        out, _ = self.run_with(query, lambda u: result([], total=3) if u.startswith(oa.BASE) else alex_page())
        self.assertEqual((out.checked, out.total, out.retained, out.retryable), (1, 2, 1, 0))

    def test_combined_query_order_and_429_retry_only_missing_requests(self):
        query = search.prepare("machine learning\nvision", openaire=True, openalex=True, europepmc_open_extra=True)
        def response(url):
            if url.startswith(oa.BASE):
                return NetworkError("wait", status=429)
            if "api.openalex.org" in url:
                return alex_page([])
            return crossref_page([]) if "crossref.org" in url else page()
        out, sent = self.run_with(query, response)
        self.assertEqual(len(sent), 9)
        resume = search.from_folder(out.directory)
        self.assertEqual(len(resume.outgoing()), 2)
        self.assertTrue(all(url.startswith(oa.BASE) for url in resume.outgoing()))
        complete, calls = self.run_with(resume, lambda _: result([]))
        self.assertEqual(calls, list(resume.outgoing()))
        self.assertEqual(complete.checked, 10)

    def test_continuation_rejects_repeated_products_changed_counts_and_unknown_parameters(self):
        first, _ = self.run_with(self.query, lambda _: result([item(i) for i in range(20)], total=21))
        second = search.next_page(first.directory)
        self.assertEqual(list(second.outgoing()), [oa.url("machine learning", 20, 2)])
        ok, _ = self.run_with(second, lambda _: result([item(20)], total=21, n=2))
        self.assertEqual(ok.retained, 21)
        for wrong in (result([dict(item(20), id=item(3)["id"])], n=2, total=21),
                      result([item(20)], total=22, n=2), result([item(20)], total=21, n=1)):
            failed, _ = self.run_with(second, lambda _: wrong)
            self.assertEqual((failed.checked, failed.retained), (0, 20))
        index = ok.directory / "capture/responses.json"
        rows = read(index)
        rows[-1]["url"] += "&token=other"
        index.write_text(json.dumps(rows), encoding="utf-8")
        with self.assertRaises(ValueError):
            search.from_folder(ok.directory)

    def test_cli_respects_the_three_page_limit(self):
        plan = discovery.build_plan(keyword_topic(["machine learning"]), [], [], discovery.Budgets(page_size=1),
                                    sources=["openaire"])
        fake = FakeClient(lambda u: result([item(len(fake.urls))], n=len(fake.urls), size=1, total=50))
        details = discovery.execute(plan, self.root / "run", client=fake, online=True)
        self.assertEqual(len(fake.urls), 3)
        self.assertEqual(details["coverage"][0]["reason"], "openaire_page_limit")
