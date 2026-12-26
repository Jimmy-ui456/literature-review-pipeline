"""Only body citations, not Markdown examples or links, support a claim."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from litsearch import claim_links, engineering
from litsearch.synthesis_sources import load_catalog
from tests import test_engineering as preflight
from tests.synthesis_fixture import fixture
from tests.test_claim_links import BIB, CLAIM, DOI


EXAMPLES = (
    "[1](https://example.org/help)", "[1](#help)", "[1][guide]", "[guide][1]", "[1][]",
    "![1](figure.png)", "[[1]](help)", "[help](#item[1])", "`[1]`", "``before ` [1]``",
    "[1](details(a(b)))", "[see 10.1000/test][1]", "[1](https://example.org/view(a(b)))",
)


class MarkdownLabelTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        temp = TemporaryDirectory()
        cls.addClassCleanup(temp.cleanup)
        cls.catalog = load_catalog([fixture(Path(temp.name) / "ml")])

    def setUp(self):
        self.f = preflight.EngineeringAuditTests()
        self.addCleanup(self.f.doCleanups)
        self.f.setUp()
        self.text = self.f.paragraph.removesuffix("[1]")

    def engineering_report(self, token, suffix=".md"):
        f = self.f
        f.paragraph = self.text + token
        f.doc = f.doc.with_suffix(suffix)
        f.doc.write_text(f.paragraph + "\nReferences\n[1] Nanomaterials. https://example.org/source"
                         "\n[2] 10.5555/other", encoding="utf8")
        before = engineering.digest(f.doc)
        report = engineering.audit_report(f.doc, f.catalog, f.protocol, f.ledger())
        self.assertEqual(before, report["inputs"]["document"]["sha256"])
        self.assertEqual(before, engineering.digest(f.doc))
        row, = report["quantity_checks"]
        self.assertEqual(row["paragraph_sha256"], engineering.text_digest(f.paragraph))
        self.assertEqual(row["text"], f.paragraph)
        return report, row

    def test_labels_do_not_establish_preflight_support(self):
        for token in EXAMPLES + ("[1]–[2](#part)", "[1,2](manual.md)"):
            with self.subTest(token=token):
                report, row = self.engineering_report(token, ".MD")
                self.assertEqual(report["uncited_reference_numbers"], ["1", "2"])
                self.assertEqual(row["status"], "needs_review")
                self.assertIn("claim_source_not_cited_here", row["issues"])

    def test_keep_independent_citations_and_plain_text(self):
        for token, suffix in (("[1]", ".md"), ("[1][2]", ".md"), ("[1]–[2]", ".md"),
                              ("[2](#help) [1]", ".md"), ("`[2]` [1]", ".md"), ("[1](#help)", ".txt")):
            with self.subTest(token=token, suffix=suffix):
                report, row = self.engineering_report(token, suffix)
                self.assertTrue(report["references"][0]["cited"])
                self.assertEqual(row["status"], "mechanical_checks_complete")
                self.assertEqual(report["references"][1]["cited"], token in ("[1][2]", "[1]–[2]"))

    def test_link_destinations_do_not_swallow_adjacent_markers(self):
        for example in ("[help](https://example.org/a[2])", "`https://example.org/x`", "[2](#help)",
                        "[help](https://doi.org/10.1000/other)", "[help](10.1000%2Fother)"):
            with self.subTest(example=example):
                report, row = self.engineering_report(example + "[1]")
                self.assertEqual(report["uncited_reference_numbers"], ["2"])
                self.assertEqual(row["status"], "mechanical_checks_complete")
        self.assertEqual(engineering._citations("[1][2] [1][3] [4]–[5]", markdown=True), set("12345"))
        self.assertEqual(engineering._citations("`Stray backtick. [1]", markdown=True), {"1"})

    def test_nested_link_syntax_does_not_cut_a_visible_url_or_doi_in_half(self):
        for prefix in ("https://example.org/doc?show=", "10.1234/name"):
            for embedded in ("[1](https://example.org/help)", "[1][a/b]", "[1](v3%2Fother)"):
                with self.subTest(prefix=prefix, embedded=embedded):
                    body = prefix + embedded + "/suffix[4] [2]"
                    self.assertEqual(engineering._citations(body, markdown=True), {"2"})

    def test_no_claim_ids_from_examples_or_collapsed_reference_links(self):
        for token in EXAMPLES + ("[" + DOI + "][]", "[1](#figure)"):
            for text in (CLAIM, CLAIM.rstrip("。")):
                with self.subTest(token=token, text=text):
                    self.f.doc.write_text(text + " " + token + BIB, encoding="utf8")
                    report = claim_links.audit(self.f.doc, self.catalog)
                    self.assertEqual(report["status"], "needs_review")
                    self.assertFalse(report["claim_index"])
                    self.assertFalse(any(row["sources"] for row in report["sentences"]))

    def test_repeated_sentences_do_not_share_link_positions(self):
        for first in (True, False):
            sentences = [CLAIM + " [1][]", CLAIM + " [1]"]
            paragraph = " ".join(sentences if first else reversed(sentences))
            self.f.doc.write_text(paragraph + BIB, encoding="utf8")
            report = claim_links.audit(self.f.doc, self.catalog)
            matches = [row for row in report["sentences"] if row["claim_ids"]]
            self.assertEqual([r["text"] for r in matches], [CLAIM + " [1]"])
            self.assertEqual(matches[0]["paragraph_sha256"], engineering.text_digest(paragraph))
            self.assertEqual(report["status"], "needs_review")

    def test_link_boundary_keeps_the_next_claims_visible_qualifier(self):
        for prefix in ("[1](#help)[并非](other) ", "[1][]`并非` ", "[1](#help)`如果`", "[1][guide]也许"):
            with self.subTest(prefix=prefix):
                self.f.doc.write_text("前言。 " + prefix + CLAIM + " [1]" + BIB, encoding="utf8")
                report = claim_links.audit(self.f.doc, self.catalog)
                self.assertEqual(report["status"], "needs_review")
                self.assertFalse(report["claim_index"])

    def test_a_qualitative_claim_with_only_a_link_still_needs_a_citation(self):
        claim = next(c.text for c in self.catalog.claims.values() if c.data["kind"] != "quantitative")
        for token in ("[1][]", "[1](#other)", "[1][guide]", "`[1]`"):
            for text in (claim, claim.rstrip("。")):
                with self.subTest(text=text, token=token):
                    self.f.doc.write_text(text + " " + token + "\n" + CLAIM + " [1]" + BIB, encoding="utf8")
                    report = claim_links.audit(self.f.doc, self.catalog)
                    self.assertEqual(report["counts"]["matched"], 1)
                    self.assertEqual(report["counts"]["needs_review"], 1)
                    self.assertIn("missing_citation", report["sentences"][0]["issues"])
                    self.assertFalse(report["sentences"][0]["claim_ids"])
