"""A Word page or cross-reference field is not a verified citation."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from xml.sax.saxutils import escape
from zipfile import ZipFile

from litsearch.claim_links import audit
from litsearch.engineering import NS, digest
from litsearch.synthesis_sources import load_catalog
from tests.synthesis_fixture import Record, fixture
from tests.test_claim_links import CLAIM, DOI


def text(value):
    return f"<w:r><w:t>{escape(value)}</w:t></w:r>"


def field(code, display, simple=False):
    if simple:
        return f'<w:fldSimple w:instr="{code}">{display}</w:fldSimple>'
    return ('<w:r><w:fldChar w:fldCharType="begin"/></w:r>'
            f'<w:r><w:instrText>{code}</w:instrText></w:r>'
            '<w:r><w:fldChar w:fldCharType="separate"/></w:r>'
            f'{display}<w:r><w:fldChar w:fldCharType="end"/></w:r>')


class WordClaimProvenanceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        root = Path(tmp.name)
        cls.catalog = load_catalog([fixture(root / "ml")])
        cls.path = root / "draft.docx"

    def inspect(self, *paragraphs):
        paragraphs = (*paragraphs, text("References"), text("[1] " + DOI))
        body = "".join(f"<w:p>{p}</w:p>" for p in paragraphs)
        xml = f'<w:document xmlns:w="{NS["w"]}"><w:body>{body}</w:body></w:document>'
        with ZipFile(self.path, "w") as archive:
            archive.writestr("word/document.xml", xml)
        before = digest(self.path)
        result = audit(self.path, self.catalog)
        self.assertEqual(digest(self.path), before)
        self.assertFalse(result["scientific_approval"])
        self.assertEqual(result["document_issues"], [])
        return result

    def test_only_the_marker_intersecting_a_field_needs_manual_review(self):
        for code in ("PAGE", "NUMPAGES", r"REF _Ref123 \h", "PAGEREF sample"):
            for simple in (False, True):
                for first in (False, True):
                    with self.subTest(command=code, simple=simple, first=first):
                        static = text(CLAIM + " [1]")
                        suspect = text(CLAIM + " [") + field(code, text("1"), simple) + text("]")
                        a, b = (suspect, static) if first else (static, suspect)
                        result = self.inspect("", text("  \u200b"), text("  ") + a + text("  ") + b)
                        self.assertEqual(result["counts"], {"matched": 1, "needs_review": 1, "unassessed": 0})
                        left, right = result["sentences"]
                        self.assertEqual(left["text"], right["text"])
                        bad, good = (left, right) if first else (right, left)
                        self.assertIn("word_fields_uncertain", bad["issues"])
                        self.assertFalse(bad["claim_ids"])
                        self.assertEqual(bad["candidate_ids"], good["claim_ids"])
                        self.assertEqual(len(good["claim_ids"]), 1)
                        self.assertFalse(good["issues"])

    def test_page_numbers_in_a_reported_value_only_affect_their_own_sentence(self):
        before, after = CLAIM.split("82.1")
        static = text(CLAIM + " [1]")
        for code in (" PAGE ", r"NumPages \* Arabic", "SECTIONPAGES", "pageref mark"):
            for simple in (False, True):
                for first in (False, True):
                    with self.subTest(code=code, simple=simple, first=first):
                        variable = text(before + "82.") + field(code, text("1"), simple) + text(after + " [1]")
                        a, b = (variable, static) if first else (static, variable)
                        report = self.inspect(text("  \u200b") + a + text(" ") + b)
                        left, right = report["sentences"]
                        bad, good = (left, right) if first else (right, left)
                        self.assertEqual(good["status"], "matched")
                        self.assertEqual(bad["text"], good["text"])
                        self.assertIn("word_fields_uncertain", bad["issues"])
                        self.assertFalse(bad["claim_ids"])
                        self.assertEqual(bad["candidate_ids"], good["claim_ids"])

    def test_split_page_code_and_an_unrelated_page_or_bookmark_name(self):
        before, after = CLAIM.split("82.1")
        for code in ("NUMPAGES", "REF PAGE", "PAGENUMBER"):
            value = field(code, text("82")).replace("NUMPAGES", "NUM</w:instrText></w:r><w:r><w:instrText>PAGES")
            paragraph = field("PAGE", text("4")) + text("。") + text(before) + value + text(".1" + after + " [1]")
            row = self.inspect(paragraph)["sentences"][-1]
            self.assertEqual(row["status"], "needs_review" if code == "NUMPAGES" else "matched")

    def test_a_whole_marker_nested_in_a_field_cannot_pass(self):
        outer = field("REF bookmark", field("PAGE", text("[1]")))
        for result_field in (outer, field("SEQ Fig", text("[1]")), field("REF bookmark", text("[1]"), True)):
            result = self.inspect(text(CLAIM + " ") + result_field)
            self.assertEqual(result["status"], "needs_review")
            self.assertFalse(result["claim_index"])

    def test_inline_identifiers_require_static_text_for_the_whole_marker(self):
        def with_pmid(**kwargs):
            if kwargs["doi"] == DOI:
                kwargs["pmid"] = "12345678"
            return Record(**kwargs)

        with tempfile.TemporaryDirectory() as temp, patch("tests.synthesis_fixture.Record", side_effect=with_pmid):
            self.catalog = load_catalog([fixture(Path(temp) / "review")])
            for identifier in (DOI, "https://doi.org/" + DOI, "PMID: 12345678", DOI + "; PMID: 12345678"):
                for simple in (True, False):
                    for start, end in ((0, len(identifier)), (len(identifier) - 1, len(identifier))):
                        with self.subTest(identifier=identifier, simple=simple, start=start):
                            before = text(CLAIM + " [" + identifier[:start])
                            marker = field("REF _Ref123", text(identifier[start:end]), simple)
                            static = text(CLAIM + " [" + identifier.split(";")[0] + "]")
                            result = self.inspect(before + marker + text("]  ") + static)
                            bad, good = result["sentences"]
                            self.assertIn("word_fields_uncertain", bad["issues"])
                            if ";" in identifier:
                                self.assertIn("ambiguous_reference", bad["issues"])
                            self.assertFalse(bad["claim_ids"])
                            self.assertEqual(bad["candidate_ids"], good["claim_ids"])
                            self.assertEqual(good["status"], "matched")
                            self.assertTrue(good["claim_ids"])

    def test_bracketed_non_citation_field_is_not_a_source(self):
        result = self.inspect(field("REF label", text("[Appendix]")), text(CLAIM + " [" + DOI + "]"))
        self.assertEqual(result["counts"], {"matched": 1, "needs_review": 0, "unassessed": 1})

    def test_an_unrelated_page_or_reference_field_does_not_block_a_static_citation(self):
        for code in ("PAGE", "NUMPAGES", "REF section"):
            with self.subTest(command=code):
                result = self.inspect(field(code, text("3")), text(CLAIM + " [1]"))
                self.assertEqual(result["status"], "matched")
                self.assertEqual(len(result["claim_index"]), 1)

    def test_field_offsets_follow_visible_controls_and_removed_zero_width_spaces(self):
        before = text("  \u200bHeading.") + "<w:r><w:tab/></w:r>" + text(CLAIM + " [\u200b")
        result = self.inspect(before + field("PAGE", text("1")) + text("]"), text(CLAIM + " [1]"))
        self.assertEqual([row["status"] for row in result["sentences"]], ["needs_review", "matched"])

    def test_a_cross_paragraph_field_stops_affecting_text_at_its_end(self):
        begin = ('<w:r><w:fldChar w:fldCharType="begin"/></w:r>'
                 '<w:r><w:instrText>REF bookmark</w:instrText></w:r>'
                 '<w:r><w:fldChar w:fldCharType="separate"/></w:r>')
        end = '<w:r><w:fldChar w:fldCharType="end"/></w:r>'
        line = text(CLAIM + " [1]")
        result = self.inspect(begin, line, end + line)
        self.assertEqual([row["status"] for row in result["sentences"]], ["needs_review", "matched"])
