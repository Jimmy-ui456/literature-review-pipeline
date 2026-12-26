"""Numeric review must compare the complete printed expression on the card."""
import copy
import unittest

from litsearch.evidence import apply_review_decisions
from litsearch.quantities import reading_key, readings
from tests.test_claim_checks import TEXT, TOPIC, check, reviewed


class SymbolBoundaryTests(unittest.TestCase):
    def test_comparison_or_small_sign_cannot_disappear_in_either_direction(self):
        for operator in ("≠", "!= ", "<>", "≦", "≧", "≪", "≫", "≳", "≲", "≃", "≅",
                         "∼", "~= ", "=\u0338 ", "﹣", "﹢", "﹤", "﹥", "−\u200b",
                         "=\u0338\u200b", "<\u0338\u200b\u200b", "− \u200b", "≠ \u200b "):
            with self.subTest(operator=operator):
                value = operator + "82.1"
                source = TEXT.replace("82.1", value)
                item, = readings(source)
                self.assertEqual(item.text, value + "%")
                self.assertEqual(source[item.start:item.end], item.text)
                self.assertEqual(item.key, reading_key(value, "%"))
                self.assertFalse(check(source, source, value)["issues"])
                self.assertTrue(check(TEXT, source)["issues"])
                self.assertTrue(check(source, TEXT, value)["issues"])

    def test_hyphenated_ranges_retain_both_endpoints(self):
        for separator in ("‐", "‑", "‒"):
            for unit in ("%", "ms", "mV", "mg/L"):
                with self.subTest(separator=separator, unit=unit):
                    value = "52.3" + separator + "82.1"
                    for left in ("52.3", "52.3 " + unit):
                        raw = left + separator + "82.1 " + unit
                        source = f"Value {raw}."
                        item, = readings(source)
                        self.assertEqual(item.text, raw)
                        self.assertEqual(item.key, reading_key(value, unit))
                        self.assertFalse(check(source, source, value, unit)["issues"])
                        for endpoint in ("52.3", "82.1"):
                            self.assertTrue(check(f"Value {endpoint} {unit}.", source, endpoint, unit)["issues"])

    def test_scores_keep_the_operator_on_both_sides_of_the_metric_name(self):
        for value in ("≠0.91", "≳ 0.91", "0.73‑0.91"):
            for source in (f"Accuracy was {value}.", f"{value} accuracy."):
                with self.subTest(source=source):
                    item, = readings(source)
                    self.assertEqual(item.text, value)
                    self.assertEqual(item.key, reading_key(value, ""))
                    self.assertTrue(check("Accuracy was 0.91.", source, "0.91", "not_applicable")["issues"])

    def test_omitted_operator_holds_the_paper_and_can_be_corrected(self):
        for value in ("≠82.1", "﹣82.1", "52.3‑82.1"):
            with self.subTest(value=value):
                source = TEXT.replace("82.1", value)
                record, review, claim = reviewed(quote=source)
                review["decisions"][0]["claims"].append(
                    dict(kind="qualitative", text="The model was evaluated.", evidence_ids=claim["evidence_ids"]))
                original = copy.deepcopy((record.evidence, review))
                rows = []
                self.assertFalse(apply_review_decisions([record], TOPIC, payload=review, checks=rows))
                self.assertEqual([r["review_status"] for r in rows], ["blocked_quantity"] * 2)
                self.assertEqual((record.evidence, review), original)
                claim["text"] = source
                claim["context"]["value"] = value
                restored, = apply_review_decisions([record], TOPIC, payload=review)
                self.assertEqual(len(restored["claims"]), 2)
                self.assertEqual(record.review_status, "approved")

    def test_ordinary_sentence_punctuation_and_existing_comparisons_still_work(self):
        for value in ("82.1", "−82.1", "≤ 82.1", "≈82.1", "52.3–82.1", "52.3—82.1"):
            sample = f"A result — {value}%."
            with self.subTest(value=value):
                item, = readings(sample)
                self.assertEqual(item.text, value + "%")
                self.assertFalse(check(sample, sample, value)["issues"])

    def test_a_statistic_keeps_the_entire_operator(self):
        for raw in ("p ≠ 0.05", "n ≳ 120", "r != 0.91"):
            with self.subTest(raw=raw):
                item, = readings(raw)
                self.assertEqual(item.text, raw)
                self.assertFalse(check(raw, raw, raw, "not_applicable")["issues"])

    def test_tail_of_a_range_or_exponent_is_not_a_separate_measurement(self):
        for raw, tail in (("35~82.1%", "~82.1"), ("35～82.1%", "~82.1"),
                          ("1.3e‑2%", "2"), ("1.3e‐2%", "2"), ("1.3×10‑2%", "2"),
                          ("1.3e‑ 2%", "2"), ("1.3 E ‐ 2%", "2"),
                          ("1.3e–2%", "2"), ("1.3E—2%", "2")):
            with self.subTest(raw=raw):
                self.assertTrue(check(tail + "%", raw, tail)["issues"])

    def test_zero_width_break_between_digits_neither_joins_nor_truncates_a_reading(self):
        for damaged, suffix in (("8\u200b2.1", "2.1"), ("1\u200b82.1", "82.1"),
                                ("0.\u200b91", "91"), ("1\u200b.2", ".2"),
                                ("1\u200b.\u200b2", "2"), ("1\u200b 82.1", "82.1")):
            with self.subTest(damaged=damaged):
                self.assertFalse(readings("Accuracy was " + damaged + "%"))
                for value in (suffix, damaged.replace("\u200b", "")):
                    self.assertTrue(check(value + "%", damaged + "%", value)["issues"])
        self.assertEqual([r.text for r in readings("Result\u200b82.1%")], ["82.1%"])

    def test_an_operator_does_not_license_a_partial_or_malformed_expression(self):
        for raw, tail in (("<~82.1%", "~82.1"), ("x/<82.1%", "<82.1"),
                          ("3,<82.1%", "<82.1"), ("35 -~82.1%", "~82.1"),
                          ("35~ 82.1%", "82.1"), ("35 ~82.1%", "~82.1"),
                          ("AUC﹢\u200b82.1%", "82.1")):
            with self.subTest(raw=raw):
                self.assertTrue(check(tail + "%", raw, tail)["issues"])
        self.assertEqual([r.text for r in readings("Accuracy≠82.1%")], ["≠82.1%"])
        self.assertEqual([r.text for r in readings("Model A12 ~82.1%")], ["~82.1%"])
        self.assertFalse(readings("n = 35~82.1%"))

    def test_unrelated_measurements_are_not_a_single_range(self):
        for raw, expected in (("Processing time 52.3 ms ‒ 82.1% accuracy.", ["52.3 ms", "82.1%"]),
                              ("82.1%‑5 ms", ["82.1%", "5 ms"]),
                              ("p≤0.05 ‒ r=0.6", ["p≤0.05", "r=0.6"])):
            with self.subTest(raw=raw):
                self.assertEqual([r.text for r in readings(raw)], expected)
