"""Check complete identifiers before linking a sentence to a reviewed paper."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from litsearch.claim_links import audit
from litsearch.synthesis_sources import load_catalog
from tests.synthesis_fixture import Record, fixture
from tests.test_claim_links import CLAIM, DOI


class ClaimIdentifierTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        temp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(temp.cleanup)
        cls.root = Path(temp.name)

        def paper(**kwargs):
            if kwargs["doi"] == DOI:
                kwargs["pmid"] = "12345678"
            return Record(**kwargs)

        with patch("tests.synthesis_fixture.Record", side_effect=paper):
            cls.catalog = load_catalog([fixture(cls.root / "ml")])

    def inspect(self, reference):
        path = self.root / "draft.txt"
        path.write_text(f"{CLAIM} [1]\nReferences\n[1] {reference}", encoding="utf8")
        report = audit(path, self.catalog)
        row, = report["sentences"]
        return row

    def test_complete_names_and_consistent_secondary_identifiers(self):
        for entry in ("PMID: 12345678.", "PMID：12345678。", "PMID 12345678, Smith",
                      "(pmid:12345678)", DOI + " PMID: 12345678.", "https://doi.org/" + DOI,
                      "https://example.org/article/" + DOI, "https://doi.org/" + DOI + "?page=1",
                      "https://example.org/?PMID:99999999 " + DOI):
            with self.subTest(entry=entry):
                row = self.inspect(entry)
                self.assertEqual(row["status"], "matched")
                self.assertEqual(len(row["claim_ids"]), 1)

    def test_do_not_truncate_or_ignore_malformed_secondary_numbers(self):
        for value in ("12345678X", "12345678.9", "12345678-2", "12345678_2", "12345678/2",
                      "012345678", "12345678901", "12345678９"):
            for prefix in ("", DOI + " "):
                with self.subTest(value=value, prefix=prefix):
                    row = self.inspect(prefix + "PMID: " + value)
                    self.assertEqual(row["status"], "needs_review")
                    self.assertIn("invalid_pmid", row["issues"])
                    self.assertFalse(row["claim_ids"])

    def test_an_invalid_pmid_does_not_erase_a_duplicate_or_block_other_papers(self):
        duplicate = self.inspect(DOI + "\n[2] " + DOI + " PMID: 12345678X")
        self.assertIn("ambiguous_reference", duplicate["issues"])
        self.assertFalse(duplicate["claim_ids"])
        independent = self.inspect(DOI + "\n[2] 10.1000/other PMID: 12345678X")
        self.assertEqual(independent["status"], "matched")

    def test_a_query_or_fragment_cannot_supply_the_identifier(self):
        for entry in ("https://example.org/?PMID:12345678", "https://example.org/#PMID:12345678",
                      "https://example.org/?return=" + DOI, "https://example.org/#" + DOI):
            with self.subTest(entry=entry):
                row = self.inspect(entry)
                self.assertIn("identifier_missing", row["issues"])
                self.assertFalse(row["claim_ids"])
