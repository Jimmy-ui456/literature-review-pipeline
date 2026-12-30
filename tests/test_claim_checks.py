"""Independent controls for the claim/card boundary. All examples are synthetic."""
from __future__ import annotations

import csv
import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from litsearch import claim_checks
from litsearch.claim_checks import check_quantities
from litsearch.cli import _validate_args, build_parser, run
from litsearch.evidence import apply_review_decisions, build_evidence_cards, review_template
from litsearch.models import Record
from litsearch.outputs import write_records_json
from litsearch.quantities import QuantitySignal, classify_quantity_signal, readings
from litsearch.topics import keyword_topic

TEXT = "Model A accuracy was 82.1% on dataset D."
TWO = "Model A accuracy was 82.1% and model B accuracy was 92.1% on dataset D."
TOPIC = keyword_topic(["accuracy"])


def reviewed(quote=TEXT, text=TEXT, value="82.1", unit="%", **fields):
    rec = Record(title="Synthetic model accuracy benchmark", doi="10.1234/test-only",
                 abstract=quote, identity_status="verified", verified_abstract=quote)
    rec.relevance_status = "direct_candidate"
    build_evidence_cards(rec, TOPIC)
    review = review_template([rec], TOPIC)
    context = dict.fromkeys(("product", "host", "strain", "intervention", "comparator", "cultivation",
                             "medium", "time", "scale", "limitations"), "not_applicable")
    context.update(metric="other", value=value, unit=unit, **fields)
    claim = dict(kind="quantitative", text=text, context=context, evidence_ids=[rec.evidence[0]["id"]])
    review["decisions"][0].update(decision="include", reviewer="Fixture reviewer",
                                  reason="Synthetic software test", claims=[claim])
    return rec, review, claim


def check(text, quote, value="82.1", unit="%", **extra):
    return check_quantities(text, dict(value=value, unit=unit, **extra), [{"id": "a", "quote": quote}])


