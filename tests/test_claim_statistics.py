"""A shared value cannot turn an explicit median into a mean, or vice versa."""
from copy import deepcopy
import unittest

from litsearch.claim_checks import check_quantities
from litsearch.evidence import apply_review_decisions
from tests.test_claim_checks import TOPIC, check, reviewed

MISMATCH = "statistic_mismatch"


class StatisticTests(unittest.TestCase):
    def test_opposite_labels_on_the_same_reading(self):
        for mean, median in (
            ("Mean accuracy was 82.1%.", "The median accuracy was 82.1%."),
            ("Results\nMean accuracy was 82.1%.", "Results\nMedian accuracy was 82.1%."),
            ("平均准确率为82.1%。", "准确率的中位数为82.1%。"),
            ("准确率均值为82.1%。", "Median accuracy was 82.1%."),
            ("准确率为82.1%（平均值）。", "中位准确率为82.1%。"),
            ("Accuracy: mean = 82.1%.", "Accuracy: median = 82.1%."),
            ("The mean accuracy at week 4 was 82.1%.", "The median accuracy at week 4 was 82.1%."),
            ("Mean model accuracy was 82.1%.", "Median model accuracy was 82.1%."),
            ("Mean accuracy was approximately 82.1%.", "Median accuracy was approximately 82.1%."),
            ("平均准确率约为82.1%。", "准确率中位数约为82.1%。"),
            ("Mean accuracy across five folds was 82.1%.", "Median accuracy was 82.1% across five folds."),
            ("Mean accuracy in the test cohort was 82.1%.", "Median accuracy in the test cohort was 82.1%."),
            ("The mean precision was 82.1%.", "Precision was 82.1% (median)."),
            ("Model A mean accuracy was 82.1%.", "Model A median\n[[PAGE 3]]\naccuracy was 82.1%."),
        ):
            with self.subTest(mean=mean, median=median):
                for claim, source in ((mean, median), (median, mean)):
                    if "[[PAGE " not in claim:
                        self.assertEqual(check(claim, source)["issues"], [MISMATCH])

    def test_scores_and_measurements_keep_their_statistic(self):
        for mean, median, value, unit in (
            ("Mean AUC was 0.82.", "Median AUC was 0.82.", "0.82", "not_applicable"),
            ("Mean voltage was 8 V.", "Voltage was 8 V (median).", "8", "V"),
            ("温度均值为25℃。", "温度中位数为25℃。", "25", "℃"),
            ("Latency (mean) was 6.4 ms.", "Median latency was 6.4 ms.", "6.4", "ms"),
        ):
            with self.subTest(mean=mean):
                self.assertEqual(check(mean, median, value, unit)["issues"], [MISMATCH])
                self.assertEqual(check(median, mean, value, unit)["issues"], [MISMATCH])

    def test_original_card_controls_a_narrowed_reading(self):
        for source in ("The median accuracy was 82.1%.",
                       "The median\n[[PAGE 3]]\naccuracy was 82.1%.",
                       "The accuracy was 82.1% (median).",
                       "The accuracy was 82.1%\n[[PAGE 3]]\n(median)."):
            card = {"id": "a", "quote": source}
            target = {"excerpt": "accuracy was 82.1%", "subject": "accuracy", "evidence_id": "a"}
            for adjective in ("Mean ", "Median ", ""):
                with self.subTest(source=source, adjective=adjective):
                    result = check_quantities(adjective + target["excerpt"], {"value": "82.1", "unit": "%"},
                                              [card], target)
                    self.assertEqual(result["issues"], [MISMATCH] if adjective == "Mean " else [])
                    match, = result["matches"]
                    self.assertEqual(source[match["start"]:match["end"]], "82.1%")

    def test_equivalent_labels_and_unlabelled_results_are_unchanged(self):
        for a, b in (
            ("Mean accuracy was 82.1%.", "准确率均值为82.1%。"),
            ("Median precision was 82.1%.", "精确率的中位数为82.1%。"),
            ("Mean accuracy was 82.1%.", "Accuracy was 82.1%."),
            ("Accuracy was 82.1%.", "Median accuracy was 82.1%."),
            ("Accuracy was 82.1% (mean).", "The mean accuracy was 82.1%."),
        ):
            with self.subTest(a=a, b=b):
                self.assertFalse(check(a, b)["issues"])
                self.assertFalse(check(b, a)["issues"])

    def test_unrelated_words_and_metric_names_do_not_supply_a_statistic(self):
        for source in (
            "Median latency was recorded. Accuracy was 82.1%.",
            "Accuracy was 82.1% (median latency was evaluated separately).",
            "Accuracy was 82.1%. The median was not reported.",
            "A median filter was used. Accuracy was 82.1%.",
            "Model Median accuracy was 82.1%.",
            "Mean and median accuracy: 82.1%.",
            "Mean/median accuracy was 82.1%.",
            "Mean (median) accuracy was 82.1%.",
            "准确率的平均值与中位数为82.1%。",
            "Above the median accuracy was 82.1%.",
            "The non-median accuracy was 82.1%.",
            "Accuracy and median age were recorded. Accuracy was 82.1%.",
            "中位数未报告，准确率为82.1%。",
        ):
            with self.subTest(source=source):
                self.assertNotIn(MISMATCH, check("Mean accuracy was 82.1%.", source)["issues"])
        for source in ("Mean absolute error was 82.1%.", "The average precision was 82.1%.",
                       "These results mean accuracy was 82.1%.", "This might mean accuracy was 82.1%.",
                       "The reported results mean accuracy was 82.1%.", "Does this mean accuracy was 82.1%?",
                       "平均绝对误差为82.1%。", "Model Mean accuracy was 82.1%."):
            with self.subTest(source=source):
                self.assertNotIn(MISMATCH, check("The median was 82.1%.", source)["issues"])

    def test_other_failures_keep_their_diagnosis(self):
        wrong = check("Mean accuracy was 82.1%.", "Median accuracy was 81.2%.")
        self.assertIn("context_value_or_unit_not_in_quote", wrong["issues"])
        self.assertNotIn(MISMATCH, wrong["issues"])
        mixed = check("Mean accuracy was 82.1%.", "Median accuracy was 82.1% and mean accuracy was 92.1%.")
        self.assertIn("ambiguous_attribution", mixed["issues"])
        self.assertNotIn(MISMATCH, mixed["issues"])

    def test_conflict_holds_the_paper_until_reviewed_again(self):
        quote = "Model A median accuracy was 82.1% on dataset D."
        rec, review, claim = reviewed(quote, quote.replace("median", "mean"))
        review["decisions"][0]["claims"].append(
            dict(kind="qualitative", text="Model A was assessed.", evidence_ids=claim["evidence_ids"]))
        original = deepcopy(review)
        checks = []
        self.assertEqual(apply_review_decisions([rec], TOPIC, payload=review, checks=checks), [])
        self.assertEqual(rec.review_status, "blocked_quantity")
        self.assertEqual([row["review_status"] for row in checks], ["blocked_quantity"] * 2)
        self.assertEqual(checks[0]["issues"], MISMATCH)
        self.assertIn("均值", checks[0]["核对提示"])
        self.assertIn("中位数", checks[0]["核对提示"])
        self.assertEqual(checks[0]["原句"], quote)
        self.assertEqual(review, original)
        fixed = deepcopy(review)
        fixed["decisions"][0]["claims"][0]["text"] = quote
        self.assertEqual(len(apply_review_decisions([rec], TOPIC, payload=fixed)), 1)
        self.assertEqual(rec.review_status, "approved")
        self.assertEqual(review, original)
