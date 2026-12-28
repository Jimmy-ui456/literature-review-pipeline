"""Keep confidence labels with their percentage, including in excerpts."""
from copy import deepcopy
import unittest

from litsearch.claim_checks import check_quantities, snapshot_contains_quote
from litsearch.evidence import apply_review_decisions
from tests.test_claim_checks import TOPIC, check, reviewed


POINT = "Model A accuracy was 95%"
INTERVAL = "Model A accuracy was evaluated with a 95% confidence interval."
MISMATCH = "confidence_role_mismatch"


def selected(text, source, excerpt):
    return check_quantities(text, {"value": "95", "unit": "%"}, [{"id": "a", "quote": source}],
                            {"evidence_id": "a", "subject": "accuracy", "excerpt": excerpt})


class ConfidenceReadingTests(unittest.TestCase):
    def test_percentage_does_not_transfer_between_a_score_and_an_interval(self):
        for suffix in (" CI", "CI", " ci", " CIs", " Confidence Interval", " confidence intervals",
                       "  confidence\ninterval", "-confidence interval", " " * 48 + "CI",
                       "置信区间", "的置信区间", "置信水平", " confidence level", "置信度"):
            with self.subTest(suffix=suffix):
                labeled = POINT + suffix + "."
                self.assertIn(MISMATCH, check(POINT, labeled, "95")["issues"])
                self.assertIn(MISMATCH, check(labeled, POINT, "95")["issues"])
        self.assertFalse(check("Model A accuracy had a 95% CI.", INTERVAL, "95")["issues"])
        self.assertFalse(check("准确率的95%置信区间。", INTERVAL, "95")["issues"])

    def test_leading_levels_and_scores_keep_their_own_roles(self):
        for source in ("At a confidence level of 95%, accuracy was assessed.",
                       "Model A accuracy was evaluated at a confidence level set to 95%.",
                       "测量准确率时，置信水平设为95%。", "准确率的置信度为95%。"):
            with self.subTest(source=source):
                self.assertIn(MISMATCH, check("Accuracy was 95%.", source, "95")["issues"])
        self.assertIn(MISMATCH, check("Model A accuracy had a 95% confidence score.", INTERVAL, "95")["issues"])
        self.assertIn(MISMATCH, check("Accuracy was 95 percent.", "Accuracy had a 95 percent CI.", "95",
                                      "percent")["issues"])

    def test_an_independent_interval_or_a_similar_word_does_not_change_the_point(self):
        for suffix in (" (CI: 0.81–0.97).", ". A CI was reported separately.", " on CIFAR.",
                       " in CI runs.", " CI-tested.", ", with a confidence interval."):
            with self.subTest(suffix=suffix):
                self.assertFalse(check(POINT, POINT + suffix, "95")["issues"])
        quote = POINT + " (95% CI: 90–99%)."
        self.assertIn("ambiguous_attribution", check(POINT, quote, "95")["issues"])
        detail = selected(POINT, quote, POINT)
        self.assertFalse(detail["issues"])
        match, = detail["matches"]
        self.assertEqual(match["start"], quote.index("95%"))

    def test_leading_interval_labels_and_punctuated_abbreviations_survive_pages(self):
        for source in ("Model A accuracy, CI 95%.", "Model A accuracy CI of 95%.",
                       "Model A accuracy was estimated at a CI level of 95%.",
                       "Model A accuracy, 置信区间为95%。", "Model A accuracy had a 95% C.I.",
                       "Model A accuracy, CI\n[[PAGE 3]]\n95%.",
                       "Model A accuracy, 95%\n[[PAGE 3]]\nCI."):
            with self.subTest(source=source):
                self.assertIn(MISMATCH, check(POINT, source, "95")["issues"])
                self.assertIn(MISMATCH, check(source, POINT, "95")["issues"])
        for owner in ("Model CI", "Group CI", "Device CI"):
            with self.subTest(owner=owner):
                source = "The accuracy of " + owner + " was 95%."
                self.assertFalse(check(owner + " accuracy was 95%.", source, "95")["issues"])

    def test_no_role_diagnosis_without_a_unique_matching_percentage(self):
        for text, issue in (
            (INTERVAL.replace("95%", "96%"), "numeric_hint_not_in_evidence_quote"),
            ("Model A accuracy was not measured.", "context_value_or_unit_not_in_claim"),
            (INTERVAL + " " + INTERVAL, "ambiguous_attribution"),
        ):
            with self.subTest(text=text):
                result = check(text, INTERVAL, "95")
                self.assertIn(issue, result["issues"])
                self.assertNotIn(MISMATCH, result["issues"])

    def test_trimming_a_confidence_marker_cannot_justify_a_point_value(self):
        prefix = INTERVAL.removesuffix(" confidence interval.")
        for gap in (" ", "\n[[PAGE 3]]\n"):
            with self.subTest(gap=gap):
                quote = prefix + gap + "confidence interval."
                self.assertIn(MISMATCH, check(POINT, quote, "95")["issues"])
                self.assertIn("invalid_attribution", selected(POINT, quote, prefix)["issues"])
                self.assertFalse(snapshot_contains_quote(quote, prefix))
                self.assertTrue(snapshot_contains_quote(quote, quote))
                result = selected(INTERVAL, quote, quote)
                self.assertFalse(result["issues"])
                match, = result["matches"]
                self.assertEqual(quote[match["start"]:match["end"]], "95%")

    def test_one_wrong_value_holds_the_paper_until_the_wording_is_corrected(self):
        rec, payload, claim = reviewed(INTERVAL, POINT, "95")
        payload["decisions"][0]["claims"].append(
            dict(kind="qualitative", text="Model A was assessed.", evidence_ids=claim["evidence_ids"]))
        original = deepcopy(payload)
        checks = []
        self.assertFalse(apply_review_decisions([rec], TOPIC, payload=payload, checks=checks))
        self.assertEqual([r["review_status"] for r in checks], ["blocked_quantity"] * 2)
        self.assertIn(MISMATCH, checks[0]["issues"])
        self.assertIn("置信区间", checks[0]["核对提示"])
        self.assertEqual(checks[0]["原句"], INTERVAL)
        self.assertEqual(payload, original)
        revised = deepcopy(payload)
        revised["decisions"][0]["claims"][0]["text"] = INTERVAL
        self.assertEqual(len(apply_review_decisions([rec], TOPIC, payload=revised)), 1)
        self.assertEqual(payload, original)
