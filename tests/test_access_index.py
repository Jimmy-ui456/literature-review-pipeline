"""Only the final, open article file from a recognized journal can count."""
from __future__ import annotations

import copy
import hashlib
import importlib.util
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

from litsearch.access_checks import AccessIssue
from litsearch.access_index import alex_work, alex_url
from litsearch.models import Record
from litsearch.net import NetworkError
from litsearch.open_access import retrieve
from tests.test_open_access import DOI, PMC, TITLE, XML, manifest
from tests.test_access_integrity import object_url, response
from tests.test_pdf_regions import make_pdf


JOURNAL_DOI = "10.3897/rrpharmacology.8.55002"
JOURNAL = "https://rrpharmacology.ru/article/55002/download/pdf/"
SECOND = "https://rrpharmacology.ru/index.php/journal/article/download/42/105"
RIGHTS = "This is an open access article under the Creative Commons Attribution License (CC BY 4.0)."


def index(doi=JOURNAL_DOI, url=JOURNAL):
    resolver = "https://doi.org/" + doi
    work = "https://openalex.org/W8911"
    return {"id": work, "ids": {"openalex": work, "doi": resolver}, "doi": resolver,
            "title": TITLE, "type": "article", "is_retracted": False, "open_access": {"is_oa": True},
            "locations": [{"id": "doi:" + doi, "landing_page_url": resolver, "is_oa": True,
                           "version": "publishedVersion", "license": "cc-by",
                           "is_accepted": True, "is_published": True, "pdf_url": url,
                           "license_id": "https://openalex.org/licenses/cc-by",
                           "source": {"type": "journal", "id": "https://openalex.org/S2010"}}]}


def alternate(data):
    primary = data["locations"][0]
    return {**copy.deepcopy(primary), "id": "pmh:oai:ojs2.ojs:article/42",
            "landing_page_url": "https://rrpharmacology.ru/index.php/journal/article/view/42", "pdf_url": SECOND}


def article_pdf(doi=JOURNAL_DOI, title=TITLE, license_line=RIGHTS, flag="", short=False):
    def page(p):
        p.setFont("Helvetica", 9)
        for y, text in enumerate((title, "DOI: " + doi, flag, "Abstract", license_line)):
            p.drawString(30, 704 - y * 20, text)
        for i in range(26):
            p.drawString(30, 573 - i * 19, f"Data collection and analysis in sample {i} " * 2)

    def body(p):
        p.setFont("Helvetica", 10)
        for i in range(30):
            p.drawString(30, 690 - i * 17, f"Results and measurements in remaining sample {i}. " * 2)
    return make_pdf([page] if short else [page, body])


