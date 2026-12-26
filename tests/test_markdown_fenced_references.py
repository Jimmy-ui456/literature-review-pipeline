"""Fenced sample data cannot supply either the claim or its bibliography."""
import unittest

from litsearch import claim_links
from litsearch.engineering import audit_report, digest, text_digest
from tests import test_engineering as preflight


BIB = "References\n[1] Nanomaterials. https://example.org/source\n"
FENCES = ("```", "~~~", "````", "~~~~")


class FencedReferenceTests(unittest.TestCase):
    def setUp(self):
        self.f = preflight.EngineeringAuditTests()
        self.addCleanup(self.f.doCleanups)
        self.f.setUp()
        self.line = self.f.paragraph + "\n"

    def check(self, text, *, ledger=True, suffix=".md"):
        f = self.f
        f.doc = f.doc.with_suffix(suffix)
        f.doc.write_text(text, encoding="utf8")
        claims = f.ledger() if ledger else None
        before = {p: digest(p) for p in f.root.iterdir() if p.is_file()}
        try:
            r = audit_report(f.doc, f.catalog, f.protocol, claims)
        finally:
            self.assertEqual(before, {p: digest(p) for p in f.root.iterdir() if p.is_file()})
        self.assertEqual(r["inputs"]["document"]["sha256"], before[f.doc])
        self.assertFalse(r["scientific_approval"])
        return r

    def test_example_cannot_supply_a_missing_bibliography(self):
        for mark in FENCES:
            with self.subTest(mark=mark):
                report = self.check(self.line + mark + "text\n" + BIB + mark + "\n", suffix=".MD")
                self.assertFalse(report["references"])
                self.assertIn("bibliography_heading_missing", report["hard_issues"])
                self.assertIn("undefined_citation:1", report["hard_issues"])
                self.assertIn("claim_source_not_cited_here", report["quantity_checks"][0]["issues"])

    def test_fenced_text_is_not_a_citation_or_a_quantity_to_review(self):
        for mark in FENCES:
            with self.subTest(mark=mark):
                report = self.check(mark + "\n" + self.line + mark + "\n" + BIB, ledger=False)
                self.assertEqual(report["uncited_reference_numbers"], ["1"])
                self.assertFalse(report["quantity_checks"])

    def test_stale_ledger_cannot_bind_to_a_hidden_or_ambiguous_paragraph(self):
        for extra in ("", self.line):
            with self.subTest(extra=extra), self.assertRaisesRegex(ValueError, "duplicate/unmatched paragraph hash"):
                self.check("~~~\n" + self.line + "~~~\n" + extra + BIB)
        with self.assertRaisesRegex(ValueError, "duplicate/unmatched paragraph hash"):
            self.check("~~~\n  \u200b" + self.line + "~~~\n" + self.line + BIB)

    def test_even_a_change_in_an_example_invalidates_the_original_document_hash(self):
        f = self.f
        text = "~~~\nExample A\n~~~\n" + self.line + BIB
        f.doc.write_text(text, encoding="utf8")
        ledger = f.ledger()
        f.doc.write_text(text.replace("Example A", "Example B"), encoding="utf8")
        with self.assertRaisesRegex(ValueError, "claim ledger is stale"):
            audit_report(f.doc, f.catalog, f.protocol, ledger)

    def test_example_heading_and_example_continuation_cannot_change_real_body_or_source(self):
        for mark in FENCES:
            with self.subTest(mark=mark):
                code = "   " + mark + "data\n" + mark[:2] + "\n" + BIB + " " + mark + mark[0] + " \n"
                report = self.check(code + self.line + BIB + code)
                self.assertFalse(report["hard_issues"])
                reference, = report["references"]
                self.assertEqual(reference["source_ids"], ["s1"])
                self.assertEqual(reference["entry"], "Nanomaterials. https://example.org/source")
                row, = report["quantity_checks"]
                self.assertEqual(row["status"], "mechanical_checks_complete")
                self.assertEqual(row["paragraph_sha256"], text_digest(self.f.paragraph))
                self.assertEqual(row["paragraph"], 1)

    def test_unclosed_examples_are_reported_and_cannot_supply_later_sources(self):
        for start, stop in (("````", "```"), ("~~~", "```"), ("~~~", "~~~text")):
            with self.subTest(start=start, stop=stop):
                report = self.check(self.line + start + "\n" + stop + "\n" + BIB)
                self.assertIn("unclosed_markdown_fence", report["hard_issues"])
                self.assertFalse(report["references"])

    def test_plain_text_and_draft_escapes_keep_their_existing_meaning(self):
        report = self.check("~~~\n" + self.line + "~~~\n" + BIB, suffix=".txt")
        self.assertTrue(report["references"][0]["cited"])
        self.assertEqual(report["quantity_checks"][0]["status"], "mechanical_checks_complete")
        lines = [r"A &amp; B \[1\]", "~~~", "References", "~~~", "unchanged"]
        self.assertEqual(claim_links._markdown_lines(lines), (["A & B [1]", "unchanged"], False))
        self.assertEqual(lines[0], r"A &amp; B \[1\]")
