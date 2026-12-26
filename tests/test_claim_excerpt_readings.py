"""A selected excerpt must not manufacture a reading by hiding its context."""
from copy import deepcopy
import unittest

from litsearch.claim_checks import check_quantities
from litsearch.evidence import apply_review_decisions
from tests.test_claim_checks import TOPIC, reviewed


class ExcerptReadingTests(unittest.TestCase):
    def inspect(self, full, fragment, value, unit, subject="model A"):
        result = check_quantities(fragment, {"value": value, "unit": unit},
                                  [{"id": "card", "quote": full}],
                                  {"evidence_id": "card", "subject": subject, "excerpt": fragment})
        for match in result["matches"]:
            self.assertEqual(full[match["start"]:match["end"]], match["reading"])
        return result

    def test_clipped_numbers_cannot_be_rescued_by_the_same_value_elsewhere(self):
        fragment = "250 ms for model A"
        for separator in (",", "\u202f", "\xa0", " "):
            with self.subTest(separator=separator):
                full = "Latency was 1" + separator + fragment + " and 250 ms for model B."
                cut = self.inspect(full, fragment, "250", "ms")
                self.assertIn("invalid_attribution", cut["issues"])
                self.assertFalse(cut["matches"])
                other = self.inspect(full, "250 ms for model B", "250", "ms", "model B")
                self.assertFalse(other["issues"])
                match, = other["matches"]
                self.assertEqual(match["start"], full.rindex("250 ms"))

    def test_clipping_a_unit_or_uncertainty_is_not_attribution(self):
        for fragment, suffix, value, unit in (
                ("model A required 3 s", "⁻¹", "3", "s"),
                ("model A required 3 s", "^-1", "3", "s"),
                ("model A required 3 mV", " ± 0.2 V", "3", "mV"),
                ("model A had accuracy of 82.1%", " ± 2.1", "82.1", "%"),
                ("model A had accuracy of 82.1% at 3 s", "⁻¹", "82.1", "%")):
            with self.subTest(fragment=fragment, suffix=suffix):
                full = "The result for " + fragment + suffix + "."
                result = self.inspect(full, fragment, value, unit)
                self.assertIn("invalid_attribution", result["issues"])
                self.assertFalse(result["matches"])

    def test_complete_values_keep_their_original_locations(self):
        fragment = "model A reached 82.1% at 3 s"
        full = "The baseline for model B was 74.2% while " + fragment + " in validation."
        result = self.inspect(full, fragment, "82.1", "%")
        self.assertFalse(result["issues"])
        self.assertEqual([m["start"] for m in result["matches"]], [full.index("82.1%"), full.index("3 s")])

    def test_whole_paper_is_held_then_a_valid_selection_restores_it(self):
        full = "The synthetic accuracy benchmark recorded 1,250 ms for model A and 250 ms for model B."
        record, review, claim = reviewed(quote=full, text="250 ms for model A.", value="250", unit="ms")
        claim["attribution"] = dict(evidence_id=claim["evidence_ids"][0], subject="model A",
                                    excerpt="250 ms for model A")
        review["decisions"][0]["claims"].append(
            dict(kind="qualitative", text="The models were evaluated.", evidence_ids=claim["evidence_ids"]))
        before = deepcopy((review, record.evidence))
        rows = []
        self.assertFalse(apply_review_decisions([record], TOPIC, payload=review, checks=rows))
        self.assertEqual([r["review_status"] for r in rows], ["blocked_quantity"] * 2)
        self.assertIn("invalid_attribution", rows[0]["issues"])
        self.assertEqual((review, record.evidence), before)
        claim["text"] = "250 ms for model B."
        claim["attribution"].update(subject="model B", excerpt="250 ms for model B")
        approved, = apply_review_decisions([record], TOPIC, payload=review)
        self.assertEqual(len(approved["claims"]), 2)
        match, = approved["claims"][0]["quantity_check"]["matches"]
        self.assertEqual(match["start"], full.rindex("250 ms"))
