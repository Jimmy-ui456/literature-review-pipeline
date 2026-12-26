"""An index line break is provisional until the original file confirms it."""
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


_NAME = "2-hydroxybenzoic acid: structure (E)-2"
_MARKED = "2-hy\u00addroxy\u00adbenzoic acid: structure (E)-2"
_INDEXED = _MARKED.replace("\u00ad", "-") + "."
_LICENSE = "https://creativecommons.org/licenses/by/2.0/uk/"
_RIGHTS = ('<permissions><license license-type="open-access" xmlns:xlink="http://www.w3.org/1999/xlink" '
           'xlink:href="http://creativecommons.org/licenses/by/2.0/uk/">'
           '<license_ref xmlns="http://www.niso.org/schemas/ali/1.0/" specific-use="textmining">'
           + _LICENSE + '</license_ref></license></permissions>')
_IDS = ('<article-id pub-id-type="pmid">12345678</article-id>'
        f'<article-id pub-id-type="pmcid-ver">{PMC}.1</article-id>')


def _xml(title=_MARKED, rights=_RIGHTS):
    return (XML.replace(TITLE.encode(), title.encode())
            .replace(b"<title-group>", (_IDS + "<title-group>").encode())
            .replace(b"</article-meta>", rights.encode() + b"</article-meta>"))


class LineBreakTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.record = Record(_NAME, doi=DOI, year="2013", volume="26", issue="9", pages="o1254-o1255",
                             authors=["Ana P. Fox"], standard_numbers=["1234-5679"])

    def index(self, **changes):
        row = dict(id="12345678", pmid="12345678", source="MED", doi=DOI, pmcid=PMC, title=_INDEXED,
                   isOpenAccess="Y", inPMC="Y", inEPMC="Y", authMan="N", nihAuthMan="N", epmcAuthMan="N",
                   license="cc by", pubTypeList={"pubType": ["Journal Article"]}, publicationStatus="epublish",
                   pubYear="2013", journalInfo=dict(volume="26", issue="Pt 9", journal=dict(issn="1234-5679")),
                   fullTextIdList={"fullTextId": [PMC]}, pageInfo="o1254-5",
                   authorList={"author": [dict(firstName="Ana P", lastName="Fox", initials="AP", fullName="Fox AP")]})
        query = dict(queryString=f'DOI:"{DOI}"', resultType="core", cursorMark="*", pageSize=2, synonym=False)
        return dict(hitCount=1, resultList={"result": [dict(row, **changes)]}, request=query)

    def lookup(self, case, *, page=None, xml=None, unavailable=False, **changes):
        client = Mock()
        xml = _xml() if xml is None else xml
        entry = dict(manifest(), title=_MARKED, pmid=12345678, xml_url=object_url("xml", xml))
        entry.update(changes)
        client.get_json.side_effect = [{"records": []}, page or self.index(), TimeoutError() if unavailable else entry]
        client.request.return_value = response(xml)
        before = self.record.to_dict()
        report = retrieve(self.record, client, self.root / case)
        self.assertEqual(before, self.record.to_dict())
        return report, client

    def test_requires_original_discretionary_break_positions_and_preserves_license(self):
        with self.assertRaises(AccessIssue):
            europe_id(self.index(), self.record)
        report, client = self.lookup("ok")
        self.assertEqual(report["status"], "matched_pending_review")
        self.assertEqual(report["identifier_evidence"], "europe_line_break_manifest_xml")
        self.assertEqual(report["title"], _NAME)
        self.assertEqual(report["license_url"], _LICENSE)
        self.assertEqual(report["pmid"], "12345678")
        self.assertEqual(report["license_code"], "CC BY")
        self.assertTrue(report["manifest_verified"])
        self.assertIsNone(report["human_review"])
        self.assertEqual((self.root / "ok/article.xml").read_bytes(), _xml())
        self.assertEqual(client.request.call_count, 1)

    def test_med_ascii_prime_is_provisional_and_requires_the_exact_literal_prime(self):
        self.record.title = "4,4′-" + _NAME
        marked = "4,4′-" + _MARKED
        page = self.index(title="4,4'-" + _INDEXED)
        report, _ = self.lookup("prime", page=page, title=marked, xml=_xml(marked))
        self.assertEqual(report.get("identifier_evidence"), "europe_line_break_manifest_xml")
        self.assertEqual(report["title"], self.record.title)
        for i, edit in enumerate(({"title": marked.replace("′", "'")}, {"xml": _xml(marked.replace("′", "'"))},
                                  {"xml": _xml(marked.replace("′", ""))})):
            options = dict(page=page, title=marked, xml=_xml(marked))
            report, _ = self.lookup(f"changed{i}", **{**options, **edit})
            self.assertFalse(report["files"])

    def test_never_infer_missing_primes_or_change_any_other_punctuation(self):
        from litsearch.access_sources import _marked_title

        for old, new in (("4,4-", "4,4′-"), ("4,4’-", "4,4′-"), ("4,4''-", "4,4′-"),
                         ("4,5'-", "4,4′-"), ("A'-", "A′-"), ("4' ", "4′ "), ("4′-", "4'-")):
            with self.subTest(old=old, new=new):
                self.assertEqual(_marked_title(old + _INDEXED, new + _NAME), "")
        self.assertEqual(_marked_title("4,4'-bipyridine", "4,4′-bipyridine"), "")

    def test_no_join_on_changed_science_or_ambiguous_metadata(self):
        for i, changes in enumerate((
            dict(title=_INDEXED.replace("2-hy", "2hy")), dict(title=_INDEXED.replace("(E)", "(Z)")),
            dict(title=_INDEXED.replace(")-2", ")2")), dict(title=_INDEXED.replace("acid", "acids")),
            dict(title=_INDEXED.replace("hy-", "hy−")), dict(title=_INDEXED.replace("2-hy", "3-hy")),
            dict(pubYear="2014"), dict(journalInfo=[]), dict(pageInfo="o1254-6"), dict(authorList={}),
            dict(authorList={"author": [dict(firstName="Ana P", lastName="Diaz")]}), dict(license="cc by-nc"),
            dict(pubTypeList={"pubType": ["Journal Article", "Letter"]}), dict(pubTypeList={"pubType": [None]}),
            dict(doi="10.1000/different"), dict(epmcAuthMan="Y"), dict(pmid="10000000"),
            dict(commentCorrectionList={"commentCorrection": [{"type": "Retraction of"}]}),
        )):
            with self.subTest(changes=changes):
                report, client = self.lookup(str(i), page=self.index(**changes))
                self.assertFalse(report["files"])
                client.request.assert_not_called()
                self.assertEqual(client.get_json.call_count, 2)

    def test_manifest_or_xml_cannot_be_substituted(self):
        for i, edits in enumerate((dict(title=_NAME), dict(title=_INDEXED), dict(pmid=12345679),
                                   dict(license_code="CC BY-NC"), dict(unavailable=True),
                                   dict(is_retracted=True), dict(title=_MARKED.replace("y\u00ad","y")))):
            with self.subTest(edits=edits):
                report, client = self.lookup(f"manifest{i}", **edits)
                self.assertFalse(report["files"])
                client.request.assert_not_called()
        for i, data in enumerate((_xml(_INDEXED), _xml(_NAME), _xml(_MARKED.replace("\u00ad", "-")),
                                  _xml().replace(b"12345678", b"12345677"), _xml(rights=""),
                                  _xml(rights=_RIGHTS.replace(_LICENSE, _LICENSE.replace("/uk/", "/us/"))),
                                  _xml(rights=_RIGHTS.replace(_LICENSE, _LICENSE.replace("2.0/uk", "4.0"))),
                                  _xml(rights=_RIGHTS.replace("/by/", "/by-nc/")))):
            with self.subTest(case=i):
                report, client = self.lookup(f"xml{i}", xml=data)
                self.assertFalse(report["files"])
                self.assertEqual(client.request.call_count, 1)
                self.assertNotIn("identifier_evidence", report)


if __name__ == "__main__":
    unittest.main()
