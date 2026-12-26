"""Guard the existing PDF downloader as well as the separate reading workflow."""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from litsearch.article_ids import IdentifierIssue
from litsearch.models import IDENTIFIER_CONFLICT, Record
from litsearch.net import NetworkError, Response
from litsearch.pdfs import add_candidate_pdf_urls, download_pdfs
from tests.test_access_integrity import object_url
from tests.test_open_access import DOI, PMC, TITLE, manifest

FILE = "https://pmc-oa-opendata.s3.amazonaws.com/PMC123.1/PMC123.1.pdf"
DIRECT = "https://publisher.example.org/download.pdf"
OTHER = "https://publisher.example.org/another.pdf"
DATA = b"%PDF-1.7\n" + b"X" * 1400
CC = "https://creativecommons.org/licenses/by/4.0/"


def crossref(**changes):
    data = {"DOI": DOI, "title": [TITLE], "license": [{"URL": CC, "content-version": "vor"}],
            "link": [{"URL": DIRECT, "content-type": "application/pdf", "content-version": "vor"}]}
    return {"status": "ok", "message": {**data, **changes}}


def unpay(**changes):
    loc = {"url_for_pdf": OTHER, "version": "publishedVersion", "license": "cc-by"}
    return {"doi": DOI, "title": TITLE, "is_oa": True, "best_oa_location": loc, "oa_locations": [loc], **changes}


class DiscoverySafetyTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.home = Path(folder.name)

    def client(self, cr=None, oa=None, inventory=None):
        def lookup(url, *, timeout):
            if "tools/idconv" in url:
                return {"records": [{"doi": DOI, "pmcid": PMC}]}
            if url.startswith("https://api.crossref.org"):
                return cr or {}
            if url.startswith("https://api.unpaywall.org"):
                return oa or {}
            if url.endswith("PMC123.1.json") and inventory:
                return inventory
            raise NetworkError("failed confidential-marker")
        client = Mock()
        client.get_json.side_effect = lookup
        client.get_bytes.side_effect = lambda url, **kw: Response(DATA, "application/pdf", url, 200)
        return client

    def test_existing_pmcid_saves_lookup_and_reader_pages_never_consume_a_file_slot(self):
        record = Record(TITLE, doi=DOI, pmcid=PMC, pdf_urls=[
            "https://pmc.ncbi.nlm.nih.gov/articles/PMC123/pdf/",
            "https://www.ncbi.nlm.nih.gov/pmc/articles/PMC123/pdf/test.pdf",
            "https://pmc.ncbi.nlm.nih.gov./articles/PMC123/", DIRECT])
        client = self.client()
        with patch("litsearch.pdfs._pdf_rejection_reason", return_value=""):
            events = download_pdfs([record], self.home, client=client, email="", max_urls_per_record=1)
        self.assertFalse(any("tools/idconv" in c.args[0] for c in client.get_json.call_args_list))
        self.assertEqual([c.args[0] for c in client.get_bytes.call_args_list], [DIRECT])
        self.assertNotIn("confidential-marker", str([e.to_dict() for e in events]))
        self.assertEqual(record.pdf_identity_status, "matched")

    def test_provider_checksum_is_checked_before_pdf_matching(self):
        for i, expected in enumerate((DATA, b"wrong inventory")):
            with self.subTest(i=i), patch("litsearch.pdfs._pdf_rejection_reason", return_value="") as check:
                rec = Record(TITLE, doi=DOI)
                client = self.client(inventory=dict(manifest(), pdf_url=object_url("pdf", expected)))
                d = self.home / str(i)
                events = download_pdfs([rec], d, client=client, email="")
                self.assertEqual(check.call_count, int(not i))
                self.assertEqual([x.args[0] for x in client.get_bytes.call_args_list], [FILE])
                self.assertEqual(sum("PMC123.1.json" in c.args[0] for c in client.get_json.call_args_list), 1)
                self.assertEqual(bool(rec.pdf_file), not i)
                if i:
                    self.assertFalse(list(d.rglob("*.pdf")))
                    self.assertTrue(any("校验" in e.message for e in events))

    def test_stale_unverified_open_data_url_cannot_reenter_the_download_queue(self):
        for changed in (None, dict(manifest(), is_retracted=True), dict(manifest(), doi="10.1234/other")):
            with self.subTest(changed=bool(changed)):
                client = self.client(inventory=changed)
                record = Record(TITLE, doi=DOI, pmcid=PMC, pdf_urls=[FILE, FILE + "?untrusted=1"])
                download_pdfs([record], self.home, client=client, email="")
                client.get_bytes.assert_not_called()

    def test_crossref_and_unpaywall_must_identify_same_open_published_work(self):
        rec = Record(TITLE, doi=DOI)
        client = self.client(crossref(), unpay())
        add_candidate_pdf_urls(rec, client=client, email="person@example.org")
        self.assertCountEqual(rec.pdf_urls, [DIRECT, OTHER])
        for kw in ({"DOI": "10.1000/other"}, {"title": ["Other title"]}, {"license": []},
                   {"update-to": [{"type": "retraction"}]}, {"error": "bad"}, {"link": [{"URL": None}]},
                   {"link": [{"URL": DIRECT, "content-version": "am"}]},
                   {"link": [{"URL": "http://localhost/one.pdf", "content-version": "vor"}]}):
            rec = Record(TITLE, doi=DOI)
            add_candidate_pdf_urls(rec, client=self.client(crossref(**kw)), email="")
            self.assertEqual(rec.pdf_urls, [], kw)
        for kw in ({"doi": "10.1000/other"}, {"title": "Wrong article"}, {"is_oa": 1}, {"error": "timeout"},
                   {"best_oa_location": {"url_for_pdf": OTHER, "version": "acceptedVersion"}, "oa_locations": []}):
            rec = Record(TITLE, doi=DOI)
            add_candidate_pdf_urls(rec, client=self.client(oa=unpay(**kw)), email="person@example.org")
            self.assertEqual(rec.pdf_urls, [], kw)

    def test_positive_publication_holds_stop_otherwise_working_download_links(self):
        for i, (change, registry, attrs) in enumerate([
                ({"is_retracted": True}, None, {}), ({"doi": "10.1234/wrong"}, None, {}),
                ({"title": "Unrelated publication"}, None, {}),
                ({}, crossref(**{"update-to": [{"type": "retraction", "DOI": "10.1234/old"}]}), {}),
                ({}, None, {"identity_status": "verified_updates_unknown"}),
                ({}, None, {"source_notices": [{"source": "openalex", "type": "retraction flag"}]}),
                ({}, None, {"processing_warnings": [IDENTIFIER_CONFLICT]})]):
            record = Record(TITLE, doi=DOI, pmcid=PMC, pdf_urls=[OTHER], **attrs)
            client = self.client(cr=registry, inventory={**manifest(), **change})
            with self.subTest(i=i):
                events = download_pdfs([record], self.home / str(i), client=client, email="", include_landing=True)
                client.get_bytes.assert_not_called()
                client.get_text.assert_not_called()
                self.assertIn(OTHER, record.pdf_urls)
                self.assertTrue(any(e.stage == "pdf_discovery" and e.status == "rejected" for e in events))

    def test_openalex_only_proposes_explicitly_open_published_files(self):
        from litsearch.sources import record_from_openalex

        good = dict(pdf_url=DIRECT, is_oa=True, version="publishedVersion", is_published=True)
        item = dict(doi=DOI, title=TITLE, is_retracted=False, open_access={"is_oa": True},
                    best_oa_location=good, primary_location=good, locations=[good])
        self.assertEqual(record_from_openalex(item, "test").pdf_urls, [DIRECT])
        with self.assertRaises(IdentifierIssue):
            record_from_openalex(dict(item, is_retracted=0), "test")
        for change in ({"is_retracted": True}, {"open_access": {"is_oa": False}},
                       {"open_access": {"is_oa": 1}}, {"open_access": None}):
            self.assertFalse(record_from_openalex({**item, **change}, "test").pdf_urls)
        for change in ({"is_oa": False}, {"is_published": 1}, {"version": "acceptedVersion"},
                       {"error": "incomplete"}, {"pdf_url": ["wrong type"]}):
            bad = {**good, **change}
            row = dict(item, best_oa_location=bad, primary_location=bad, locations=[bad])
            self.assertFalse(record_from_openalex(row, "test").pdf_urls)

    def test_rejected_download_redacts_query_in_every_audit_field(self):
        record = Record(TITLE, doi=DOI, pmcid=PMC, pdf_urls=[DIRECT + "?token=confidential-marker"])
        with patch("litsearch.pdfs._pdf_rejection_reason", return_value="invalid PDF"):
            events = download_pdfs([record], self.home, client=self.client(), email="")
        self.assertNotIn("confidential-marker", str([e.to_dict() for e in events]))

    def test_provider_failure_messages_do_not_expose_requests(self):
        rec = Record(TITLE, doi=DOI)
        client = Mock()
        client.get_json.side_effect = NetworkError("diagnostic contains confidential-marker")
        events = add_candidate_pdf_urls(rec, client=client, email="sample@example.org")
        self.assertTrue(events)
        self.assertNotIn("confidential-marker", str([e.to_dict() for e in events]))
        self.assertNotIn("sample@", str([e.to_dict() for e in events]))

    def test_existing_pmcid_and_conflicting_doi_never_select_the_wrong_file(self):
        record = Record(TITLE, doi=DOI, pmid="456")
        client = self.client(inventory=manifest())
        client.get_json.side_effect = [{"records": [{"doi": DOI, "pmcid": PMC, "pmid": 123}]}, {}, manifest()]
        add_candidate_pdf_urls(record, client=client, email="")
        self.assertEqual(record.pmcid, "")
        self.assertEqual(record.pdf_urls, [])