class AccessIndexTests(unittest.TestCase):
    def setUp(self):
        self.rec = Record(TITLE, doi=JOURNAL_DOI)
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)

    def test_record_must_identify_one_published_work(self):
        self.assertTrue(alex_url("10.5555/test?x#param").endswith(
            "test%3Fx%23param?select=id,doi,title,ids,type,is_retracted,open_access,locations"))
        data = index()
        for change in ({"doi": DOI}, {"ids": {"doi": DOI}}, {"title": "Another article"}, {"status": "error"},
                       {"is_retracted": True}, {"is_retracted": 0}, {"is_retracted": None}, {"type": []},
                       {"open_access": {"is_oa": "True"}}, {"locations": "https://evil.example"},
                       {"locations": [None]}, {"locations": [{"errors": ["no"]}]}, {"type": "preprint"},
                       {"id": "https://openalex.org/W123"}, {"title": "Retraction: " + TITLE}):
            with self.subTest(change=change), self.assertRaises(AccessIssue):
                alex_work({**data, **change}, self.rec)

    def test_location_must_bind_the_doi_license_version_and_origin(self):
        data = index()
        first = data["locations"][0]
        self.assertEqual([x.url for x in alex_work(data, self.rec).files], [JOURNAL])
        for extra in ({"id": "doi:" + DOI}, {"landing_page_url": "https://doi.org/" + DOI},
                      {"is_oa": "yes"}, {"license": "cc-by-nc"}, {"license": None}, {"license_id": "other"},
                      {"version": "submittedVersion"}, {"source": []}, {"is_published": 1},
                      {"is_accepted": False}, {"source": {"type": "repository", "id": "https://openalex.org/S12"}},
                      {"pdf_url": "https://link.springer.com/content/pdf/10.1007/xxx.pdf"},
                      {"pdf_url": JOURNAL.replace("55002", "55003")}, {"pdf_url": JOURNAL + "?key=secret"},
                      {"pdf_url": JOURNAL.replace(".ru/", ".ru.bad.test/")}, {"pdf_url": "http://localhost"},
                      {"pdf_url": JOURNAL.replace("https:", "http:")}, {"pdf_url": []}):
            with self.subTest(change=extra):
                candidate = {**data, "locations": [{**first, **extra}]}
                self.assertEqual(alex_work(candidate, self.rec).files, ())
        self.assertEqual(alex_work({**data, "open_access": {"is_oa": False}}, self.rec).files, ())

    def test_a_second_location_requires_same_source_and_matching_publication_id(self):
        data = index()
        extra = alternate(data)
        data["locations"].extend([extra, extra])
        self.assertEqual({f.url for f in alex_work(data, self.rec).files}, {JOURNAL, SECOND})
        for change in ({"source": dict(extra["source"], id="https://openalex.org/S222")},
                       {"landing_page_url": "https://rrpharmacology.ru/index.php/journal/article/view/44"},
                       {"id": "pmh:oai:ojs2.ojs:article/44"}, {"is_oa": False}):
            data["locations"][1:] = [{**extra, **change}]
            self.assertEqual(tuple(f.url for f in alex_work(data, self.rec).files), (JOURNAL,))

    def test_license_on_archived_file_requires_same_journal_and_article(self):
        doi = "10.37547/tajet/volume07issue01-17"
        prefix = "https://theamericanjournals.com/index.php/tajet/article/"
        url = prefix + "download/215/301/452"
        data = index(doi, url)
        landing = data["locations"][0]
        file = dict(landing, id="pmh:oai:ojs2.www.theamericanjournals.com:article/215",
                    landing_page_url=prefix + "view/215/301")
        landing.update(license=None, license_id=None, pdf_url=None, doi="https://doi.org/" + doi)
        data["locations"].append(file)
        rec = Record(TITLE, doi=doi)
        self.assertEqual([f.url for f in alex_work(data, rec).files], [url])
        for i, extra in ((0, {"license": "cc-by-nc"}), (0, {"doi": "https://doi.org/" + DOI}),
                         (0, {"source": dict(file["source"], is_suspected_hijacked=True)}),
                         (1, {"id": file["id"] + "1"}), (1, {"doi": "https://doi.org/" + DOI}),
                         (1, {"source": dict(file["source"], id="https://openalex.org/S3000")}),
                         (1, {"landing_page_url": prefix + "view/215/302"}),
                         (1, {"pdf_url": url.replace("/215/", "/999/")}), (1, {"license": None}),
                         (1, {"pdf_url": url + "?token=x"}), (1, {"version": "submittedVersion"})):
            with self.subTest(change=extra):
                altered = copy.deepcopy(data)
                altered["locations"][i].update(extra)
                self.assertFalse(alex_work(altered, rec).files)

    @unittest.skipUnless(importlib.util.find_spec("reportlab"), "PDF fixtures need reportlab")
    def test_space_in_repeated_journal_citation_needs_intact_header_and_rights(self):
        from litsearch.access_pdf import publisher_pdf
        doi = "10.37547/tajet/volume07issue01-17"
        rec = Record(TITLE, doi=doi)
        rights = "This work is licensed under a Creative Commons Attribution 4.0 International License (CC BY 4.0)."
        line = "Cite This Article: https://doi.org/" + doi.replace("volume", "V olume")
        notes = []
        raw = article_pdf(doi=doi, flag=line, license_line=rights)
        self.assertEqual(publisher_pdf(raw, rec, journal_notes=notes), 2)
        self.assertEqual(len(notes), 1)
        for header, text, license_line in ((doi[:-1], line, rights), (doi, line + "1", rights),
                                           (doi, line.replace("Cite This Article:", ""), rights),
                                           (doi, line + " 10.1234/other", rights),
                                           (doi, line, rights + " All rights reserved."), (doi, line, "")):
            with self.subTest(header=header, text=text), self.assertRaises(AccessIssue):
                publisher_pdf(article_pdf(doi=header, flag=text, license_line=license_line), rec, journal_notes=[])

    def test_pmc_hint_must_be_consistent_with_all_other_identifiers(self):
        data = index(DOI, None)
        rec = Record(TITLE, doi=DOI, pmid="5678")
        data["ids"].update(pmid="https://pubmed.ncbi.nlm.nih.gov/5678",
                           pmcid="https://www.ncbi.nlm.nih.gov/pmc/articles/123")
        data["locations"].append({"id": "pmh:oai:pubmedcentral.nih.gov:123"})
        self.assertEqual(alex_work(data, rec).pmcid, PMC)
        for extra in ({"pmcid": "https://localhost/PMC123"}, {"pmcid": "PMC234"},
                      {"pmid": "https://pubmed.ncbi.nlm.nih.gov/7778"}, {"pmid": 5678}):
            with self.subTest(change=extra), self.assertRaises(AccessIssue):
                alex_work({**data, "ids": {**data["ids"], **extra}}, rec)
        client = Mock()
        client.get_json.side_effect = [{"records": []}, {"hitCount": 0, "resultList": {"result": []}},
                                       data, dict(manifest(), pmid=5678, xml_url=object_url("xml", XML))]
        client.request.return_value = response(XML)
        result = retrieve(rec, client, self.root / "pmc")
        self.assertEqual(result["platform"], "PMC Open Data")
        self.assertEqual(result["pmcid"], PMC)
        self.assertEqual(result["index"]["source"], "OpenAlex")
        self.assertEqual(rec.pmcid, "")

    def test_metadata_access_never_counts_as_reading(self):
        client = Mock()
        client.get_json.side_effect = [NetworkError("failed"), {"hitCount": 0, "resultList": {"result": []}},
                                       index()]
        out = self.root / "one"
        result = retrieve(self.rec, client, out)
        self.assertEqual(result["status"], "unavailable")
        self.assertEqual(result["reason"], "publisher_pdf_available")
        self.assertEqual(result["files"], {})
        self.assertEqual(result["index"]["work"], "https://openalex.org/W8911")
        client.request.assert_not_called()

    @unittest.skipUnless(importlib.util.find_spec("reportlab"), "reportlab")
    def test_direct_publisher_checks_pdf_title_doi_body_and_printed_rights(self):
        for i, change in enumerate(({}, {"doi": DOI}, {"title": "Other paper"}, {"short": True},
                                    {"license_line": ""}, {"license_line": RIGHTS.replace("CC BY", "CC BY-ND")},
                                    {"flag": "Supplementary material"}, {"flag": "Retraction"},
                                    {"flag": "DOI: 10.1011/other"})):
            with self.subTest(change=change):
                data = article_pdf(**change)
                client = Mock()
                client.get_json.return_value = index()
                client.request.return_value = response(data)
                out = self.root / str(i)
                result = retrieve(self.rec, client, out, provider="publisher", include_pdf=True)
                self.assertEqual(client.get_json.call_count, 1)
                self.assertEqual(client.request.call_args.args[0], JOURNAL)
                self.assertEqual((out / "article.pdf").exists(), not change)
                self.assertEqual(result["status"] == "matched_pending_review", not change)
                self.assertEqual(json.loads((out / "access.json").read_bytes()), result)
                if not change:
                    self.assertFalse(result["manifest_verified"])
                    self.assertEqual(result["ai_status"], "pending")
                    self.assertEqual(result["files"]["article.pdf"]["sha256"], hashlib.sha256(data).hexdigest())
                    self.assertEqual(set(result["files"]), {"article.pdf"})
                    self.assertEqual(result["pdf"]["status"], "matched_pending_review")
                    self.assertFalse(result["pdf"]["inventory_verified"])
                else:
                    self.assertEqual(result["files"], {})

    def test_no_download_after_login_rate_limit_or_conflict(self):
        data = index()
        data["locations"].append(alternate(data))
        for code in (403, 429, 401):
            with self.subTest(code=code):
                client = Mock()
                client.get_json.return_value = data
                client.request.side_effect = NetworkError("do not retry", status=code)
                result = retrieve(self.rec, client, self.root / str(code), provider="publisher", include_pdf=True)
                self.assertEqual(client.request.call_count, 1)
                self.assertEqual(result["status"], "unavailable")
        client = Mock()
        client.get_json.side_effect = [{"records": []},
            {"hitCount": 1, "resultList": {"result": [dict(doi=DOI, title=TITLE)]}}, data]
        result = retrieve(self.rec, client, self.root / "bad", include_pdf=True)
        self.assertEqual(result["reason"], "identifier_conflict")
        self.assertEqual(client.get_json.call_count, 2)
        client.request.assert_not_called()

    @unittest.skipUnless(importlib.util.find_spec("reportlab"), "reportlab")
    def test_non_pmc_record_uses_open_journal_after_index_misses(self):
        data = index()
        data["locations"].append(alternate(data))
        client = Mock()
        client.get_json.side_effect = [{"records": []}, {"hitCount": 0, "resultList": {"result": []}}, data]
        client.request.side_effect = [NetworkError("unreachable", status=404), response(article_pdf())]
        out = self.root / "publisher"
        result = retrieve(self.rec, client, out, include_pdf=True)
        self.assertEqual(result["platform"], "Research Results in Pharmacology")
        self.assertEqual(result["attempts"][-1]["status"], "matched")
        self.assertEqual(result["attempts"][-2]["reason"], "not_found")
        self.assertEqual(len(result["attempts"]), 5)
        self.assertEqual(self.rec.identity_status, "unverified")