class NumericBoundaryTests(unittest.TestCase):
    def test_identical_readings_avoid_self_comparison_but_keep_ownership_checks(self):
        text = TEXT.replace("was", "was at least")
        with patch.object(claim_checks, "_qualifiers", wraps=claim_checks._qualifiers) as modifiers, \
                patch.object(claim_checks, "_shared_value", wraps=claim_checks._shared_value) as shared:
            self.assertFalse(check(text, text)["issues"])
            modifiers.assert_not_called()
            shared.assert_called_once()
            changed = check(TEXT, text)
            self.assertIn("subject_or_condition_mismatch", changed["issues"])
            self.assertIn("value_relation", changed["conflicting_fields"])
            self.assertIn("unverified_qualifier", check(text, TEXT)["issues"])
        self.assertIn("metric", check(text, text, metric="recall")["conflicting_fields"])
        for quote in ("Model A accuracy was 72.1 and 82.1%.", "Model A and model B had accuracy 82.1%."):
            with self.subTest(quote=quote):
                self.assertIn("ambiguous_attribution", check(quote, quote)["issues"])

    def test_equal_raw_quotes_can_reveal_a_different_qualifier_across_pages(self):
        for text, field in (
            ("Model A accuracy was less than\n[[PAGE 3]]\n82.1%.", "value_relation"),
            ("Model A accuracy did not\n[[PAGE 3]]\nimprove by 82.1%.", "change_negation"),
            ("The accuracy was 82.1%\n[[PAGE 3]]\nor higher.", "trailing_limit"),
        ):
            with self.subTest(field=field):
                result = check(text, text)
                self.assertIn("subject_or_condition_mismatch", result["issues"])
                self.assertIn(field, result["conflicting_fields"])
                match, = result["matches"]
                self.assertEqual(text[match["start"]:match["end"]], "82.1%")

    def test_stacked_negations_cannot_be_shortened_to_a_single_negative(self):
        for full, shortened in (
            ("did not fail to rise to ", "did not rise to "),
            ("never failed to decrease by ", "failed to decrease by "),
            ("didn't fail to improve by ", "did not improve by "),
            ("never failed to exceed ", "at most "),
            ("had not failed to reach ", "did not reach "),
            ("并非未能提高到", "未能提高到"),
            ("并非 未能提高到", "未能提高到"),
            ("不是没能降低至", "没能降低至"),
        ):
            with self.subTest(full=full):
                phrase, single = full + "82.1%", shortened + "82.1%"
                self.assertTrue(check(single, phrase)["issues"])
                self.assertTrue(check(phrase, single)["issues"])
                self.assertTrue(check("82.1%", phrase)["issues"])
                self.assertFalse(check(phrase, phrase)["issues"])

    def test_a_failed_change_is_neither_an_observed_change_nor_a_point_estimate(self):
        for failed, equivalent, positive in (
            ("failed to rise to ", "did not rise to ", "rose to "),
            ("failed to increase by ", "didn't increase by ", "increased by "),
            ("fails to decrease by ", "does not decrease by ", "decreased by "),
            ("fail to improve by ", "did not improve by ", "improved by "),
            ("failed to improve to ", "didn't improve to ", "improved to "),
            ("cannot improve to ", "can't improve to ", "improves to "),
            ("未能改善至", "没有改善到", "改善到"),
            ("不能提升到", "无法提高至", "提升到"),
            ("failed to drop to ", "did not drop to ", "dropped to "),
            ("has not risen to ", "hasn't risen to ", "rose to "),
            ("has not fallen to ", "did not fall to ", "fell to "),
            ("未能提高到", "没有提高到", "提高到"),
            ("未能 提高到", "未能提高到", "提高到"),
            ("没能\n下降至", "没能下降至", "下降至"),
            ("没能下降至", "未下降至", "下降至"),
            ("没有能增加到", "没增加到", "增加到"),
            ("未能降低至", "并未降低至", "降低至"),
        ):
            with self.subTest(failed=failed):
                negative, same, actual = (phrase + "82.1%" for phrase in (failed, equivalent, positive))
                for a, b in ((negative, actual), (actual, negative), ("82.1%", negative)):
                    self.assertIn("change_negation", check(a, b)["conflicting_fields"])
                self.assertFalse(check(negative, same)["issues"])
                self.assertFalse(check(same, negative)["issues"])
                self.assertFalse(check(actual, actual)["issues"])
        for quote in ("The first test failed, but accuracy rose to 82.1%.", "未能完成初测，准确率提高到82.1%。"):
            self.assertFalse(check("Accuracy rose to 82.1%.", quote)["issues"])

    def test_improvement_needs_support_but_has_no_implicit_direction(self):
        endpoint = "Error improved to 82.1%."
        for other in ("Error fell to 82.1%.", "Error rises to 82.1%.", "Error improved by 82.1%.",
                      "Error falls to 82.1%.", "Error drops to 82.1%.", "Error gains 82.1%."):
            with self.subTest(other=other):
                self.assertTrue(check(endpoint, other)["issues"])
                self.assertTrue(check(other, endpoint)["issues"])
        self.assertIn("unverified_qualifier", check(endpoint, "Error was 82.1%.")["issues"])
        self.assertFalse(check("Error was 82.1%.", endpoint)["issues"])
        self.assertFalse(check(endpoint, "The first test failed to improve. " + endpoint)["issues"])
        self.assertFalse(check("改善至82.1%。", endpoint)["issues"])
        self.assertIn("change_basis", check("改善了82.1%。", endpoint)["conflicting_fields"])
        self.assertTrue(check(endpoint, "Error did not fail to improve to 82.1%.")["issues"])

    def test_percentage_before_improvement_is_a_change_with_its_own_negation(self):
        for noun, verb in (("improvement", "improved"), ("increase", "increased")):
            with self.subTest(noun=noun):
                observed = f"Accuracy {verb} by 82.1%."
                change = f"82.1% {noun} in accuracy."
                self.assertFalse(check(observed, f"An {change}")["issues"])
                self.assertIn("change_basis", check("Accuracy was 82.1%.", change)["conflicting_fields"])
                for negated in ("No ", "There was not an ", "The run ended without an "):
                    self.assertIn("change_negation", check(observed, negated + change)["conflicting_fields"])
                    before = f"{negated}{noun} of 82.1% in accuracy."
                    self.assertIn("change_negation", check(observed, before)["conflicting_fields"])
        self.assertTrue(check("Accuracy improved by 82.1%.", "An 82.1% decrease in accuracy.")["issues"])

    def test_a_leading_bound_keeps_the_change_and_its_negation(self):
        for bound in ("at least ", "approximately ", "less than "):
            with self.subTest(bound=bound):
                reading = bound + "82.1%"
                point = "Accuracy was " + reading
                increase = "Accuracy improved by " + reading
                negative = "Accuracy did not improve by " + reading
                suffix = reading + " improvement in accuracy"
                self.assertFalse(check(increase, suffix)["issues"])
                self.assertFalse(check(negative, negative)["issues"])
                self.assertIn("change_negation", check(increase, negative)["conflicting_fields"])
                for source in (increase, negative, suffix):
                    self.assertIn("change_basis", check(point, source)["conflicting_fields"])
                self.assertTrue(check("Accuracy improved by 82.1%", increase)["issues"])
        self.assertTrue(check("准确率提升至约82.1%。", "准确率未能提升至约82.1%。")["issues"])

    def test_no_significant_improvement_is_not_a_claim_of_no_improvement(self):
        for plain, qualified, negative, denied in (
            ("improved to ", "improved significantly to ",
             "did not improve to ", "did not improve significantly to "),
            ("improved by ", "significantly improved by ",
             "did not improve by ", "did not significantly improve by "),
            ("improvement of ", "significant improvement of ",
             "no improvement of ", "no significant improvement of "),
            ("提升至", "显著提升至", "未提升至", "未显著提升至"),
        ):
            with self.subTest(plain=plain):
                a, b, c, d = (fragment + "82.1%" for fragment in (plain, qualified, negative, denied))
                self.assertFalse(check(a, b)["issues"])
                self.assertFalse(check(d, d)["issues"])
                for claim, quote in ((b, a), (a, d), (c, d), (d, c), (d, b), (b, d)):
                    self.assertTrue(check(claim, quote)["issues"], (claim, quote))
        self.assertTrue(check("An 82.1% improvement.", "No significant 82.1% improvement.")["issues"])

    def test_passive_and_reported_changes_keep_their_negation(self):
        for source in ("Error could not be improved by 82.1%.", "Error has never been improved by 82.1%.",
                       "The team did not achieve an 82.1% improvement in error.",
                       "The team failed to report an improvement of 82.1% in error."):
            with self.subTest(source=source):
                self.assertFalse(check(source, source)["issues"])
                self.assertTrue(check("Error improved by 82.1%.", source)["issues"])
        self.assertTrue(check("No 82.1% improvement.", "They did not report an 82.1% improvement.")["issues"])
        self.assertTrue(check("No 82.1% improvement.", "Not without an 82.1% improvement.")["issues"])
        self.assertTrue(check("改善了82.1%。", "未报告改善了82.1%。")["issues"])

    def test_intervening_words_do_not_cancel_a_denial_of_a_percentage_change(self):
        claim = "Accuracy improved by 82.1%."
        for prefix in ("no measurable", "not any", "without any", "no sustained", "no convincing long-term"):
            for noun in ("82.1% improvement", "improvement of 82.1%"):
                with self.subTest(prefix=prefix, noun=noun):
                    quote = f"There was {prefix} {noun} in accuracy."
                    self.assertTrue(check(claim, quote)["issues"])
                    self.assertFalse(check(quote, quote)["issues"])
        for separate in ("No delay occurred and an 82.1% improvement in accuracy was seen.",
                         "There was no drop, only an improvement of 82.1% in accuracy."):
            self.assertFalse(check(claim, separate)["issues"])
        self.assertFalse(check("Accuracy significantly improved by 82.1%.",
                               "A significant improvement of 82.1% in accuracy.")["issues"])
        self.assertTrue(check("Accuracy significantly improved by 82.1%.",
                              "A measurable improvement of 82.1% in accuracy.")["issues"])

    def test_not_exceeding_a_threshold_cannot_be_reported_as_exceeding_or_exact(self):
        for upper, above in (("did not exceed ", "exceeded "), ("doesn't exceed ", "exceeds "),
                             ("never exceeded ", "exceeded "), ("failed to exceed ", "exceeded "),
                             ("not exceeding ", "exceeding "), ("没超过", "超过"), ("没有超过", "超过了"),
                             ("未能超过", "超过"), ("没有高于", "高于")):
            with self.subTest(upper=upper, above=above):
                limit, more = upper + "82.1%", above + "82.1%"
                for a, b in ((limit, more), (limit, "82.1%"), (more, "82.1%")):
                    self.assertTrue(check(a, b)["issues"])
                    self.assertTrue(check(b, a)["issues"])
                self.assertFalse(check("at most 82.1%", limit)["issues"])
                self.assertFalse(check(more, "more than 82.1%")["issues"])
        for lower in ("没有低于", "没能低于", "没有小于", "没少于"):
            with self.subTest(lower=lower):
                self.assertTrue(check("低于82.1%", lower + "82.1%")["issues"])
                self.assertFalse(check("至少82.1%", lower + "82.1%")["issues"])

    def test_negated_comparisons_cannot_be_read_as_the_opposite_bound(self):
        for upper, lower, more, less in (
            ("不大于", "不小于", "大于", "小于"),
            ("未超过", "不低于", "超过", "低于"),
            ("not more than ", "not less than ", "more than ", "less than "),
            ("no higher than ", "no lower than ", "higher than ", "lower than "),
            ("not above ", "not below ", "above ", "below "),
            ("not\tover ", "not under ", "over ", "under "),
            ("not   more than ", "not\nbelow ", "more than ", "below "),
            ("up to ", "at least ", "greater than ", "less than "),
        ):
            for known, opposite, equivalent in ((upper, more, "at most "), (lower, less, "at least ")):
                with self.subTest(known=known):
                    a, b, same = (term + "82.1%" for term in (known, opposite, equivalent))
                    self.assertTrue(check(a, b)["issues"])
                    self.assertTrue(check(b, a)["issues"])
                    self.assertTrue(check("82.1%", a)["issues"])
                    self.assertFalse(check(same, a)["issues"])
                    self.assertFalse(check(a, same)["issues"])
        for negative in ("准确率并不是82.1%。", "准确率未达到82.1%。",
                         "Accuracy did not improve by 82.1%.", "Accuracy never improved by 82.1%.",
                         "Accuracy didn't improve by 82.1%.", "Accuracy wasn’t 82.1%."):
            with self.subTest(negative=negative):
                self.assertTrue(check("Accuracy was 82.1%.", negative)["issues"])
                self.assertTrue(check("Accuracy improved by 82.1%.", negative)["issues"])
                self.assertFalse(check(negative, negative)["issues"])
        for statement, opposite in (("increased by", "didn't increase by"),
                                    ("increased by", "didn’t increase by"),
                                    ("was at least", "was not at least"),
                                    ("was at most", "was not at most")):
            with self.subTest(opposite=opposite):
                self.assertTrue(check(f"Accuracy {statement} 82.1%.", f"Accuracy {opposite} 82.1%.")["issues"])

    def test_an_abbreviated_pair_of_owners_still_requires_attribution(self):
        for quote in ("Model A and B achieved accuracy of 82.1%.", "Models A and B scored 82.1%.",
                      "模型A、B的准确率为82.1%。", "A、B组的准确率为82.1%。", "Groups A & B achieved 82.1%.",
                      "A and B achieved 82.1%."):
            with self.subTest(quote=quote):
                self.assertIn("ambiguous_attribution", check("82.1%", quote)["issues"])
        for quote in ("Model A and an accuracy of 82.1%.", "模型A的准确率为82.1%。",
                      "Model A, accuracy 82.1%.", "Model A and dataset B: accuracy 82.1%.",
                      "Model A, F1-score 82.1%.", "模型A，F1值为82.1%。",
                      "Model A, N = 100 with accuracy 82.1%.", "Model A, R2 was 82.1%.",
                      "Model A, R² was 82.1%."):
            with self.subTest(quote=quote):
                self.assertFalse(check(quote, quote)["issues"])

    def test_excerpt_cannot_detach_one_owner_from_a_joint_subject(self):
        for before, excerpt, after, subject in (
            ("A、", "B组的准确率为82.1%", "。", "B组"),
            ("A and ", "B achieved 82.1%", ".", "B"),
            ("Model A and ", "Model B accuracy was 82.1%", ".", "Model B"),
            ("Control group and ", "treatment group accuracy was 82.1%", ".", "treatment group"),
            ("", "Accuracy was 82.1% for Model A", " and Model B.", "Model A"),
            ("", "准确率为82.1%的有对照组", "和处理组。", "对照组"),
        ):
            with self.subTest(excerpt=excerpt):
                card = {"id": "a", "quote": before + excerpt + after}
                detail = check_quantities(excerpt, {"value": "82.1", "unit": "%"}, [card],
                                          {"evidence_id": "a", "excerpt": excerpt, "subject": subject})
                self.assertIn("invalid_attribution", detail["issues"])
        for before, excerpt, subject in (
            ("A组的准确率为76.2%，", "B组的准确率为82.1%", "B组"),
            ("Model A accuracy was 65.0% and ", "Model B accuracy was 82.1%", "Model B"),
            ("Control group accuracy was 65.0% and ", "treatment group accuracy was 82.1%", "treatment group"),
        ):
            with self.subTest(before=before):
                card = {"id": "a", "quote": before + excerpt}
                detail = check_quantities(excerpt, {"value": "82.1", "unit": "%"}, [card],
                                          {"evidence_id": "a", "excerpt": excerpt, "subject": subject})
                self.assertFalse(detail["issues"])
                self.assertEqual(detail["matches"][0]["start"], card["quote"].index("82.1%"))

    def test_direction_and_change_amount_cannot_be_swapped_with_the_final_reading(self):
        for text, quote, field in (
            ("Accuracy increased by 82.1%.", "Accuracy decreased by 82.1%.", "change_direction"),
            ("Accuracy fell to 82.1%.", "Accuracy rose to 82.1%.", "change_direction"),
            ("准确率上升至82.1%。", "准确率下降至82.1%。", "change_direction"),
            ("准确率提高了82.1%。", "Accuracy increased to 82.1%.", "change_basis"),
            ("Accuracy increased to 82.1%.", "Accuracy increased by 82.1%.", "change_basis"),
            ("Accuracy was 82.1%.", "An increase of 82.1% in accuracy.", "change_basis"),
            ("Accuracy increased by 82.1%.", "Accuracy did not increase by 82.1%.", "change_negation"),
            ("准确率提高了82.1%。", "准确率并未提高了82.1%。", "change_negation"),
        ):
            with self.subTest(text=text, quote=quote):
                detail = check(text, quote)
                self.assertIn("subject_or_condition_mismatch", detail["issues"])
                self.assertIn(field, detail["conflicting_fields"])
        for text, source in (
            ("准确率提高至82.1%。", "Accuracy increased to 82.1%."),
            ("准确率下降了82.1%。", "Accuracy fell by 82.1%."),
            ("Accuracy was 82.1%.", "Accuracy rose to 82.1%."),
            ("Accuracy was 82.1%.", "Latency decreased by 3 ms. Accuracy was 82.1%."),
            ("Accuracy increased by 82.1%.", "An 82.1% increase in accuracy."),
        ):
            with self.subTest(source=source):
                self.assertFalse(check(text, source)["issues"])
        self.assertIn("unverified_qualifier",
                      check("Accuracy increased by 82.1%.", "Accuracy was 82.1%.")["issues"])

    def test_scope_of_control_and_subject_cannot_be_removed_by_shortening_an_excerpt(self):
        for text, source in (("Treatment accuracy 82.1%.", "Control accuracy 82.1%."),
                             ("A achieved 82.1%.", "B achieved 82.1%.")):
            with self.subTest(source=source):
                self.assertIn("subject_or_condition_mismatch", check(text, source)["issues"])
        result = check_quantities("A reached 82.1%.", {"value": "82.1", "unit": "%"},
                                  [{"id": "card", "quote": "A reached 90.0%, B reached 82.1%."}],
                                  {"evidence_id": "card", "subject": "reached", "excerpt": "reached 82.1%"})
        self.assertTrue(result["issues"])
        self.assertFalse(check("Model A achieved 82.1%.", "Model A achieved 82.1%.")["issues"])
        self.assertFalse(check("Accuracy was 82.1%.", "Quality control included a test. Accuracy was 82.1%.")["issues"])

    def test_an_explicit_limit_negation_or_relative_gain_is_not_a_point_estimate(self):
        for phrase in ("was not", "did not increase to", "was at least", "was less than", "was at most",
                       "improved by", "increased", "was approximately", "was never"):
            with self.subTest(phrase=phrase):
                self.assertTrue(check("Accuracy was 82.1%.", f"Accuracy {phrase} 82.1%.")["issues"])
        for source in ("准确率不为82.1%。", "准确率不低于82.1%。", "准确率未达到82.1%。", "准确率最多82.1%。",
                       "准确率约为82.1%。", "Accuracy was 82.1% lower than expected."):
            with self.subTest(source=source):
                self.assertTrue(check("准确率为82.1%。", source)["issues"])
        for claim, source in (("Accuracy was at most 82.1%.", "Accuracy was no more than 82.1%."),
                              ("准确率至少为82.1%。", "Accuracy was at least 82.1%."),
                              ("Accuracy was 82.1%.", "At least 100 samples were used. Accuracy was 82.1%."),
                              ("Accuracy improved by 82.1%.", "Accuracy improved by 82.1%.")):
            with self.subTest(text=claim):
                self.assertFalse(check(claim, source)["issues"])
        self.assertTrue(check("Accuracy was at most 82.1%.", "Accuracy was at least 82.1%.")["issues"])

    def test_selected_excerpt_cannot_hide_an_adjacent_comparison_or_negation(self):
        for source, excerpt, subject in (
            ("At most 82.1% accuracy was observed.", "82.1% accuracy", "accuracy"),
            ("The test did not reach 82.1% accuracy.", "82.1% accuracy", "accuracy"),
            ("Model A 82.1% decrease in error.", "Model A 82.1%", "Model A"),
            ("Accuracy did not increase by 82.1%.", "increase by 82.1%", "increase"),
            ("Accuracy failed to improve by 82.1%.", "improve by 82.1%", "improve"),
            ("Accuracy did not improve to 82.1%.", "improve to 82.1%", "improve"),
            ("准确率未能提升至82.1%。", "提升至82.1%", "提升"),
            ("No 82.1% improvement in accuracy.", "82.1% improvement in accuracy", "accuracy"),
            ("No measurable 82.1% improvement in accuracy.", "82.1% improvement in accuracy", "accuracy"),
            ("At least 82.1% improvement in accuracy.", "At least 82.1%", "least"),
            ("Error did not significantly improve to 82.1%.", "improve to 82.1%", "improve"),
            ("Accuracy never failed to rise to 82.1%.", "failed to rise to 82.1%", "rise"),
            ("准确率未能提高到82.1%。", "提高到82.1%", "提高"),
        ):
            with self.subTest(source=source):
                detail = check_quantities(excerpt, {"value": "82.1", "unit": "%"},
                                          [{"id": "a", "quote": source}],
                                          {"evidence_id": "a", "subject": subject, "excerpt": excerpt})
                self.assertIn("invalid_attribution", detail["issues"])
        source = "Model A increased by 82.1% and Model B rose to 92.1%."
        excerpt = "Model A increased by 82.1%"
        detail = check_quantities(excerpt, {"value": "82.1", "unit": "%"},
                                  [{"id": "a", "quote": source}],
                                  {"evidence_id": "a", "subject": "Model A", "excerpt": excerpt})
        self.assertFalse(detail["issues"])

    def test_incomplete_statistics_and_ratios_do_not_support_their_prefixes(self):
        for source, prefix in [
            ("n = 10,000", "n = 10"), ("n = 10–20", "n = 10"),
            ("p = 0.05%", "p = 0.05"), ("p=0.05-0.07", "p=0.05"),
            ("p=0.050.1", "p=0.050"), ("p = .03 to .07", "p = .03"),
            ("r = 0.93 ± 0.01", "r = 0.93"), ("2:1.5%", "2:1.5"),
            ("2:1–4:1", "2:1"), ("2:1–4:1", "4:1"),
        ]:
            with self.subTest(source=source, prefix=prefix):
                self.assertIs(classify_quantity_signal(source), QuantitySignal.NEEDS_REVIEW)
                self.assertFalse(readings(source))
                self.assertIn("context_value_or_unit_not_in_quote",
                              check(prefix, source, prefix, "not_applicable")["issues"])
        for data, value in [("p=.1, n=20", "p=.1"), ("R² = 0.93.", "R² = 0.93"),
                            ("ratio 20:1", "20:1"), ("p < 1.2×10⁻³", "p < 1.2×10⁻³")]:
            with self.subTest(data=data):
                self.assertFalse(check(data, data, value, "not_applicable")["issues"])

    def test_an_exact_repeated_unit_in_a_range_is_only_typographic(self):
        for unit in ("ms", "mV", "mg/L", "°C", "%"):
            with self.subTest(unit=unit):
                source = f"Result 1.2 {unit}–2.3 {unit}."
                wording = f"Result 1.2–2.3 {unit}."
                result = check(wording, source, "1.2–2.3", unit)
                self.assertFalse(result["issues"], result)
                reading, = result["matches"]
                self.assertEqual(source[reading["start"]:reading["end"]], f"1.2 {unit}–2.3 {unit}")
                self.assertTrue(check(f"Result 2.3 {unit}.", source, "2.3", unit)["issues"])
        for bad in ("1.2 s–2.3 ms", "1.2 MS–2.3 ms", "1.2 mV–2.3 ms"):
            with self.subTest(source=bad):
                self.assertTrue(check("1.2–2.3 ms", bad, "1.2–2.3", "ms")["issues"])

    def test_unit_powers_are_not_interchangeable_with_the_base(self):
        for suffix in ("h⁻¹", "h^-1", "h−1", "h-1", "μm⁻¹", "μm^{-1}", "s⁻²"):
            with self.subTest(suffix=suffix):
                sample = f"Reading 1.2 {suffix}."
                base = "μm" if suffix.startswith("μm") else suffix[0]
                self.assertFalse(readings(sample))
                self.assertIs(classify_quantity_signal(sample), QuantitySignal.NEEDS_REVIEW)
                self.assertIn("numeric_hint_not_in_evidence_quote",
                              check("Reading 1.2 " + base, sample, "1.2", base)["issues"])
        for raw, unit in (("0.3 MΩ", "MΩ"), ("0.3 m²", "m²"), ("0.3 g L⁻¹", "gL⁻¹")):
            reading, = readings(raw)
            self.assertEqual(reading.key, ("0.3", unit))

    def test_repeating_one_exact_unit_does_not_lose_the_uncertainty(self):
        for unit in ("mV", "kPa", "ms", "μm", "°C", "mg/L", "nm/cycle", "%"):
            with self.subTest(unit=unit):
                original = f"Reading 2.1 {unit} ± 0.1 {unit}."
                self.assertIs(classify_quantity_signal(original), QuantitySignal.QUANTITATIVE)
                result = check(f"Reading 2.1 ± 0.1 {unit}.", original, "2.1 ± 0.1", unit)
                self.assertFalse(result["issues"], result)
                match, = result["matches"]
                self.assertEqual(original[match["start"]:match["end"]], f"2.1 {unit} ± 0.1 {unit}")
                self.assertTrue(check(f"Reading 2.1 {unit}.", original, "2.1", unit)["issues"])
        for source in ("2.1 mV ± 0.1 V", "2.1 mW ± 0.1 MW", "2.1 ms ± 0.1 s", "2.1% ± 0.1"):
            with self.subTest(source=source):
                self.assertFalse(readings(source))
                self.assertIs(classify_quantity_signal(source), QuantitySignal.NEEDS_REVIEW)

    def test_unambiguous_fractional_scores_keep_their_entire_value(self):
        for label in ("准确率为", "F1-score was ", "F1 = ", "accuracy of ", "AUROC: ", "IoU ", "召回率达到"):
            with self.subTest(label=label):
                text = f"Model A {label}0.91 ± 0.02."
                reading, = readings(text)
                self.assertEqual(text[reading.start:reading.end], "0.91 ± 0.02")
                self.assertIs(classify_quantity_signal(text), QuantitySignal.QUANTITATIVE)
                self.assertFalse(check(text, text, "0.91±0.02", "not_applicable")["issues"])
                self.assertTrue(check(text, text, "0.91", "not_applicable")["issues"])
        self.assertIn("subject_or_condition_mismatch", check(
            "Model A F1 was 0.91.", "Model A accuracy was 0.91.", "0.91", "not_applicable")["issues"])
        for label in ("Model F1-2024", "Table 3A.", "in 2021", "Model A500W", "Figure 3 shows 0.91"):
            self.assertFalse(readings(label))
        self.assertEqual([r.key for r in readings("accuracy was 0.91%.")], [("0.91", "%")])
        self.assertEqual([r.key for r in readings("0.91 ± 0.02 accuracy.")], [("0.91±0.02", "")])
        for invalid in ("Accuracy = 0.91±", "F1=0.213.4", "precision = 0,81"):
            self.assertIs(classify_quantity_signal(invalid), QuantitySignal.NEEDS_REVIEW)

    def test_more_specific_metric_or_condition_requires_the_original_wording(self):
        for claim, quote, value, unit in [
            ("The synthetic titer was 12 g/L.", "The first synthetic reading was 12 g/L.", "12", "g/L"),
            ("Test set accuracy was 82.1%.", "Accuracy was 82.1%.", "82.1", "%"),
            ("Control group accuracy was 82.1%.", "Accuracy was 82.1%.", "82.1", "%"),
        ]:
            with self.subTest(claim=claim):
                self.assertIn("unverified_qualifier", check(claim, quote, value, unit)["issues"])

    def test_a_shared_trailing_unit_needs_review_but_statistics_have_distinct_meanings(self):
        for text, quote, number, unit in [
            ("Accuracy 92.1%.", "Accuracy was 82.1 and 92.1%, respectively.", "92.1", "%"),
            ("Accuracy 92%.", "Accuracy was 82 and 92%, respectively.", "92", "%"),
            ("Accuracy 92%.", "Accuracy was 92% and 82.", "92", "%"),
            ("准确率为92%。", "两项准确率分别为82、92%。", "92", "%"),
            ("Accuracy 0.81.", "Accuracy 0.81 and 0.92.", "0.81", "not_applicable"),
            ("准确率为92.1%。", "两项准确率分别为82.1、92.1%。", "92.1", "%")
        ]:
            with self.subTest(quote=quote):
                self.assertIn("ambiguous_attribution", check(text, quote, number, unit)["issues"])
        for good, value in (("F1 = 0.91 and n = 20.", "0.91"), ("R² = 0.95 with p < 0.03.", "R² = 0.95")):
            self.assertFalse(check(good, good, value, "not_applicable")["issues"])

    def test_reading_offsets_preserve_original_spelling(self):
        for amount in ("−2.1%", "≤ 82.1 %", "８２．１　％", "1.3×10⁻³ W", "0.05 mW", "1.1 ± 0.2 ms",
                       "52.1–82.1%", "10%–20%", "21 °C", "0.2 nm/cycle", "95% ± 1.2%", "−0.1‰", "8.1(2)%"):
            with self.subTest(amount=amount):
                text = f"模型A读数为{amount}。"
                reading, = readings(text)
                self.assertEqual(reading.text, amount)
                self.assertEqual(text[reading.start:reading.end], amount)
        self.assertFalse(check("准确率８２．１ ％。", "Accuracy 82.1%.")["issues"])
        self.assertFalse(check("Speed was 2.1 μm/h.", "Speed was 2.1 µm / h.", "2.1", "μm/h")["issues"])

    def test_never_accept_substrings_separate_units_or_changed_operators(self):
        for source in ("182.1%", "−82.1%", "≥82.1%", "82.1%–94%", "82.1 ± 1.2%", "82.1% ± 1.2%",
                       "82.1 wt%", "82.1‰", "82.1% w/v", "82.1 ms and 5%", "0.82 and 1%", "82.1%/day"):
            with self.subTest(source=source):
                result = check("Score 82.1%.", "Reading " + source + ".")
                self.assertIn("numeric_hint_not_in_evidence_quote", result["issues"])
        self.assertTrue(check("Power 3 mW.", "Power 3 MW.", "3", "mW")["issues"])
        self.assertTrue(check("Power 3 W.", "Power 3 mW.", "3", "W")["issues"])
        self.assertTrue(check("Time 3 s.", "Time 30 s.", "3", "s")["issues"])
        self.assertTrue(check("Time 3 s.", "Time 1e-3 s.", "3", "s")["issues"])
        self.assertTrue(check("Score 2.1%.", "Score 82.1%.", "2.1")["issues"])

    def test_owner_split_metric_group_and_condition_conflicts(self):
        for claim, source in (
            ("Model A 82.1%.", "Model B 82.1%."), ("模型A准确率82.1%。", "模型B准确率82.1%。"),
            ("A组准确率82.1%。", "B组准确率82.1%。"), ("Dataset X 82.1%.", "Dataset Y 82.1%."),
            ("model a 82.1%.", "model b 82.1%."), ("A模型 82.1%。", "B模型 82.1%。"),
            ("模型-A 82.1%.", "模型-B 82.1%."), ("Model-X 82.1%.", "Model-Y 82.1%."),
            ("ResNet-50 82.1%.", "ResNet-18 82.1%."), ("CIFAR-10 82.1%.", "CIFAR-100 82.1%."),
            ("Validation F1 82.1%.", "Test F1 82.1%."),
            ("Test accuracy 82.1%.", "Validation accuracy 82.1%."), ("精确率为82.1%。", "召回率为82.1%。"),
            ("Control group 82.1%.", "Treatment group 82.1%."), ("测试集准确率82.1%。", "训练集准确率82.1%。"),
        ):
            with self.subTest(claim=claim):
                self.assertIn("subject_or_condition_mismatch", check(claim, source)["issues"])
        self.assertTrue(check(TEXT, TEXT, subject="Model B")["issues"])
        self.assertTrue(check(TEXT, TEXT, time="50 ms")["issues"])
        self.assertFalse(check(TEXT, TEXT, subject="Model A", dataset="dataset D")["issues"])
        self.assertFalse(check("模型A准确率为82.1%。", TEXT)["issues"])

    def test_secondary_condition_cannot_be_borrowed_from_a_different_card(self):
        check_result = check_quantities("Model A accuracy 82.1% at 20 °C.", {"value": "82.1", "unit": "%"},
                                        [{"id": "a", "quote": TEXT}, {"id": "b", "quote": "Model B at 20 °C."}])
        self.assertIn("unlinked_condition", check_result["issues"])
        self.assertFalse(check("Model A accuracy 82.1% at 20 °C.", "Model A accuracy 82.1% at 20 ℃.")["issues"])

    def test_multiple_possible_owners_are_ambiguous_even_for_one_reading(self):
        for source in ("Model A and model B had accuracy 82.1%.", "Control group and treatment group 82.1%.",
                       "训练集和测试集的结果为 82.1%。", "模型A与模型B准确率为82.1%。"):
            with self.subTest(source=source):
                self.assertIn("ambiguous_attribution", check("Accuracy 82.1%.", source)["issues"])

    def test_attribution_cannot_cut_the_first_part_of_a_model_name(self):
        detail = check_quantities("Model A accuracy 82.1%.", {"value": "82.1", "unit": "%"},
                                  [{"id": "x", "quote": "82.1% for Model AA"}],
                                  {"evidence_id": "x", "subject": "Model A", "excerpt": "82.1% for Model A"})
        self.assertIn("invalid_attribution", detail["issues"])


