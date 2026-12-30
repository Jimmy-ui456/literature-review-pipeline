"""An ordinary Word field can supply part of a bibliography identifier."""
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from xml.sax.saxutils import escape
from zipfile import ZipFile

from litsearch.claim_links import audit
from litsearch.engineering import NS, digest
from litsearch.synthesis_sources import load_catalog
from tests.synthesis_fixture import Record, fixture
from tests.test_claim_links import CLAIM

DOI = "10.1234/benchmark.7"
OTHER = "10.1234/separate"
BR = "<w:r><w:br/></w:r>"


def text(value):
    return f"<w:r><w:t>{escape(value)}</w:t></w:r>"


def field(value, code="PAGE"):
    return f'<w:fldSimple w:instr="{code}">{text(value)}</w:fldSimple>'


class ReferenceFieldTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        temp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(temp.cleanup)
        root = Path(temp.name)
        cls.path = root / "draft.docx"

        def paper(**values):
            if values["doi"] == DOI:
                values["pmid"] = "12345678"
            return Record(**values)

        with patch("tests.synthesis_fixture.Record", side_effect=paper):
            cls.catalog = load_catalog([fixture(root / "first", doi=DOI),
                                        fixture(root / "second", title="Independent machine learning study", doi=OTHER)])

    def inspect(self, entry, *, combined=False, first=True):
        other = text("[2] " + OTHER)
        lines = [text("References"), *(entry + [other] if first else [other] + entry)]
        paragraphs = [text(CLAIM + " [1]"), text(CLAIM + " [2]")]
        if combined:
            paragraphs[-1] += BR + BR.join(lines)
        else:
            paragraphs.extend(lines)
        body = "".join("<w:p>" + p + "</w:p>" for p in paragraphs)
        xml = f'<w:document xmlns:w="{NS["w"]}"><w:body>{body}</w:body></w:document>'
        with ZipFile(self.path, "w") as archive:
            archive.writestr("word/document.xml", xml)
        before = digest(self.path)
        report = audit(self.path, self.catalog)
        self.assertEqual(digest(self.path), before)
        self.assertFalse(report["scientific_approval"])
        self.assertFalse(report["document_issues"])
        suspect, independent = report["sentences"]
        self.assertEqual(independent["status"], "matched")
        self.assertTrue(independent["claim_ids"])
        return suspect

    def test_only_the_entry_relying_on_a_field_needs_review(self):
        page = ('<w:r><w:fldChar w:fldCharType="begin"/></w:r>'
                '<w:r><w:instrText> PAGE </w:instrText></w:r>'
                '<w:r><w:fldChar w:fldCharType="separate"/></w:r>'
                + text("7") + '<w:r><w:fldChar w:fldCharType="end"/></w:r>')
        for entry in (
                [text("[1] " + DOI[:-1]) + field("7")],
                [text("[1] " + DOI[:-1]) + page],
                [text(" \u200b [1] PMID: 1234567") + field("8", "REF bookmark")],
                [text("[1] PMID:"), field("12345678", "REF bookmark")],
                [text("[") + field("1", "SEQ Reference") + text("] " + DOI)],
                [text("[1] " + DOI + " PMID: ") + field("12345678", "REF other")]):
            for combined in (True, False):
                for first in (True, False):
                    with self.subTest(entry=entry, combined=combined, first=first):
                        bad = self.inspect(entry, combined=combined, first=first)
                        self.assertIn("word_fields_uncertain", bad["issues"])
                        self.assertFalse(bad["claim_ids"])
                        self.assertTrue(bad["candidate_ids"])

    def test_unrelated_title_and_date_fields_do_not_change_the_identifier(self):
        for entry in ([text("[1] " + DOI)],
                      [text("[1] ") + field("2025", "DATE") + text(" " + DOI)],
                      [text("[1] ") + field("Example", "REF title"), text("PMID: 12345678")],
                      [text("[1] " + DOI), field("2025", "DATE")]):
            for combined in (True, False):
                with self.subTest(entry=entry, combined=combined):
                    self.assertEqual(self.inspect(entry, combined=combined)["status"], "matched")
