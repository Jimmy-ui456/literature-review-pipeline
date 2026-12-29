"""Only a reader-visible bibliography can establish a Markdown source."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from litsearch import claim_links, engineering
from litsearch.synthesis_sources import load_catalog
from tests import test_engineering as preflight
from tests.synthesis_fixture import Record, fixture
from tests.test_claim_links import CLAIM, DOI


class ReferenceCommentTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        temp = TemporaryDirectory()
        cls.addClassCleanup(temp.cleanup)
        cls.root = Path(temp.name)

        def paper(**kwargs):
            if kwargs["doi"] == DOI:
                kwargs["pmid"] = "12345678"
            return Record(**kwargs)

        with patch("tests.synthesis_fixture.Record", side_effect=paper):
            cls.catalog = load_catalog([fixture(cls.root / "ml")])

    def audit(self, entry, *, suffix=".md", catalog=None):
        path = self.root / ("draft" + suffix)
        path.write_text(f"{CLAIM} [1]\nReferences\n[1] Study. {entry}", encoding="utf8")
        before = engineering.digest(path)
        report = claim_links.audit(path, catalog or self.catalog)
        self.assertEqual(report["document_sha256"], before)
        self.assertEqual(engineering.digest(path), before)
        row, = report["sentences"]
        if row["issues"]:
            self.assertFalse(row["claim_ids"])
            self.assertFalse(report["claim_index"])
        return row

    def test_hidden_ids_cannot_supply_a_source(self):
        for token in (DOI, "https://doi.org/" + DOI, "PMID: 12345678"):
            for prefix in ("", "\n", "\\\\", "A &amp; B \u200b<!-- note --> "):
                with self.subTest(token=token, prefix=prefix):
                    row = self.audit(prefix + "<!-- " + token + " -->", suffix=".MD")
                    self.assertIn("markdown_reference_comment", row["issues"])
                    self.assertEqual(row["status"], "needs_review")
                    self.assertFalse(row["sources"])

    def test_visible_id_and_literal_comment_text_are_still_usable(self):
        for entry in (DOI + " <!-- note -->", "<!-- note --> " + DOI, "<https://doi.org/" + DOI + ">",
                      "\\<!-- " + DOI + " -->", "&lt;!-- " + DOI + " --&gt;", "`<!-- " + DOI + " -->`",
                      "<!-- " + DOI, DOI + " <!-- " + DOI + " -->", DOI + "\n[2] <!-- 10.4321/other -->"):
            with self.subTest(entry=entry):
                self.assertEqual(self.audit(entry)["status"], "matched")
        self.assertEqual(self.audit("<!-- " + DOI + " -->", suffix=".txt")["status"], "matched")

    def test_comments_cannot_repair_conflicts_or_complete_a_token(self):
        for entry in (DOI + " <!-- 10.4321/other -->", DOI + " <!-- PMID: 12345678X -->",
                      DOI + "\n[1] <!-- " + DOI + " -->", DOI + "\n[2] <!-- " + DOI + " -->",
                      "10.1234/<!-- note -->synthetic-validation", DOI + "<!-- note -->",
                      DOI + "<!-- " + DOI + " -->suffix"):
            with self.subTest(entry=entry):
                self.assertEqual(self.audit(entry)["status"], "needs_review")

    def test_another_verified_name_for_the_same_paper_is_redundant(self):
        for visible, hidden in ((DOI, "PMID: 12345678"), ("PMID: 12345678", DOI)):
            with self.subTest(visible=visible):
                entry = visible + " <!-- " + hidden + " -->"
                self.assertEqual(self.audit(entry)["status"], "matched")
                self.assertIn("ambiguous_reference", self.audit(entry + "\n[2] " + hidden)["issues"])
        row = self.audit(DOI + " <!-- PMID: 87654321 -->")
        self.assertIn("markdown_reference_comment", row["issues"])
        self.assertIn("source_mismatch", row["issues"])

    def test_legal_doi_contribution_segments_are_not_comments(self):
        doi = "10.1234/a<AB:C>"
        catalog = load_catalog([fixture(self.root / "legacy", doi=doi.lower())])
        self.assertEqual(self.audit(doi + " <!-- note -->", catalog=catalog)["status"], "matched")

    def test_only_the_affected_reference_needs_review(self):
        path = self.root / "two.md"
        path.write_text(f"{CLAIM} [1]\n{CLAIM} [2]\nReferences\n"
                        f"[1] First. <!-- 10.4321/other -->\n[2] Second. {DOI}", encoding="utf8")
        report = claim_links.audit(path, self.catalog)
        pending, matched = report["sentences"]
        self.assertEqual(pending["issues"], ["markdown_reference_comment"])
        self.assertFalse(pending["claim_ids"])
        self.assertEqual(matched["status"], "matched")
        self.assertEqual(matched["claim_ids"], list(report["claim_index"]))


class EngineeringCommentTests(unittest.TestCase):
    def setUp(self):
        self.f = preflight.EngineeringAuditTests()
        self.addCleanup(self.f.doCleanups)
        self.f.setUp()
        self.url = self.f.source["urls"][0]

    def audit(self, entry, suffix=".md"):
        f = self.f
        f.doc = f.doc.with_suffix(suffix)
        f.doc.write_text(f.paragraph + "\n参考文献\n[1] " + entry, encoding="utf8")
        before = engineering.digest(f.doc)
        report = engineering.audit_report(f.doc, f.catalog, f.protocol, f.ledger())
        self.assertEqual(report["inputs"]["document"]["sha256"], before)
        self.assertEqual(engineering.digest(f.doc), before)
        return report

    def test_hidden_url_or_doi_cannot_supply_evidence(self):
        for token in (self.url, self.f.source["doi"]):
            for gap in (" ", "\n"):
                with self.subTest(token=token, gap=gap):
                    entry = "Nanomaterials." + gap + "<!-- " + token + " -->"
                    report = self.audit(entry)
                    ref, = report["references"]
                    self.assertEqual(ref["entry"], entry.replace("\n", " "))
                    self.assertFalse(ref["source_ids"])
                    self.assertIn("reference_1:markdown_reference_comment", report["hard_issues"])
                    self.assertIn("claim_source_not_cited_here", report["quantity_checks"][0]["issues"])

    def test_the_journal_or_its_alias_must_be_visible(self):
        self.f.source["journal_aliases"] = ["Journal Alias"]
        self.f.write_catalog()
        for journal in ("Nanomaterials", "Journal Alias"):
            report = self.audit(f"<!-- {journal} --> {self.url}")
            self.assertEqual(report["references"][0]["source_ids"], ["s1"])
            self.assertIn("reference_1:journal_missing_or_conflicting", report["hard_issues"])
            self.assertFalse(self.audit(f"{journal} <!-- note --> {self.url}")["hard_issues"])

    def test_comparison_does_not_rescan_the_catalog(self):
        self.f.source["urls"].extend(f"https://example.org/record/{i}" for i in range(30))
        self.f.write_catalog()
        entry = "Nanomaterials. " + self.url
        with patch.object(engineering, "canonical_url", wraps=engineering.canonical_url) as normal:
            original = self.audit(entry)
            calls = normal.call_count
            normal.reset_mock()
            annotated = self.audit(entry + " <!-- note -->")
            self.assertLessEqual(normal.call_count, calls + 1)
        self.assertEqual(annotated["references"][0]["source_ids"], ["s1"])
        self.assertEqual(original["quantity_checks"], annotated["quantity_checks"])

    def test_do_not_promote_old_conflicts_or_change_other_formats(self):
        entry = "Nanomaterials. " + self.url
        report = self.audit(entry + " <!-- 10.4321/other -->")
        self.assertIn("reference_1:conflicting_source_identifiers", report["hard_issues"])
        self.assertFalse(report["references"][0]["source_ids"])
        for token in ("<" + self.url + ">", "\\<!-- " + self.url + " -->", self.url + " <!-- note -->"):
            self.assertEqual(self.audit("Nanomaterials. " + token)["references"][0]["source_ids"], ["s1"])
        self.assertEqual(self.audit("<!-- " + entry + " -->", ".txt")["references"][0]["source_ids"], ["s1"])
