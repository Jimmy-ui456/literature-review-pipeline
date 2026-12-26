"""A public identifier lookup may suggest a PMC copy, but cannot authorize it."""
from __future__ import annotations

import copy
from dataclasses import replace
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from litsearch import access_openaire as lookup
from litsearch.access_batch import catalog
from litsearch.access_checks import AccessIssue, manifest_url
from litsearch.access_transport import _endpoint
from litsearch.models import Record
from litsearch.net import NetworkError
from litsearch.open_access import retrieve
from tests.test_access_batch import save
from tests.test_access_integrity import LICENSE, response, with_meta
from tests.test_open_access import DOI, PMC, TITLE, manifest
from tests.test_openaire_keyword import item, result


RECORD = Record(TITLE, doi=DOI, journal="Test Journal", authors=["Ana Fox"], year="2023",
                volume="3", standard_numbers=["1234-5679"])
IDS = (b'<article-id pub-id-type="pmid">1001</article-id>'
       b'<article-id pub-id-type="pmcid-ver">PMC123.1</article-id>')
ARTICLE = with_meta(IDS + LICENSE.replace(b"by-nc-nd", b"by"))


def graph():
    product = item()
    product["pids"][0]["value"] = DOI
    product["pids"].append({"scheme": "pmc", "value": PMC})
    product["mainTitle"] = TITLE
    title, = product["instances"]
    title.update(pids=product["pids"][:1], license="CC BY")
    med = dict(type="Article", collectedFrom={"key": "opendoar____::8b6dd7db9af49e67306feb59a8bdc52c",
                                              "value": "Europe PubMed Central"},
               pids=product["pids"][1:], alternateIdentifiers=product["pids"][:1],
               accessRight=product["bestAccessRight"], urls=["https://pubmed.ncbi.nlm.nih.gov/1001"])
    product["instances"].append(med)
    return result([product], size=2)


def non_open(right):
    data = graph()
    product, = data["results"]
    product["bestAccessRight"] = right
    journal, med = product["instances"]
    if right is None:
        journal.pop("accessRight")
    else:
        journal["accessRight"] = right.copy()
    med.pop("accessRight")
    return data


CLOSED = {"code": "c_14cb", "label": "CLOSED"}


class GraphTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.parent = Path(tmp.name)

    def test_dblp_missing_serial_needs_independent_registration_before_pmc(self):
        from tests.test_access_scielo import registry
        citation = replace(RECORD, title=TITLE + ".", pages="10-13", issue="2", standard_numbers=[],
                           publication_types=["journal-article"], source_ids=["dblp:journals/demo/Ana2023"])
        original = copy.deepcopy(citation)
        work = registry()
        work["message"].update({"title": [TITLE], "DOI": DOI, "URL": "https://doi.org/" + DOI, "prefix": "10.1000",
                                "author": [{"given": "Ana", "family": "Fox"}], "publisher": "Sample publisher",
                                "container-title": [RECORD.journal], "issued": {"date-parts": [[2023]]},
                                "volume": "3", "issue": "2", "page": "10-13"})
        self.assertTrue(lookup.supported(citation))
        route = lookup.registry_url(DOI)
        self.assertTrue(route and _endpoint(route))
        for bad in (route + "?key=1", route + "#", route + "/foo", route.replace("https://", "http://")):
            self.assertFalse(_endpoint(bad))
        for change in (dict(volume=""), dict(issue=""), dict(pages=""), dict(source_ids=[]),
                       dict(publication_types=["proceedings-article"]), dict(source_ids=["dblp:journals/corr/name"])):
            self.assertFalse(lookup.supported(replace(citation, **change)))
        with self.assertRaises(AccessIssue):
            lookup.match(graph(), citation)
        c = Mock()
        c.get_json.side_effect = [graph(), work, dict(manifest(ARTICLE), pmid=1001)]
        c.request.return_value = response(ARTICLE)
        report = retrieve(citation, c, self.parent / "registered", provider="openaire")
        self.assertEqual([q.args[0] for q in c.get_json.call_args_list], [lookup.url(DOI), route, manifest_url(PMC)])
        self.assertEqual(report["status"], "matched_pending_review")
        self.assertEqual(report["serial_confirmation"]["registry"], route)
        self.assertEqual(citation, original)
        save(self.parent / "search/screen", [citation.to_dict()])
        self.assertIn("api.crossref.org", catalog(self.parent / "search").select([1], provider="openaire").preview())

        for i, change in enumerate(({"license": []}, {"update-to": []}, {"relation": {"is-preprint-of": [{}]}},
                                    {"ISSN": ["2076-3921"]}, {"member": ""}, {"issue": "4"}, {"page": "12"},
                                    {"container-title": ["Other Journal"]}, {"title": [TITLE + "?"]},
                                    {"author": [{"given": "Anna", "family": "Fox"}]})):
            client = Mock()
            revised = copy.deepcopy(work)
            revised["message"].update(change)
            client.get_json.side_effect = [graph(), revised]
            with self.subTest(change=change):
                result = retrieve(citation, client, self.parent / f"invalid-{i}", provider="openaire")
                self.assertFalse(result["files"])
                self.assertNotIn("serial_confirmation", result)
                self.assertEqual(client.get_json.call_count, 2)
                client.request.assert_not_called()
        self.assertEqual(citation, original)
        for i, reply in enumerate(({"error": "unavailable"}, {"header": {}, "results": []})):
            client = Mock()
            client.get_json.return_value = reply
            self.assertFalse(retrieve(citation, client, self.parent / f"none-{i}", provider="openaire")["files"])
            client.get_json.assert_called_once()

    def test_only_one_exact_public_identifier_in_the_query(self):
        url = lookup.url(DOI)
        self.assertTrue(_endpoint(url))
        for bad in ("", "10.1234/x|PMC123", "10.1234/a,b", "10.1234/a:open", "10.1234/a&size=200",
                    "10.1234/a%7Cb", "10.1234/a/../b", "10.1234/a//b", "10.1234/a?key=1"):
            self.assertFalse(lookup.url(bad))
        for other in (url + "&api_key=x", url + "#", url.replace("pid", "title"),
                      url.replace("page_size=2", "page_size=10"), url.replace("%2F", "%2Fother%7C"),
                      url.replace("openaire.eu", "openaire.eu.invalid")):
            self.assertFalse(_endpoint(other), other)
        with self.assertRaises(AccessIssue):
            lookup.match(graph(), Record(TITLE, doi=DOI))

    def test_checks_graph_cardinality_identity_open_status_and_each_instance(self):
        link = lookup.match(graph(), RECORD)
        self.assertEqual((link.pmcid, link.pmid), (PMC, "1001"))
        for change in ({"year": "2022"}, {"title": "Another title"}, {"journal": "Other"},
                       {"issue": "20", "volume": "5"}, {"authors": ["Other Author"]},
                       {"pmcid": "PMC333"}, {"pmid": "2222"}, {"standard_numbers": ["2076-3921"]}):
            with self.subTest(change=change), self.assertRaises(AccessIssue):
                lookup.match(graph(), replace(RECORD, **change))
        with self.assertRaises(AccessIssue):
            lookup.match(result(graph()["results"] * 2, size=2), RECORD)
        for change in ({"error": True}, {"header": {"numFound": True, "page": 1, "pageSize": 2}},
                       {"results": []}, {"results": None}, {"message": "partial"}):
            with self.subTest(change=change), self.assertRaises(AccessIssue):
                lookup.match({**graph(), **change}, RECORD)
        for target, change in (("product", {"retracted": True}), ("product", {"type": "dataset"}),
                               ("product", {"alternateIdentifiers": [{"scheme": "PMCID", "value": "PMC124"}]}),
                               ("product", {"bestAccessRight": None}), ("product", {"authors": []}),
                               ("product", {"pids": [{"scheme": "doi", "value": DOI}]}),
                               ("med", {"collectedFrom": {}}), ("med", {"type": "Preprint"}),
                               ("med", {"urls": ["https://pubmed.ncbi.nlm.nih.gov/1002"]}),
                               ("med", {"alternateIdentifiers": [{"scheme": "doi", "value": "10.5555/other"}]}),
                               ("med", {"pids": [{"scheme": "pmc", "value": PMC}]}),
                               ("med", {"accessRight": {"label": "OPEN", "code": "closed"}}),
                               ("journal", {"isRetracted": True}), ("journal", {"license": None}),
                               ("journal", {"refereed": "nonPeerReviewed"}), ("journal", {"error": True}),
                               ("journal", {"alternateIdentifiers": [{"scheme": "pmid", "value": "3456"}]})):
            data = graph()
            product, = data["results"]
            journal, med = product["instances"]
            {"product": product, "med": med, "journal": journal}[target].update(change)
            with self.subTest(target=target, change=change), self.assertRaises(AccessIssue):
                lookup.match(data, RECORD)

    def test_pid_lookup_distinguishes_closed_from_unspecified_without_retrieving(self):
        from litsearch import access_report, openaire_keyword

        for right, code, explanation in ((CLOSED, "not_open", "未标为开放"),
                                         (None, "access_unknown", "未提供开放状态")):
            with self.subTest(code=code):
                data = non_open(right)
                with self.assertRaises(ValueError):
                    openaire_keyword.parse_page(data, 1, 2, None)
                client = Mock()
                client.get_json.return_value = data
                report = retrieve(RECORD, client, self.parent / code, provider="openaire", include_pdf=True)
                self.assertEqual(report["status"], "unavailable")
                self.assertEqual(report["reason"], code)
                self.assertEqual(report["pdf"]["reason"], code)
                self.assertEqual(report["attempts"][-1]["reason"], code)
                self.assertIn(explanation, access_report.reason(code))
                self.assertFalse(report["files"])
                self.assertNotIn("identifier_evidence", report)
                self.assertEqual(client.get_json.call_count, 1)
                client.request.assert_not_called()

    def test_absent_secondary_id_is_not_a_conflicting_id(self):
        data = non_open(None)
        product, = data["results"]
        product["pids"] = product["pids"][:1]
        product["instances"] = product["instances"][:1]
        chosen = replace(RECORD, pmid="1001")
        for values, code in (([], "identifier_incomplete"), (["1002"], "identifier_conflict"),
                             (["1001"], "access_unknown")):
            product["pids"] = product["pids"][:1] + [dict(scheme="pmid", value=v) for v in values]
            with self.subTest(values=values):
                with self.assertRaises(AccessIssue) as error:
                    lookup.match(data, chosen)
                self.assertEqual(error.exception.code, code)

    def test_batch_explains_an_unspecified_index_without_a_download(self):
        from litsearch import access_batch

        save(self.parent / "search/screen", [RECORD.to_dict()])
        selected = catalog(self.parent / "search").select([1], provider="openaire", include_pdf=True)
        client = Mock()
        client.get_json.return_value = non_open(None)
        with patch.object(access_batch, "ReadingClient", return_value=client):
            saved = access_batch.run(selected, self.parent, online=True)
        self.assertEqual(saved.checked, 0)
        for name in ["index.html", "access.csv"]:
            self.assertIn("未提供开放状态", (saved.directory / name).read_text(encoding="utf-8"))
        self.assertEqual(client.get_json.call_count, 1)
        client.request.assert_not_called()

    def test_pid_lookup_never_uses_closed_status_to_mask_conflicts_or_errors(self):
        for level, change, expected in (
                ("response", {"message": "partial"}, "invalid_metadata"),
                ("header", {"numFound": 2}, "invalid_metadata"),
                ("product", {"type": "dataset"}, "invalid_metadata"),
                ("product", {"bestAccessRight": {"code": "c_abf2", "label": "CLOSED"}}, "invalid_metadata"),
                ("product", {"bestAccessRight": {**CLOSED, "error": True}}, "invalid_metadata"),
                ("product", {"mainTitle": "Title mismatch"}, "title_conflict"),
                ("product", {"isRetracted": True}, "notice"),
                ("journal", {"type": "Correction"}, "notice"),
                ("journal", {"error": True}, "invalid_metadata"),
                ("journal", {"accessRight": {"label": "OPEN", "code": "c_abf2"}}, "invalid_metadata"),
                ("journal", {"pids": [{"scheme": "doi", "value": "10.5555/other"}]}, "identifier_conflict"),
                ("med", {"alternateIdentifiers": [{"scheme": "pmid", "value": "111"}]}, "identifier_conflict")):
            data = non_open(CLOSED)
            product, = data["results"]
            journal, med = product["instances"]
            {"response": data, "header": data["header"], "product": product,
             "journal": journal, "med": med}[level].update(change)
            with self.subTest(level=level, change=change):
                with self.assertRaises(AccessIssue) as error:
                    lookup.match(data, RECORD)
                self.assertEqual(error.exception.code, expected)

    def test_source_and_files_checked_before_any_success(self):
        original = copy.deepcopy(RECORD)
        for i, (change, body) in enumerate((({"is_retracted": True}, ARTICLE), ({"pmid": 1002}, ARTICLE),
                                            ({"license_code": "CC BY-ND"}, ARTICLE), ({"version": 2}, ARTICLE),
                                            ({"xml_url": "invalid"}, ARTICLE), ({}, with_meta(IDS)),
                                            ({}, ARTICLE.replace(IDS, b"")), ({}, ARTICLE.replace(b"123.1", b"123.2")),
                                            ({}, ARTICLE.replace(b"1001", b"1002")), ({"title": "Other"}, ARTICLE))):
            c = Mock()
            c.get_json.side_effect = [graph(), {**manifest(body), "pmid": 1001, **change}]
            c.request.return_value = response(body)
            report = retrieve(RECORD, c, self.parent / str(i), provider="openaire", include_pdf=True)
            self.assertFalse(report["files"])
            self.assertNotIn("identifier_evidence", report)
            self.assertEqual(c.get_json.call_count, 2)
            self.assertLessEqual(c.request.call_count, 1)
        self.assertEqual(original, RECORD)

    def test_unavailable_resolvers_can_fall_back_but_never_override_a_notice(self):
        blocked = NetworkError("paused", category="provider_paused")
        c = Mock()
        c.get_json.side_effect = [blocked] * 3 + [graph(), dict(manifest(ARTICLE), pmid=1001)]
        c.request.return_value = response(ARTICLE)
        report = retrieve(RECORD, c, self.parent / "automatic")
        self.assertEqual(report.get("identifier_evidence"), "openaire_manifest_xml")
        self.assertEqual(report["pmcid"], PMC)
        self.assertEqual(report["status"], "matched_pending_review")
        self.assertEqual(report["platform"], "PMC Open Data")
        self.assertEqual([a.args[0] for a in c.get_json.call_args_list][-2:], [lookup.url(DOI), manifest_url(PMC)])
        self.assertEqual(RECORD.pmid, "")
        self.assertEqual(RECORD.pmcid, "")
        for i, problem in enumerate(({"records": [{"doi": "10.5555/other", "pmcid": PMC}]},
                                     NetworkError("stopped", category="cancelled"))):
            c = Mock()
            c.get_json.side_effect = [problem]
            report = retrieve(RECORD, c, self.parent / f"held-{i}")
            self.assertFalse(report["files"])
            self.assertEqual(c.get_json.call_count, 1)
        c = Mock()
        c.get_json.side_effect = [blocked] * 3
        report = retrieve(replace(RECORD, source_ids=["OpenAIRE:doi_dedup___::" + "b"*32]), c,
                          self.parent / "already-queried")
        self.assertEqual(c.get_json.call_count, 3)
        self.assertFalse(report["files"])

    def test_batch_explains_what_is_sent_and_what_supplied_the_publication(self):
        from litsearch import access_batch

        save(self.parent / "search/screen", [RECORD.to_dict()])
        cat = catalog(self.parent / "search")
        self.assertIn("api.openaire.eu", cat.select([1]).preview())
        chosen = cat.select([1], provider="openaire")
        self.assertIn("api.openaire.eu", chosen.preview())
        self.assertNotIn("www.ebi.ac.uk", chosen.preview())
        self.assertNotIn(TITLE, chosen.preview())
        self.assertNotIn("api.openaire.eu", cat.select([1], provider="pmc").preview())
        c = Mock()
        c.get_json.side_effect = [graph(), dict(manifest(ARTICLE), pmid=1001)]
        c.request.return_value = response(ARTICLE)
        with patch.object(access_batch, "ReadingClient", return_value=c):
            saved = access_batch.run(chosen, self.parent, online=True)
        self.assertEqual(saved.checked, 1)
        view = saved.report.read_text(encoding="utf-8")
        self.assertIn("OpenAIRE Graph", view)
        self.assertIn("PMC Open Data", view)
        self.assertEqual(c.get_json.call_count, 2)
