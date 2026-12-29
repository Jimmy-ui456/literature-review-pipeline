"""Maximum and minimum describe opposite ends of a set of readings."""
from copy import deepcopy
import unittest

from litsearch.claim_checks import check_quantities
from litsearch.evidence import apply_review_decisions
from tests.test_claim_checks import TOPIC, check, reviewed

MISMATCH = "extremum_mismatch"


class ExtremumTests(unittest.TestCase):
    def test_opposite_labels_hold_the_same_reading_in_either_direction(self):
        for high, low, value, unit in (
            ("The highest accuracy was 82.1%.", "The lowest accuracy was 82.1%.", "82.1", "%"),
            ("The maximum accuracy observed was 82.1%.", "最低准确率为82.1%。", "82.1", "%"),
            ("准确率的最大值为82.1%。", "准确率最小值为82.1%。", "82.1", "%"),
            ("准确率最高为82.1%。", "准确率为82.1%（最低值）。", "82.1", "%"),
            ("Maximum AUC was 0.82.", "Minimum AUC was 0.82.", "0.82", "not_applicable"),
            ("Maximum latency was 7 min.", "Minimum latency was 7 min.", "7", "min"),
            ("The maximum temperature was 25 °C.", "温度最低值为25℃。", "25", "°C"),
        ):
            with self.subTest(high=high, low=low):
                self.assertEqual(check(high, low, value, unit)["issues"], [MISMATCH])
                self.assertEqual(check(low, high, value, unit)["issues"], [MISMATCH])

    def test_original_labels_near_a_selected_cross_page_reading(self):
        for quote in ("The minimum\n[[PAGE 2]]\naccuracy was 82.1%.",
                      "The accuracy was 82.1%\n[[PAGE 2]]\n(lowest)."):
            for label, expected in (("maximum ", [MISMATCH]), ("minimum ", []), ("", [])):
                with self.subTest(quote=quote, label=label):
                    selection = {"evidence_id": "a", "subject": "accuracy", "excerpt": "accuracy was 82.1%"}
                    result = check_quantities(label + selection["excerpt"], {"value": "82.1", "unit": "%"},
                                              [{"id": "a", "quote": quote}], selection)
                    self.assertEqual(result["issues"], expected)
                    match, = result["matches"]
                    self.assertEqual(quote[match["start"]:match["end"]], "82.1%")

    def test_unlabelled_readings_and_synonyms_are_unchanged(self):
        for a, b in (
            ("Maximum accuracy was 82.1%.", "最高准确率为82.1%。"),
            ("Lowest accuracy was 82.1%.", "Accuracy reached a minimum of 82.1%."),
            ("Accuracy was 82.1%.", "Highest accuracy was 82.1%."),
            ("Accuracy was 82.1% after 1 min.", "Maximum accuracy was 82.1% after 1 min."),
        ):
            with self.subTest(a=a, b=b):
                self.assertFalse(check(a, b)["issues"])
                self.assertFalse(check(b, a)["issues"])

    def test_no_extreme_from_a_unit_name_condition_or_joint_label(self):
        for quote in (
            "Model Maximum accuracy was 82.1%.",
            "Maximum likelihood accuracy was 82.1%.",
            "Accuracy was 82.1% (max).",
            "Accuracy was 82.1% (min).",
            "The maximum pressure was recorded. Accuracy was 82.1%.",
            "Accuracy was below the maximum of 82.1%.",
            "Accuracy was at a maximum of 82.1%.",
            "The minimum and maximum accuracy: 82.1%.",
            "Minimum/maximum accuracy: 82.1%.",
            "Maximum = minimum = 82.1%.",
            "准确率低于最高值82.1%。",
            "准确率最小值与最大值为82.1%。",
        ):
            for marker in ("minimum", "maximum"):
                with self.subTest(quote=quote, marker=marker):
                    self.assertNotIn(MISMATCH, check(f"The {marker} accuracy was 82.1%.", quote)["issues"])

    def test_requirements_are_not_observed_extrema(self):
        claim = "Highest accuracy was 82.1%."
        for quote in (
            "Accuracy must be 82.1% (minimum).",
            "A minimum accuracy of 82.1% was required.",
            "The threshold: minimum accuracy of 82.1%.",
            "Accuracy had not reached the minimum of 82.1%.",
            "Accuracy was below a (minimum) of 82.1%.",
            "要求准确率为82.1%（最低值）。",
            "最低准确率为82.1%才达标。",
        ):
            with self.subTest(quote=quote):
                self.assertNotIn(MISMATCH, check(claim, quote)["issues"])
                self.assertNotIn(MISMATCH, check(quote, claim)["issues"])
        for quote in (
            "The threshold was adjusted. Accuracy reached its minimum of 82.1%.",
            "Accuracy had a minimum of 82.1%, above the required threshold.",
            "达到要求。最低准确率为82.1%。",
        ):
            with self.subTest(quote=quote):
                self.assertEqual(check(claim, quote)["issues"], [MISMATCH])

    def test_notes_do_not_override_names_or_joint_labels(self):
        for high, low in (
            ("模型（最高）准确率为82.1%。", "模型（最低）准确率为82.1%。"),
            ("Highest accuracy was 82.1%.", "Accuracy was 82.1% (minimum) and (maximum)."),
            ("Highest accuracy was 82.1%.", "Maximum and minimum accuracy was 82.1% (minimum)."),
            ("最高准确率为82.1%。", "准确率为82.1%（最低值）或（最高值）。"),
        ):
            with self.subTest(low=low):
                self.assertNotIn(MISMATCH, check(high, low)["issues"])
                self.assertNotIn(MISMATCH, check(low, high)["issues"])

    def test_preserve_prior_conflicts_and_ambiguous_readings(self):
        for high, low, expected in (
            ("Group A maximum accuracy was 82.1%.", "Group B minimum accuracy was 82.1%.",
             "subject_or_condition_mismatch"),
            ("Maximum accuracy was 82.1% (median).", "Minimum accuracy was 82.1% (mean).",
             "statistic_mismatch"),
            ("最高准确率为82.1%，历时5小时。", "最低准确率为82.1%，历时7小时。", "numeric_hint_not_in_evidence_quote"),
            ("The highest accuracy was 82.1%.", "The lowest accuracy was 82.1% and the highest was 95%.",
             "ambiguous_attribution"),
        ):
            with self.subTest(high=high):
                self.assertEqual(check(high, low)["issues"], [expected])

    def test_hold_all_claims_in_the_paper_then_recheck_a_copy(self):
        quote = "Model A minimum accuracy was 82.1% on dataset D."
        rec, review, claim = reviewed(quote, quote.replace("minimum", "maximum"))
        review["decisions"][0]["claims"].append(
            dict(kind="qualitative", text="Model A was assessed.", evidence_ids=claim["evidence_ids"]))
        original = deepcopy(review)
        checks = []
        self.assertFalse(apply_review_decisions([rec], TOPIC, payload=review, checks=checks))
        self.assertEqual([row["review_status"] for row in checks], ["blocked_quantity"] * 2)
        self.assertEqual(checks[0]["issues"], MISMATCH)
        self.assertIn("最高值", checks[0]["核对提示"])
        self.assertIn("最低值", checks[0]["核对提示"])
        self.assertEqual(checks[0]["原句"], quote)
        corrected = deepcopy(review)
        corrected["decisions"][0]["claims"][0]["text"] = quote
        self.assertEqual(len(apply_review_decisions([rec], TOPIC, payload=corrected)), 1)
        self.assertEqual(review, original)
