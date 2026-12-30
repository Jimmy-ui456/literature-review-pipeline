"""Behavior of each open reading route with identical synthetic identifiers."""
from __future__ import annotations

import copy
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

from litsearch.access_checks import AccessIssue, publication
from litsearch.access_sources import current_version, europe_id, oai_article, resolve_id
from litsearch.models import Record
from litsearch.net import NetworkError
from litsearch.open_access import plos_file, retrieve
from tests.test_access_integrity import object_url, response, with_meta
from tests.test_open_access import DOI, PMC, TITLE, XML, manifest

OAI = (b'<OAI-PMH xmlns="http://www.openarchives.org/OAI/2.0/">'
       b'<request verb="GetRecord" identifier="oai:pubmedcentral.nih.gov:123" metadataPrefix="pmc">'
       b'https://pmc.ncbi.nlm.nih.gov/api/oai/v1/mh/</request>'
       b'<GetRecord><record><header><identifier>oai:pubmedcentral.nih.gov:123</identifier>'
       b'<setSpec>pmc-open</setSpec></header><metadata>'
       + XML.replace(b"<article ", b'<article xmlns="https://jats.nlm.nih.gov/ns/archiving/1.4/" ')
       + b'</metadata></record></GetRecord></OAI-PMH>')


def versions(*items):
    return {"status": "ok", "records": [{"doi": DOI, "pmcid": PMC, "requested-id": PMC,
                                         "versions": list(items)}]}


def version(n, active):
    return {"doi": DOI, "pmcid": f"{PMC}.{n}", "current": active}


def independent_metadata(**changes):
    row = dict(id="301", pmid="301", doi=DOI, pmcid=PMC, title=TITLE, source="MED",
               fullTextIdList={"fullTextId": [PMC]}, isOpenAccess="Y", inEPMC="Y", inPMC="Y",
               authMan="N", nihAuthMan="N", epmcAuthMan="N", publicationStatus="epublish", license="cc by",
               pubTypeList={"pubType": ["Journal Article"]})
    row.update(changes)
    return dict(hitCount=1, resultList={"result": [row]},
                request=dict(queryString=f'DOI:"{DOI}"', cursorMark="*", pageSize=2, resultType="core", synonym=False))


ALTERNATE = OAI.replace(b'</article-meta>', b'<article-id pub-id-type="pmcid-ver">PMC123.1</article-id>'
                        b'<article-id pub-id-type="pmid">301</article-id>'
                        b'<permissions><license xmlns:xlink="http://www.w3.org/1999/xlink" '
                        b'xlink:href="https://creativecommons.org/licenses/by/4.0/"/></permissions></article-meta>')


class PublicRouteTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.out = Path(temp.name) / "reading"
        self.rec = Record(TITLE, doi=DOI, pmcid=PMC)
        self.client = Mock()
        self.client.get_json.return_value = {**manifest(), "xml_url": object_url("xml", XML)}
        self.client.request.return_value = response(XML)

    def test_oai_binds_open_set_request_header_and_article(self):
        self.client.request.return_value = response(OAI)
        info = retrieve(self.rec, self.client, self.out, provider="oai")
        self.assertEqual(info["platform"], "PMC OAI-PMH")
        self.assertEqual((self.out / "oai.xml").read_bytes(), OAI)
        self.assertIn(b"<article ", (self.out / "article.xml").read_bytes())
        self.assertEqual(self.client.request.call_count, 1)
        self.assertIn("metadataPrefix=pmc", self.client.request.call_args.args[0])
        self.assertEqual(json.loads((self.out / "access.json").read_text("utf-8")), info)

    def test_oai_no_records_with_broken_envelopes(self):
        pub = publication(manifest(), self.rec, PMC)
        for bad in (OAI.replace(b"gov:123", b"gov:124", 1),
                    OAI.replace(b"gov:123</identifier>", b"gov:124</identifier>"),
                    OAI.replace(b"<header>", b'<header status="deleted">'),
                    OAI.replace(b"pmc-open", b"unrelated"),
                    OAI.replace(b"</record>", b"</record><record/>"),
                    OAI.replace(b"</GetRecord>", b"</GetRecord><error/>"),
                    OAI.replace(b"/1.4/", b"/foreign/"),
                    OAI.replace(b"metadataPrefix=", b"attribute="),
                    OAI.replace(b"<body>", b'<body xmlns="">')):
            with self.subTest(case=bad[:51]), self.assertRaises(AccessIssue):
                oai_article(bad, pub)

    def test_oai_after_service_failure_but_not_after_identifier_conflict(self):
        self.client.request.side_effect = [NetworkError("timeout"), NetworkError("failed", status=500), response(OAI)]
        info = retrieve(self.rec, self.client, self.out)
        self.assertEqual(info["platform"], "PMC OAI-PMH")
        self.assertEqual([x["status"] for x in info["attempts"]],
                         ["matched", "unconfirmed", "unconfirmed", "matched"])
        self.client.reset_mock()
        other = XML.replace(DOI.encode(), b"10.1000/other")
        self.client.get_json.return_value["xml_url"] = object_url("xml", other)
        self.client.request.side_effect = [response(other), response(XML)]
        result = retrieve(self.rec, self.client, self.out.with_name("blocked"))
        self.assertEqual(result["reason"], "identifier_conflict")
        self.assertEqual(self.client.request.call_count, 1)

    def test_empty_and_error_pages_cannot_fabricate_a_resolution(self):
        self.rec.pmcid = ""
        item = {"title": TITLE, "pmcid": PMC, "doi": DOI, "isOpenAccess": "Y"}
        data = {"hitCount": 1, "resultList": {"result": [item]}}
        self.assertEqual(europe_id(data, self.rec), PMC)
        for obj in ({"hitCount": True}, {"errors": ["timeout"]}, {"resultList": []},
                    {"resultList": {"result": [item, item]}}, {"hitCount": "1"}):
            with self.subTest(obj=obj), self.assertRaises(AccessIssue):
                europe_id({**data, **obj}, self.rec)
        for extra in ({"doi": "10.1000/other"}, {"title": "unrelated"}, {"isOpenAccess": "N"},
                      {"fullTextIdList": {"fullTextId": ["PMC321"]}}, {"errorCode": 9},
                      {"id": "5", "source": "MED", "pmid": "4"}, {"pmid": 4}):
            bad = {"hitCount": 1, "resultList": {"result": [{**item, **extra}]}}
            with self.subTest(extra=extra), self.assertRaises(AccessIssue):
                europe_id(bad, self.rec)
        with self.assertRaisesRegex(AccessIssue, "未匹配"):
            resolve_id({"records": [{"doi": DOI, "requested-id": DOI, "status": "error",
                                    "errmsg": "Identifier not found in PMC"}]}, self.rec)

    def test_one_temporary_inventory_outage_needs_two_independent_sources(self):
        self.client.get_json.side_effect = [NetworkError("outage", category="http", status=503), independent_metadata()]
        self.client.request.return_value = response(ALTERNATE)
        result = retrieve(self.rec, self.client, self.out, include_pdf=True)
        self.assertEqual(result["platform"], "PMC OAI-PMH")
        self.assertEqual((result["pmcid"], result["pmid"], result["version"]), (PMC, "301", 1))
        self.assertEqual([a["stage"] for a in result["attempts"]], ["manifest", "publication_check", "article"])
        self.assertFalse(result["manifest_verified"])
        self.assertNotIn("manifest", result)
        self.assertIn("www.ebi.ac.uk", result["metadata_source"])
        self.assertEqual((self.out / "oai.xml").read_bytes(), ALTERNATE)
        self.assertEqual(result["pdf"]["status"], "unavailable")

    def test_existing_identifier_query_is_not_sent_twice_during_outage(self):
        self.rec.pmcid = ""
        self.client.get_json.side_effect = [{"records": []}, independent_metadata(), NetworkError("t", category="timeout")]
        self.client.request.return_value = response(ALTERNATE)
        result = retrieve(self.rec, self.client, self.out)
        self.assertEqual(result["platform"], "PMC OAI-PMH")
        self.assertEqual(self.client.get_json.call_count, 3)
        self.assertEqual(sum("www.ebi.ac.uk" in c.args[0] for c in self.client.get_json.call_args_list), 1)

    def test_do_not_work_around_inventory_holds_or_explicit_refusals(self):
        for i, data in enumerate([NetworkError("denied", status=403), NetworkError("limited", status=429),
                                  NetworkError("invalid", category="invalid_json"),
                                  dict(manifest(), is_retracted=True), dict(manifest(), is_pmc_openaccess=False),
                                  dict(manifest(), license_code=""), dict(manifest(), is_retracted="no"),
                                  dict(manifest(), doi="10.2222/other")]):
            with self.subTest(i):
                self.client.get_json.side_effect = [data]
                result = retrieve(self.rec, self.client, self.out / str(i))
                self.assertEqual(result["status"], "unavailable")
                self.assertNotIn("publication_check", [a["stage"] for a in result["attempts"]])
                self.client.request.assert_not_called()
        self.client.get_json.side_effect = [dict(manifest(), is_manuscript=True),
                                            versions(version(1, False), version(2, True)),
                                            NetworkError("t", category="timeout")]
        result = retrieve(self.rec, self.client, self.out / "v2")
        self.assertFalse(result["files"])
        self.client.request.assert_not_called()

    def test_journal_cannot_override_a_known_version_hold_or_refusal(self):
        self.rec.doi = "10.1371/journal.pone.0123456"
        history = versions(version(1, False), version(2, True))
        history["records"][0]["doi"] = self.rec.doi
        for row in history["records"][0]["versions"]:
            row["doi"] = self.rec.doi
        for i, items in enumerate((
            [dict(manifest(), doi=self.rec.doi, is_manuscript=True), history,
             NetworkError("timeout", category="timeout")],
            [NetworkError("limited", category="http", status=429)],
            [NetworkError("forbidden", category="http", status=403)],
            [NetworkError("bad request", category="http", status=400)],
        )):
            with self.subTest(i=i):
                self.client.reset_mock()
                self.client.get_json.side_effect = items
                result = retrieve(self.rec, self.client, self.out / str(i))
                self.assertFalse(result["files"])
                self.assertEqual(self.client.get_json.call_count, len(items))
                self.client.request.assert_not_called()

    def test_do_not_switch_after_a_checksum_conflict(self):
        self.client.request.side_effect = [response(XML + b" "), response(XML)]
        result = retrieve(self.rec, self.client, self.out)
        self.assertEqual(result.get("reason"), "checksum_mismatch")
        self.assertFalse(result["files"])
        self.client.request.assert_called_once()

    def test_weak_or_conflicting_backup_metadata_never_triggers_an_xml_download(self):
        changes = [dict(id="302"), dict(license="cc by-nc"), dict(inEPMC="N"), dict(inPMC="N"),
                   dict(authMan="Y"), dict(nihAuthMan=None), dict(publicationStatus="aheadofprint"),
                   dict(fullTextIdList={}), dict(pubTypeList={}), dict(source="PPR"),
                   dict(pubTypeList={"pubType": ["Journal Article", "letter"]}),
                   dict(commentCorrectionList={"commentCorrection": [{"type": "retraction in"}]})]
        examples = [independent_metadata(**change) for change in changes]
        examples += [dict(independent_metadata(), request={}), dict(independent_metadata(), hitCount=0)]
        for i, data in enumerate(examples):
            with self.subTest(i):
                self.client.get_json.side_effect = [NetworkError("t", category="timeout"), data]
                result = retrieve(self.rec, self.client, self.out / str(i))
                self.assertFalse(result["files"])
                self.client.request.assert_not_called()

    def test_alternate_article_itself_must_identify_same_published_version_and_rights(self):
        for i, xml in enumerate([OAI, ALTERNATE.replace(b"301", b"302"),
                                 ALTERNATE.replace(b"PMC123.1", b"PMC123.2"),
                                 ALTERNATE.replace(b"pmcid-ver", b"other"),
                                 ALTERNATE.replace(b"/by/", b"/by-nc/"),
                                 ALTERNATE.replace(b"pmc-open", b"closed"),
                                 ALTERNATE.replace(b"pmc.ncbi.nlm.nih.gov", b"example.org")]):
            with self.subTest(i):
                self.client.get_json.side_effect = [NetworkError("t", category="timeout"), independent_metadata()]
                self.client.request.return_value = response(xml)
                result = retrieve(self.rec, self.client, self.out / str(i))
                self.assertFalse(result["files"])
                self.assertEqual(result["status"], "unavailable")

    def test_version_lookup_needs_one_current_published_version(self):
        self.assertEqual(current_version(versions(version(1, False), version(2, True)), self.rec, PMC), 2)
        for items in ((version(1, True), version(2, True)), (version(1, False),),
                      (version(1, False), version(1, True)), (version(2, 1),),
                      ({**version(2, True), "pmcid": "PMC124.2"},),
                      ({**version(2, True), "doi": "10.1000/other"},),
                      ({**version(2, True), "mid": "NIHMS123"},), (None,)):
            with self.subTest(items=items), self.assertRaises(AccessIssue):
                current_version(versions(*items), self.rec, PMC)

    def test_only_confirmed_version_can_be_used_after_404(self):
        alternate = with_meta(b'<article-id pub-id-type="pmcid-ver">PMC123.2</article-id>')
        info = {**manifest(), "version": 2, "xml_url": object_url("xml", alternate).replace(".1", ".2")}
        self.client.get_json.side_effect = [NetworkError("missing", status=404),
                                            versions(version(1, False), version(2, True)), info]
        self.client.request.return_value = response(alternate)
        report = retrieve(self.rec, self.client, self.out)
        self.assertEqual(report["version"], 2)
        self.assertTrue(report["source"].endswith("/PMC123.2/PMC123.2.xml"))
        self.assertTrue(report["manifest"].endswith("/PMC123.2/PMC123.2.json"))

    def test_explicitly_selected_route_does_not_silently_switch(self):
        self.client.request.side_effect = NetworkError("failed", status=500)
        info = retrieve(self.rec, self.client, self.out, provider="europepmc")
        self.assertEqual(info["status"], "unavailable")
        self.assertEqual(self.client.request.call_count, 1)
        self.assertIn("www.ebi.ac.uk", self.client.request.call_args.args[0])
        self.assertFalse((self.out / "reading.txt").exists())
        with self.assertRaises(ValueError):
            retrieve(self.rec, self.client, self.out.parent / "bad", provider="https://example.invalid")

    def test_plos_only_article_uses_doi_without_pmc_identifier(self):
        self.rec.doi = "10.1371/journal.pcbi.1010000"
        self.rec.pmcid = ""
        original = copy.deepcopy(self.rec)
        cc = (b'<permissions><license xmlns:xlink="http://www.w3.org/1999/xlink" '
              b'xlink:href="https://creativecommons.org/licenses/by/4.0/"/></permissions>')
        body = with_meta(cc).replace(DOI.encode(), self.rec.doi.encode()).replace(
            b'<article-id pub-id-type="pmcid">PMC123</article-id>', b'')
        self.client.request.return_value = response(body)
        info = retrieve(self.rec, self.client, self.out)
        self.assertEqual(info["platform"], "PLOS")
        self.assertIn("/ploscompbiol/", info["source"])
        self.assertEqual(info["pmcid"], "")
        self.assertFalse(info["manifest_verified"])
        self.client.get_json.assert_not_called()
        self.assertEqual(original, self.rec)
        self.assertEqual(plos_file("10.1371/journal.pone.001", "other&id=10.1"), "")
        self.assertEqual(plos_file("10.1371/journal.unknown.0001", "printable"), "")
