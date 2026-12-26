"""Only a publisher-deposited VOR file can use the SciELO article licence."""
from __future__ import annotations

import importlib.util
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

from litsearch import access_scielo as sc
from litsearch.access_checks import AccessIssue
from litsearch.access_pdf import publisher_pdf
from litsearch.access_transport import _endpoint, reading_redirect
from litsearch.models import Record
from litsearch.open_access import retrieve
from tests.test_access_index import article_pdf
from tests.test_access_integrity import response
from tests.test_open_access import TITLE

DOI = "10.1590/1234-567920201234"
PID = "S1234-56792020000200012"
FILE = f"https://www.scielo.br/scielo.php?script=sci_pdf&pid={PID}&tlng=en"
FINAL = "https://www.scielo.br/j/abcd/a/abcdefgABCDEF1234567/?format=pdf&lang=en"


def registry():
    license_info = {"URL": "http://creativecommons.org/licenses/by/4.0/", "delay-in-days": 0,
                    "content-version": "vor", "start": {"date-parts": [[2020, 1, 1]],
                        "timestamp": 1577836800000, "date-time": "2020-01-01T00:00:00Z"}}
    link = {"content-type": "application/pdf", "content-version": "vor", "intended-application": "text-mining",
            "URL": FILE.replace("https:", "http:")}
    message = {"URL": "https://doi.org/" + DOI, "DOI": DOI, "prefix": "10.1590", "member": "530",
               "source": "Crossref", "type": "journal-article", "relation": {}, "title": [TITLE],
               "license": [license_info], "link": [link], "alternative-id": [PID], "ISSN": ["1234-5679"]}
    return {"status": "ok", "message-type": "work", "message": message}


class SciELOTests(unittest.TestCase):
    def setUp(self):
        self.paper = Record(TITLE, doi=DOI, standard_numbers=["1234-5679"])
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)

    def test_exact_https_endpoints_and_one_same_site_language_redirect(self):
        v = sc.publication(registry(), self.paper)
        self.assertEqual((v.doi, v.file, v.pid), (DOI, FILE, PID))
        self.assertTrue(_endpoint(v.registry))
        self.assertTrue(_endpoint(FILE))
        self.assertTrue(reading_redirect(FILE, FINAL))
        self.assertFalse(_endpoint(FINAL))
        self.assertFalse(reading_redirect(FINAL, FINAL))
        for link in (FILE.replace("https", "http"), FILE + "&session=other", FILE.replace("tlng=en", "tlng="),
                     FILE.replace("scielo.br", "scielo.br.other"), v.registry + "?email=other", v.registry + "/.."):
            self.assertFalse(_endpoint(link), link)
            self.assertFalse(reading_redirect(link, FINAL), link)
        for link in (FINAL.replace("en", "pt"), FINAL.replace("https:", "http:"), FINAL.replace("pdf", "html"),
                     FINAL.replace("www.", "api."), FINAL + "&s=1", FINAL + "#read", FINAL.replace("/j/", "/user/")):
            self.assertFalse(reading_redirect(FILE, link), link)

    def test_inconsistent_or_missing_publisher_proof_stops_before_file(self):
        license_info = registry()["message"]["license"][0]
        link = registry()["message"]["link"][0]
        bad = [{"DOI": "10.1590/other"}, {"alternative-id": ["wrong"]}, {"ISSN": [[]]},
               {"title": ["another study"]}, {"member": "99"}, {"type": "preprint"},
               {"relation": {"is-preprint-of": [{"id": "other"}]}}, {"update-to": []}, {"updated-by": {}},
               {"license": []}, {"license": [license_info, license_info]}, {"link": [link, link]},
               {"link": [dict(link, URL=FILE + "&cookie=bad")]},
               {"link": [dict(link, **{"intended-application": "similarity-checking"})]},
               {"link": [dict(link, **{"content-version": "am"})]},
               {"license": [dict(license_info, **{"content-version": "tdm"})]},
               {"license": [dict(license_info, **{"delay-in-days": True})]},
               {"license": [dict(license_info, URL="https://creativecommons.org/licenses/by-nd/4.0/")]},
               {"license": [dict(license_info, start={"date-parts": [[2099, 1, 1]], "timestamp": 4070908800000,
                                                       "date-time": "2099-01-01T00:00:00Z"})]}]
        for i, modifications in enumerate(bad):
            with self.subTest(modifications=modifications):
                data = registry()
                data["message"].update(modifications)
                client = Mock()
                client.get_json.return_value = data
                received = retrieve(self.paper, client, self.root / str(i), provider="scielo", include_pdf=True)
                self.assertEqual(received["status"], "unavailable")
                self.assertFalse(received["files"])
                client.request.assert_not_called()

    @unittest.skipUnless(importlib.util.find_spec("reportlab"), "reportlab")
    def test_verified_publication_still_requires_correct_full_pdf(self):
        for i, change in enumerate(({}, {"title": "Unrelated article"}, {"doi": "10.1234/wrong"},
                                    {"flag": "CC BY-NC 4.0"}, {"short": True}, {"flag": "All Rights Reserved"})):
            with self.subTest(change=change):
                client = Mock()
                client.get_json.return_value = registry()
                raw = article_pdf(**{"doi": DOI, "license_line": "", **change})
                client.request.return_value = response(raw)
                out = self.root / str(i)
                report = retrieve(self.paper, client, out, provider="scielo" if change else "auto", include_pdf=True)
                self.assertEqual(client.request.call_args.args[0], FILE)
                self.assertEqual((out / "article.pdf").is_file(), not change)
                if not change:
                    self.assertEqual(report["platform"], "SciELO Brasil")
                    self.assertFalse(report["pdf"]["printed_license"])
                    self.assertEqual(report["pdf"]["license_record"]["pid"], PID)
                    self.assertEqual((report["ai_status"], report["science_approval"]), ("pending", "none"))
                    with self.assertRaises(AccessIssue):
                        publisher_pdf(raw, self.paper, journal_notes=[])

    def test_not_an_automatic_download_when_pdf_is_unchecked(self):
        client = Mock()
        rec = retrieve(self.paper, client, self.root / "no", provider="scielo")
        self.assertFalse(rec["files"])
        client.request.assert_not_called()
        client.get_json.assert_not_called()
