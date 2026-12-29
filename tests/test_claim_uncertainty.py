"""Explicit uncertainty labels on a single quantitative reading."""
from copy import deepcopy
import unittest

from litsearch.claim_checks import check_quantities
from litsearch.evidence import apply_review_decisions
from tests.test_claim_checks import TOPIC, check, reviewed

MISMATCH = "uncertainty_mismatch"


class UncertaintyTests(unittest.TestCase):
    def test_same_reading_with_opposite_labels(self):
        for a, b, value, unit in (
            ("The standard deviation of accuracy was 2.1%.", "准确率的标准误为2.1%。", "2.1", "%"),
            ("标准差为2.1%。", "Standard error of the mean: 2.1%.", "2.1", "%"),
            ("Accuracy (standard deviation: 2.1%).", "Accuracy (standard error: 2.1%).", "2.1", "%"),
            ("Latency was 8 ± 2 ms (standard deviation).",
             "Latency was 8 ± 2 ms (standard error of the mean).", "8 ± 2", "ms"),
            ("Accuracy (mean ± SD) was 82 ± 2%.", "Accuracy (mean ± SEM) was 82 ± 2%.", "82 ± 2", "%"),
            ("Mean ± SD: 82% ± 2%.", "Mean ± SE: 82% ± 2%.", "82 ± 2", "%"),
            ("准确率为82%±2%（标准差）。", "准确率为82%±2%（标准误差）。", "82 ± 2", "%"),
        ):
            with self.subTest(a=a, b=b):
                self.assertEqual(check(a, b, value, unit)["issues"], [MISMATCH])
                self.assertEqual(check(b, a, value, unit)["issues"], [MISMATCH])

    def test_cross_page_label_outside_the_selected_span(self):
        excerpt = "accuracy was 2.1%"
        for source in ("The standard deviation of\n[[PAGE 2]]\naccuracy was 2.1%.",
                       "The accuracy was 2.1%\n[[PAGE 2]]\n(standard deviation)."):
            target = {"excerpt": excerpt, "subject": "accuracy", "evidence_id": "a"}
            for prefix in ("Standard error of ", "Standard deviation of ", ""):
                with self.subTest(source=source, prefix=prefix):
                    result = check_quantities(prefix + excerpt, {"value": "2.1", "unit": "%"},
                                              [{"id": "a", "quote": source}], target)
                    self.assertEqual(result["issues"], [MISMATCH] if prefix == "Standard error of " else [])
                    match, = result["matches"]
                    self.assertEqual(source[match["start"]:match["end"]], "2.1%")

    def test_equivalent_or_unlabelled_values_are_unchanged(self):
        for a, b in (
            ("Standard deviation of accuracy: 82.1%.", "准确率的标准差为82.1%。"),
            ("Standard error: 82.1%.", "标准误差为82.1%。"),
            ("Standard error of the mean: 82.1%.", "标准误为82.1%。"),
            ("Standard deviation of accuracy: 82.1%.", "Accuracy was 82.1%."),
        ):
            with self.subTest(a=a, b=b):
                self.assertFalse(check(a, b)["issues"] or check(b, a)["issues"])
        for suffix in ("", " (SEM)", " (mean ± SEM)", " (标准误)"):
            self.assertFalse(check("Mean ± SE: 82 ± 2%.", f"82 ± 2%{suffix}.", "82 ± 2")["issues"])

    def test_neither_group_names_nor_unexplained_abbreviations_define_an_error(self):
        for source in (
            "SD: 82.1%.", "Model SD accuracy was 82.1%.", "The result in group SD was 82.1%.",
            "SEM imaging showed 82.1%.", "The SEM fit was 82.1%.", "Accuracy was 82.1% (SE).",
            "The SD card was 82.1% full.", "Mean ± SD: 82.1%.", "Relative standard deviation: 82.1%.",
            "模型（标准差）准确率为82.1%。", "相对标准差为82.1%。", "Standard deviation was not reported. Accuracy was 82.1%.",
            "Standard deviation and standard error: 82.1%.", "The standard error was 82.1% (standard deviation).",
            "The standard deviation was 82.1% (SE).", "Accuracy was 82.1% (standard error) or (standard deviation).",
            "The standard deviation must be 82.1%.", "The standard error was 82.1% or less as required.",
            "Accuracy was 82.1% (standard deviation) at most.", "要求标准误为82.1%。",
        ):
            for lead in ("Standard error", "Standard deviation"):
                with self.subTest(source=source, lead=lead):
                    self.assertNotIn(MISMATCH, check(lead + ": 82.1%.", source)["issues"])
        for label in ("SEM", "SD", "SE", "SD/SEM", "mean ± SD and SEM"):
            self.assertNotIn(MISMATCH, check("Mean ± SD: 82 ± 2%.", f"82 ± 2% ({label}).", "82 ± 2")["issues"])

    def test_conditions_outside_parentheses_and_long_lead_ins_are_not_results(self):
        for phrase in (
            "Accuracy (standard deviation: 82.1%) was required.",
            "Accuracy (standard deviation: 82.1%) is a goal.",
            "The protocol requires, e.g., standard deviation: 82.1%.",
            "Samples were excluded with standard deviation of accuracy: 82.1%.",
            "This was not a result, " + "background material " * 9 + ", standard deviation: 82.1%.",
            "达标条件：标准差为82.1%。", "Was the standard deviation of accuracy 82.1%?",
        ):
            with self.subTest(phrase=phrase):
                self.assertNotIn(MISMATCH, check("Standard error: 82.1%.", phrase)["issues"])
        self.assertNotIn(MISMATCH, check("Mean ± SEM: 82 ± 2%.",
                                        "Calibration specification: mean ± SD: 82 ± 2%.", "82 ± 2")["issues"])

    def test_paragraph_breaks_and_real_page_markers_are_distinct(self):
        for gap, expected in (("\n\n", []), ("\r\n \r\n", []), ("\n\n[[PAGE 2]]\n", [MISMATCH])):
            with self.subTest(gap=gap):
                source = "Accuracy was 82 ± 2%" + gap + "(Mean ± SD)"
                self.assertEqual(check("Accuracy was 82 ± 2% (mean ± SEM).", source, "82 ± 2")["issues"], expected)
                source = "Standard deviation:" + gap + "82.1%."
                self.assertEqual(check("Standard error: 82.1%.", source)["issues"], expected)

    def test_a_second_percentage_still_requires_attribution(self):
        detail = "(standard deviation: 2.1%) across independent validation datasets with different recording conditions."
        claim = "Standard error of accuracy was 2.1%."
        self.assertEqual(check(claim, "Accuracy " + detail, "2.1")["issues"], [MISMATCH])
        mixed = check(claim, "Accuracy was 88.3% " + detail, "2.1")
        self.assertIn("ambiguous_attribution", mixed["issues"])
        self.assertNotIn(MISMATCH, mixed["issues"])

    def test_do_not_replace_an_existing_diagnosis(self):
        for a, b, expected in (
            ("Standard deviation: 82.1%.", "Standard error: 83.1%.", "context_value_or_unit_not_in_quote"),
            ("Standard deviation: 82.1%.", "Standard error: 82.1% or 90%.", "ambiguous_attribution"),
            ("Group A standard deviation was 82.1%.", "Group B standard error was 82.1%.",
             "subject_or_condition_mismatch"),
            ("Mean accuracy was 82.1% (standard deviation).", "Median accuracy was 82.1% (standard error).",
             "statistic_mismatch"),
        ):
            with self.subTest(a=a, b=b):
                issues = check(a, b)["issues"]
                self.assertIn(expected, issues)
                self.assertNotIn(MISMATCH, issues)

    def test_one_mislabelled_reading_holds_both_claims_until_corrected(self):
        source = "Model A standard deviation of accuracy was 2.1% on dataset D."
        rec, review, claim = reviewed(source, source.replace("deviation", "error"), "2.1")
        review["decisions"][0]["claims"].append(
            dict(kind="qualitative", text="Model A was assessed.", evidence_ids=claim["evidence_ids"]))
        saved = deepcopy(review)
        checks = []
        self.assertEqual(apply_review_decisions([rec], TOPIC, payload=review, checks=checks), [])
        self.assertEqual([row["review_status"] for row in checks], ["blocked_quantity"] * 2)
        self.assertEqual(checks[0]["issues"], MISMATCH)
        self.assertIn("标准差", checks[0]["核对提示"])
        self.assertIn("标准误", checks[0]["核对提示"])
        self.assertEqual(checks[0]["原句"], source)
        revised = deepcopy(review)
        revised["decisions"][0]["claims"][0]["text"] = source
        self.assertEqual(len(apply_review_decisions([rec], TOPIC, payload=revised)), 1)
        self.assertEqual(rec.review_status, "approved")
        self.assertEqual(review, saved)
