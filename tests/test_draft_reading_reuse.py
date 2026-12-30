"""Reuse only immutable raw-text readings inside a single draft audit."""
from collections import Counter
from copy import deepcopy
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from litsearch import claim_checks, claim_links
from litsearch.quantities import readings
from litsearch.synthesis_sources import load_catalog
from tests.synthesis_fixture import fixture
from tests.test_claim_links import BIB, CLAIM, DOI


class DraftReadingTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        root = Path(tmp.name)
        second = DOI + "-other"
        cls.doc = root / "draft.md"
        cls.bib = BIB + f"[2] {second}.\n"
        cls.catalog = load_catalog([fixture(root / "first"),
                                    fixture(root / "other", title="Second machine learning test", doi=second)])

    def audit(self, lines, catalog=None):
        self.doc.write_text("\n".join(lines) + self.bib, encoding="utf8")
        return claim_links.audit(self.doc, catalog or self.catalog)["sentences"]

    def test_repeated_edits_share_parsing_but_never_borrow_another_card_or_decision(self):
        edited = CLAIM.replace("合成", "单独")
        lines = [edited + " [1]", edited + " [2]", CLAIM + " [1]"] * 10
        with patch.object(claim_links, "readings", wraps=readings) as parsed, \
             patch.object(claim_checks, "readings", parsed):
            rows = self.audit(lines)
            counts = Counter(call.args[0] for call in parsed.call_args_list)
            self.assertEqual(counts[edited], 1)
            first, second, exact = rows[:3]
            self.assertEqual(first["candidate_ids"], exact["claim_ids"])
            self.assertNotEqual(first["candidate_ids"], second["candidate_ids"])
            self.assertFalse(first["claim_ids"] or second["claim_ids"])
            self.assertEqual(exact["status"], "matched")
            self.assertNotEqual(first["matches"][0]["evidence_id"], second["matches"][0]["evidence_id"])
            for row in (first, second):
                card, = self.catalog.claims[row["candidate_ids"][0]].data["evidence"]
                self.assertEqual(counts[card["quote"]], 1)
                self.assertEqual(row["matches"][0]["evidence_id"], card["id"])
            self.assertEqual(self.audit(lines), rows)
            self.assertEqual(len(parsed.call_args_list), 2 * sum(counts.values()))
        first["matches"].clear()
        self.assertTrue(rows[3]["matches"])

    def test_offsets_are_relative_to_each_unmodified_quotation(self):
        catalog = deepcopy(self.catalog)
        for claim in catalog.claims.values():
            if claim.paper["doi"].endswith("-other") and claim.data["kind"] == "quantitative":
                card, = claim.data["evidence"]
                card["quote"] = card["quote"].replace("82.1%", "   82.1%")
        edited = CLAIM.replace("合成", "单独")
        a, b = self.audit([edited + " [1]", edited + " [2]"], catalog)
        x, y = a["matches"][0], b["matches"][0]
        self.assertEqual((y["start"], y["end"]), (x["start"] + 3, x["end"] + 3))

    def test_cache_evicts_old_text_and_skips_oversized_or_dense_sentences(self):
        first = "Accuracy was 77.2%."
        long_text = "A" * 3000 + " score 55.3%."
        dense = "Measurements " + "1% " * 100 + "complete."
        middle = [f"Accuracy was {n}.8%." for n in range(160)]
        with patch.object(claim_links, "readings", wraps=readings) as parsed:
            rows = self.audit([first, first, *middle, first, long_text, long_text, dense, dense])
        counts = Counter(call.args[0] for call in parsed.call_args_list)
        self.assertEqual(counts[first], 2)
        self.assertEqual(counts[long_text], 2)
        self.assertEqual(counts[dense], 2)
        self.assertTrue(all("missing_citation" in row["issues"] and not row["claim_ids"] for row in rows))