class ReviewLinkTests(unittest.TestCase):
    def test_failed_change_holds_the_paper_and_can_be_rechecked(self):
        for phrase, changed in (("failed to improve by", "improved by"), ("未能提高到", "提高到"),
                                ("did not improve to", "improved to"), ("未能提升至", "提升至")):
            with self.subTest(phrase=phrase):
                quote, text = (TEXT.replace("was", word) for word in (phrase, changed))
                rec, payload, claim = reviewed(quote=quote, text=text)
                payload["decisions"][0]["claims"].append(
                    dict(kind="qualitative", text="The model was evaluated.", evidence_ids=claim["evidence_ids"]))
                checks = []
                self.assertFalse(apply_review_decisions([rec], TOPIC, payload=payload, checks=checks))
                self.assertEqual([row["review_status"] for row in checks], ["blocked_quantity"] * 2)
                self.assertEqual((claim["text"], rec.abstract), (text, quote))
                claim["text"] = quote
                restored, = apply_review_decisions([rec], TOPIC, payload=payload)
                self.assertEqual(len(restored["claims"]), 2)
                self.assertEqual(rec.review_status, "approved")

    def test_shared_quotes_preserve_all_card_ids_and_ambiguity(self):
        cards = [{"id": f"card-{i}", "quote": TEXT} for i in range(4)]
        with patch("litsearch.claim_checks.readings", wraps=readings) as parse:
            result = check_quantities(TEXT, {"value": "82.1", "unit": "%"}, cards)
        self.assertEqual(parse.call_count, 1)
        self.assertIn("ambiguous_attribution", result["issues"])
        self.assertEqual([m["evidence_id"] for m in result["matches"]], [c["id"] for c in cards])
        for m in result["matches"]:
            self.assertEqual(TEXT[m["start"]:m["end"]], "82.1%")
        explicit = {"evidence_id": cards[-1]["id"], "excerpt": TEXT, "subject": "Model A"}
        with patch("litsearch.claim_checks.readings", wraps=readings) as parse:
            chosen = check_quantities(TEXT, {"value": "82.1", "unit": "%"}, cards, explicit)
        self.assertEqual(parse.call_count, 1)
        self.assertFalse(chosen["issues"])
        self.assertEqual([m["evidence_id"] for m in chosen["matches"]], [cards[-1]["id"]])

    def test_reuse_never_transfers_offsets_between_similar_quotes(self):
        cards = [{"id": f"card-{i}", "quote": (" " * i) + TEXT} for i in range(40)]
        cards.append({"id": "again", "quote": TEXT})
        detail = check_quantities(TEXT, {"value": "82.1", "unit": "%"}, cards)
        self.assertIn("ambiguous_attribution", detail["issues"])
        self.assertEqual(len(detail["matches"]), len(cards))
        for card, match in zip(cards, detail["matches"]):
            self.assertEqual(card["id"], match["evidence_id"])
            self.assertEqual(card["quote"][match["start"]:match["end"]], "82.1%")

    def test_the_same_raw_text_is_reused_only_within_one_record_review(self):
        rec, payload, claim = reviewed()
        claims = payload["decisions"][0]["claims"]
        claims.append({**claim, "text": "Overall, " + TEXT})
        with patch("litsearch.claim_checks.readings", wraps=readings) as parse:
            initial = apply_review_decisions([rec], TOPIC, payload=payload)
            self.assertEqual(len(initial[0]["claims"]), 2)
            self.assertEqual(parse.call_count, 2)
            claims[-1]["text"] = TEXT.replace("82.1", "92.1")
            self.assertFalse(apply_review_decisions([rec], TOPIC, payload=payload))
            self.assertEqual(parse.call_count, 4)
            self.assertEqual(rec.review_status, "blocked_quantity")
        self.assertFalse(initial[0]["claims"][1]["quantity_check"]["issues"])

    def test_inconsistent_claim_context_or_card_holds_the_whole_record(self):
        for text, value, unit in ((TEXT, "92.1", "%"), (TEXT.replace("82", "92"), "82.1", "%"),
                                  (TEXT.replace("82", "92"), "92.1", "%"), (TEXT, "82.1", "ms"),
                                  ("Model A accuracy was not recorded.", "82.1", "%")):
            with self.subTest(text=text, value=value, unit=unit):
                rec, payload, bad = reviewed(text=text, value=value, unit=unit)
                bad.update(quantity_check={"issues": []}, claim_id="forged", evidence=[{"quote": text}])
                payload["decisions"][0]["claims"].append(
                    dict(kind="qualitative", text="The model was evaluated.", evidence_ids=bad["evidence_ids"]))
                rows = []
                self.assertEqual(apply_review_decisions([rec], TOPIC, payload=payload, checks=rows), [])
                self.assertEqual(rec.review_status, "blocked_quantity")
                self.assertTrue(rows[0]["issues"])
                self.assertEqual(rows[0]["原句"], TEXT)
                self.assertNotEqual(rows[0]["claim_id"], "forged")
                self.assertEqual([r["review_status"] for r in rows], ["blocked_quantity"] * 2)
                self.assertEqual(rec.review_notes, "Fixture reviewer: Synthetic software test")

    def test_not_reaching_the_reported_score_holds_all_claims_until_corrected(self):
        zh = "模型 A 在测试集 D 上的准确率达到 82.1%。"
        en = TEXT.replace("was", "reached")
        cases = [(zh, zh.replace("达到", term)) for term in ("没达到", "没有达到", "未能达到", "没能达到")]
        cases.extend((en, en.replace("reached", term)) for term in ("failed to reach", "never reached"))
        for text, quote in cases:
            with self.subTest(quote=quote):
                self.assertTrue(check(quote, text)["issues"])
                rec, payload, claim = reviewed(quote=quote, text=text)
                payload["decisions"][0]["claims"].append(
                    dict(kind="qualitative", text="The model was evaluated.", evidence_ids=claim["evidence_ids"]))
                checks = []
                self.assertFalse(apply_review_decisions([rec], TOPIC, payload=payload, checks=checks))
                self.assertEqual([row["review_status"] for row in checks], ["blocked_quantity"] * 2)
                self.assertIn("subject_or_condition_mismatch", checks[0]["issues"])
                self.assertEqual(claim["text"], text)
                claim["text"] = quote
                restored, = apply_review_decisions([rec], TOPIC, payload=payload)
                self.assertEqual(len(restored["claims"]), 2)
                self.assertEqual(rec.review_status, "approved")

    def test_reversed_bound_holds_the_record_until_a_verified_rerun(self):
        rec, payload, claim = reviewed(quote=TEXT.replace("was", "was not more than"),
                                       text=TEXT.replace("was", "was more than"))
        payload["decisions"][0]["claims"].append(
            dict(kind="qualitative", text="The model was evaluated.", evidence_ids=claim["evidence_ids"]))
        checks = []
        self.assertFalse(apply_review_decisions([rec], TOPIC, payload=payload, checks=checks))
        self.assertEqual([row["review_status"] for row in checks], ["blocked_quantity"] * 2)
        self.assertIn("subject_or_condition_mismatch", checks[0]["issues"])
        claim["text"] = TEXT.replace("was", "was at most")
        restored, = apply_review_decisions([rec], TOPIC, payload=payload)
        self.assertEqual(len(restored["claims"]), 2)
        self.assertEqual(rec.review_status, "approved")

    def test_specific_selection_required_for_multiple_arms_and_is_replayable(self):
        rec, payload, claim = reviewed(quote=TWO, text="Model A accuracy was 82.1%.")
        rows = []
        self.assertFalse(apply_review_decisions([rec], TOPIC, payload=payload, checks=rows))
        self.assertIn("ambiguous_attribution", rows[0]["issues"])
        claim["attribution"] = dict(evidence_id=rec.evidence[0]["id"], subject="Model A",
                                    excerpt="Model A accuracy was 82.1%")
        result, = apply_review_decisions([rec], TOPIC, payload=payload)
        checked, = result["claims"]
        match, = checked["quantity_check"]["matches"]
        self.assertEqual(TWO[match["start"]:match["end"]], "82.1%")
        self.assertEqual(match["evidence_id"], claim["evidence_ids"][0])
        for change in (dict(subject="Model B"), dict(evidence_id="unknown"), dict(excerpt="82.1%"),
                       dict(excerpt="Model A accuracy was 82"), dict(excerpt="Model B accuracy was 82.1%")):
            with self.subTest(change=change):
                claim["attribution"] = {**checked["attribution"], **change}
                self.assertFalse(apply_review_decisions([rec], TOPIC, payload=payload))
        claim["text"] = "Model A accuracy was 92.1%."
        claim["context"]["value"] = "92.1"
        claim["attribution"] = dict(evidence_id=rec.evidence[0]["id"], subject="Model A",
                                    excerpt="model B accuracy was 92.1%")
        self.assertFalse(apply_review_decisions([rec], TOPIC, payload=payload))

    def test_ids_are_stable_across_reordering_and_change_with_content(self):
        rec, payload, claim = reviewed()
        claims = payload["decisions"][0]["claims"]
        claims.append(dict(kind="qualitative", text="Model A was tested.", evidence_ids=claim["evidence_ids"]))

        def ids():
            (row,) = apply_review_decisions([rec], TOPIC, payload=payload)
            return [x["claim_id"] for x in row["claims"]]

        before = ids()
        claims.reverse()
        self.assertEqual(before, list(reversed(ids())))
        claim["context"]["limitations"] = "unverified external validity"
        self.assertNotEqual(before[0], ids()[1])
        claims.append(dict(claim))
        with self.assertRaisesRegex(ValueError, "重复"):
            ids()
        self.assertEqual(rec.review_status, "pending")

    def test_stale_material_takes_precedence_over_numeric_checks(self):
        rec, payload, _ = reviewed()
        rec.evidence[0]["quote"] = "A forged excerpt reporting exactly 82.1%."
        rows = []
        self.assertFalse(apply_review_decisions([rec], TOPIC, payload=payload, checks=rows))
        self.assertEqual(rec.review_status, "blocked_evidence")
        self.assertFalse(rows)

    def test_offline_review_outputs_are_consistent_and_keep_unresolved_claims_separate(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            record, payload, claim = reviewed()
            source, review = root / "records.json", root / "review.json"
            write_records_json(source, [record])

            def verify(row, _store):
                row.identity_status, row.verified_abstract = "verified", row.abstract
                return []

            for expected, number in ((0, "92.1"), (1, "82.1")):
                dest = root / str(expected)
                claim["text"] = TEXT.replace("82.1", number)
                review.write_text(json.dumps(payload), encoding="utf8")
                parser = build_parser()
                args = parser.parse_args([
                    "--from-json", str(source), "--review-decisions", str(review), "--keyword", "accuracy",
                    "--out-dir", str(dest), "--cache-dir", str(root / "cache"), "--pdf-dir", str(root / "pdfs"),
                    "--skip-pdf-extraction",
                ])
                _validate_args(parser, args)
                with patch("litsearch.cli.verify_record", side_effect=verify), \
                     patch("litsearch.net.HttpClient.get_json", side_effect=AssertionError("unexpected network")):
                    summary = run(args)
                self.assertEqual(summary["review_ready"], expected)
                data = json.loads((dest / "run_manifest.json").read_bytes())
                self.assertEqual(data["claim_checks"]["flagged_claims"], 1 - expected)
                path = dest / "review_claim_checks.csv"
                self.assertEqual(data["claim_checks"]["sha256"], hashlib.sha256(path.read_bytes()).hexdigest())
                self.assertIn(path.name, (dest / "review_overview.html").read_text("utf8"))
                with path.open(encoding="utf-8-sig", newline="") as handle:
                    row, = csv.DictReader(handle)
                self.assertEqual(row["evidence_id"], claim["evidence_ids"][0])
                self.assertEqual(row["原句"], TEXT)
                ready = json.loads((dest / "review_ready.json").read_bytes())
                self.assertEqual(len(ready), expected)
                self.assertEqual(bool((dest / "review_references.ris").read_bytes()), bool(expected))
                self.assertEqual(row["claim_id"] in (dest / "review_materials.md").read_text("utf8"), bool(expected))
                if expected:
                    self.assertEqual(ready[0]["claims"][0]["claim_id"], row["claim_id"])
                else:
                    self.assertIn("recheck_quantity", data["review_queue"]["by_action"])
                    self.assertEqual(data["status"], "completed_with_warnings")
                    self.assertIn("context_value_or_unit_not_in_claim", row["issues"])
