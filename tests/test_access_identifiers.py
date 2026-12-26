"""The MED and PMC views of one article can appear as two distinct search hits."""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

from litsearch.access_checks import AccessIssue
from litsearch.access_sources import europe_id
from litsearch.models import Record
from litsearch.open_access import retrieve
from tests.test_access_integrity import object_url, response
from tests.test_open_access import DOI, PMC, TITLE, XML, manifest


class EuropePmcTests(unittest.TestCase):
    def setUp(self):
        self.record = Record(TITLE, doi=DOI, pmid="12345678")
        self.med = dict(id=self.record.pmid, pmid=self.record.pmid, source="MED", title=TITLE + ".", doi=DOI,
                        isOpenAccess="N")
        self.pmc = dict(id=PMC, pmcid=PMC, source="PMC", title=TITLE, isOpenAccess="Y",
                        fullTextIdList={"fullTextId": [PMC]})
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name)

    def page(self, *rows):
        return {"hitCount": len(rows), "resultList": {"result": list(rows)}}

    def test_complementary_hits_are_a_hint_requiring_manifest_confirmation(self):
        for i, rows in enumerate(((self.med, self.pmc), (self.pmc, self.med))):
            page = self.page(*rows)
            self.assertEqual(europe_id(page, self.record), PMC)
            for pmid, success in ((12345678, True), (12345679, False), (None, False)):
                client = Mock()
                item = dict(manifest(), xml_url=object_url("xml", XML))
                if pmid is not None:
                    item["pmid"] = pmid
                client.get_json.side_effect = [{"records": []}, page, item]
                client.request.return_value = response(XML)
                report = retrieve(self.record, client, self.path / f"{i}-{pmid}")
                self.assertEqual(report["status"] == "matched_pending_review", success)
                self.assertEqual(client.request.call_count, int(success))

    def _separate_entries(self):
        common = dict(authMan="N", nihAuthMan="N", epmcAuthMan="N", authorString="Chan B, Diaz K.",
                      pubTypeList={"pubType": ["Journal Article"]}, pubYear="2023", firstPublicationDate="2023-01-05")
        med = dict(self.med, **common, publicationStatus="epublish", inPMC="N", inEPMC="N")
        pmc = dict(self.pmc, **common, inPMC="Y", inEPMC="Y", license="cc by")
        query = dict(queryString=f'DOI:"{DOI}"', resultType="core", cursorMark="*", pageSize=2, synonym=False)
        return dict(self.page(med, pmc), request=query)

    def _lookup(self, data, folder, *, pmid=12345678, xml=XML, inventory=None):
        client = Mock()
        receipt = dict(manifest(), pmid=pmid, xml_url=object_url("xml", xml))
        client.get_json.side_effect = [{"records": []}, data, receipt if inventory is None else inventory]
        client.request.return_value = response(xml)
        record = Record(TITLE, doi=DOI, year="2023")
        before = record.to_dict()
        report = retrieve(record, client, self.path / folder)
        self.assertEqual(record.to_dict(), before)
        return report, client

    def test_doi_only_pair_needs_full_query_manifest_and_xml_confirmation(self):
        data = self._separate_entries()
        ids = b'<article-id pub-id-type="pmid">12345678</article-id>'
        version = f'<article-id pub-id-type="pmcid-ver">{PMC}.1</article-id>'.encode()
        xml = XML.replace(b"<title-group>", ids + version + b"<title-group>")
        for i in range(2):
            report, client = self._lookup(data, f"paired{i}", xml=xml)
            self.assertEqual(report["status"], "matched_pending_review")
            self.assertEqual((report["pmid"], report["pmcid"]), ("12345678", PMC))
            self.assertTrue(report["manifest_verified"])
            self.assertEqual(report["identifier_evidence"], "europe_pair_manifest_xml")
            self.assertEqual(client.get_json.call_count, 3)
            self.assertEqual(client.request.call_count, 1)
            data["resultList"]["result"].reverse()
        for i, bad in enumerate((XML, xml.replace(ids, b""), xml.replace(ids, ids + ids),
                                 xml.replace(b"12345678", b"12345677"), xml.replace(version, b""),
                                 xml.replace(version, version.replace(b".1", b".2")))):
            report, _ = self._lookup(data, f"bad-xml{i}", xml=bad)
            self.assertFalse(report["files"])
            self.assertNotIn("identifier_evidence", report)
            self.assertIn(report["reason"], ("identifier_conflict", "version_conflict"))
        for i, value in enumerate((12345677, None)):
            report, client = self._lookup(data, f"bad-manifest{i}", pmid=value, xml=xml)
            client.request.assert_not_called()
            self.assertNotIn("identifier_evidence", report)
            self.assertFalse(report["files"])
        report, client = self._lookup(data, "outage", inventory=TimeoutError())
        client.request.assert_not_called()
        self.assertFalse(report["files"])

    def test_doi_only_pair_never_uses_a_title_match_by_itself(self):
        for i, (part, edits) in enumerate((
            ("request", {"queryString": 'DOI:"10.5555/other"'}), ("request", {"pageSize": 2.0}),
            ("request", {"synonym": True}), (0, {"authorString": "Different authors"}),
            (0, {"publicationStatus": "aheadofprint"}), (0, {"pubYear": "2024"}),
            (0, {"id": "20"}), (0, {"title": "Unrelated"}), (1, {"inEPMC": "N"}),
            (1, {"authorString": None}), (1, {"epmcAuthMan": "Y"}), (1, {"pmid": "7"}),
            (1, {"firstPublicationDate": "2023-01-06"}), (1, {"pubTypeList": {"pubType": ["Letter"]}}),
            (1, {"commentCorrectionList": {"commentCorrection": [{"type": "Retraction of"}]}}),
        )):
            with self.subTest(part=part, edits=edits):
                data = self._separate_entries()
                obj = data["request"] if part == "request" else data["resultList"]["result"][part]
                obj.update(edits)
                report, client = self._lookup(data, f"reject{i}")
                self.assertEqual(client.get_json.call_count, 2)
                client.request.assert_not_called()
                self.assertFalse(report["files"])

    def test_never_join_conflicting_ambiguous_or_incomplete_hits(self):
        bad = [
            (self.med, self.med), (self.pmc, self.pmc), (self.med, self.pmc, self.pmc),
            (self.med, {**self.pmc, "pmid": "2"}), ({**self.med, "doi": ""}, self.pmc),
            ({**self.med, "id": "4"}, self.pmc), (self.med, {**self.pmc, "title": "Wrong"}),
            (self.med, {**self.pmc, "doi": "10.5555/other"}),
            ({**self.med, "pmcid": "PMC124"}, self.pmc), (self.med, {**self.pmc, "isOpenAccess": "N"}),
            (self.med, {**self.pmc, "source": "PPR"}), ({**self.med, "error": "timeout"}, self.pmc),
            (self.med, {**self.pmc, "fullTextIdList": {"fullTextId": [PMC, "PMC124"]}}),
        ]
        for rows in bad:
            with self.subTest(rows=rows), self.assertRaises(AccessIssue):
                europe_id(self.page(*rows), self.record)
        with self.assertRaises(AccessIssue):
            europe_id(self.page(self.med, self.pmc), Record(TITLE, doi=DOI))

    def test_publication_notice_blocks_all_routes_even_without_pmcid(self):
        for update in ({"commentCorrectionList": {"commentCorrection": [{"type": "Retraction of"}]}},
                       {"pubTypeList": {"pubType": ["Retracted Publication"]}},
                       {"commentCorrectionList": {"error": "timeout"}},
                       {"pubTypeList": {"pubType": ["Preprint"]}}):
            for rows in (({**self.med, **update},), (self.med, {**self.pmc, **update})):
                with self.subTest(update=update, n=len(rows)), self.assertRaises(AccessIssue) as caught:
                    europe_id(self.page(*rows), self.record)
                self.assertIn(caught.exception.code, ("notice", "retracted", "not_article"))
