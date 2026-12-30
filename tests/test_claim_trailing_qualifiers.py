"""Trailing bounds belong to the reading, including in a selected excerpt."""
from copy import deepcopy
import unittest

from litsearch.claim_checks import check_quantities, snapshot_contains_quote
from litsearch.evidence import apply_review_decisions
from tests.test_claim_checks import TOPIC, check, reviewed


class TrailingQualifierTests(unittest.TestCase):
    def test_bounds_and_approximations_cannot_be_lost_or_invented(self):
        for suffix in ("以上", "以下", "左右", " or higher", " or lower", " or more",
                       " or less", " or greater", " or fewer", " or above", " or below",
                       " OR  HIGHER on the test set", " or\tless in each run", " or" + " " * 36 + "higher"):
            with self.subTest(suffix=suffix):
                point = "82.1%"
                full = point + suffix + "."
                self.assertIn("subject_or_condition_mismatch", check(point, full)["issues"])
                self.assertTrue(check(full, point)["issues"])
                self.assertFalse(check(full, full)["issues"])

    def test_do_not_invert_the_bound_or_treat_an_approximation_as_a_bound(self):
        for high, low in (("以上", "以下"), ("左右", "以上"), (" or more", " or less"),
                          (" or higher", " or lower"), (" or below", " or above")):
            with self.subTest(high=high, low=low):
                a, b = "82.1%" + high, "82.1%" + low
                self.assertTrue(check(a, b)["issues"])
                self.assertTrue(check(b, a)["issues"])

    def test_an_excerpt_must_preserve_the_suffix_and_original_offsets(self):
        for start, subject, tail in (("模型A测得", "模型A", "以上"), ("模型A测得", "模型A", "以下"),
                                     ("模型A测得", "模型A", "左右"),
                                     ("Model A measured ", "Model A", " or higher"),
                                     ("Model A measured ", "Model A", " or less")):
            with self.subTest(tail=tail):
                part = start + "82.1%"
                full = part + tail
                quote = "Test. " + full + "."

                def select(fragment):
                    return check_quantities(fragment, {"value": "82.1", "unit": "%"},
                                            [{"id": "a", "quote": quote}],
                                            {"subject": subject, "evidence_id": "a", "excerpt": fragment})

                self.assertEqual(select(part)["issues"], ["invalid_attribution"])
                self.assertFalse(snapshot_contains_quote(quote, part))
                self.assertTrue(snapshot_contains_quote(quote, full))
                actual = select(full)
                self.assertFalse(actual["issues"])
                hit, = actual["matches"]
                self.assertEqual(quote[hit["start"]:hit["end"]], "82.1%")

    def test_a_bound_does_not_replace_direction_negation_or_change_basis(self):
        for prefix in ("increased by ", "did not increase by ", "rose ", "was not "):
            with self.subTest(prefix=prefix):
                source = prefix + "82.1% or more."
                self.assertTrue(check(prefix + "82.1%.", source)["issues"])
                self.assertTrue(check("82.1% or more.", source)["issues"])
                self.assertFalse(check(source, source)["issues"])
        self.assertTrue(check("82.1% or higher.", "82.1% higher than baseline.")["issues"])
        self.assertTrue(check("82.1% higher than baseline.", "82.1% or higher.")["issues"])

    def test_comparison_to_a_baseline_is_not_a_plain_threshold(self):
        for direction in ("higher", "lower", "greater", "less"):
            with self.subTest(direction=direction):
                bound = "82.1% or " + direction
                full = bound + " than baseline."
                self.assertFalse(check(full, full)["issues"])
                for shortened in ("82.1%", bound):
                    self.assertTrue(check(shortened, full)["issues"])
                    self.assertFalse(snapshot_contains_quote(full, shortened))
        self.assertTrue(check("82.1% or higher than baseline.", "82.1% or lower than baseline.")["issues"])
        self.assertTrue(check("82.1%", "82.1% or\nhigher.")["issues"])

    def test_separate_clauses_and_other_modifiers_keep_their_meaning(self):
        point = "Accuracy was 82.1%"
        for tail in (", or more participants were recruited.", " or more precisely stated elsewhere.",
                     " or less reliable under noise.", " or higher sensitivity was required.",
                     ". The number was 2 V or higher."):
            with self.subTest(tail=tail):
                self.assertFalse(check(point, point + tail)["issues"])
                self.assertTrue(snapshot_contains_quote(point + tail, point))
        self.assertFalse(check("Accuracy rose to 82.1%.", "The test failed, but accuracy rose to 82.1%.")["issues"])

    def test_do_not_cut_a_long_phrase_at_an_artificial_word_boundary(self):
        for tail in (" or more" + " " * 25 + "precisely stated.", " or higher" + " " * 22 + "sensitivity.",
                     " 以上述方法测得。", " 以下图为准。", " 左右手分别测量。", " 左右两侧均标出。"):
            with self.subTest(tail=tail):
                self.assertFalse(check("82.1%", "82.1%" + tail)["issues"])
                self.assertTrue(snapshot_contains_quote("82.1%" + tail, "82.1%"))

    def test_annotations_after_a_bound_do_not_turn_it_into_a_point_value(self):
        point = "Model A accuracy was 82.1%"
        for suffix, note in (("以上", "（独立测试）。"), ("以下", "【见附表】。"), ("左右", " （复核）时"),
                             (" or higher", " (external validation)."), (" or lower", " [appendix]."),
                             (" or more", " (replication) on dataset D.")):
            with self.subTest(suffix=suffix):
                full = point + suffix + note
                self.assertIn("trailing_limit", check(point, full)["conflicting_fields"])
                self.assertTrue(check(full, point)["issues"])
                self.assertFalse(check(full, full)["issues"])
                self.assertFalse(snapshot_contains_quote(full, point))
                self.assertTrue(snapshot_contains_quote(full, point + suffix))

    def test_annotated_comparisons_keep_their_direction_and_reference(self):
        upper = "82.1% or higher (validation) than baseline."
        lower = "82.1% or lower (validation) than baseline."
        for claim in ("82.1%", "82.1% or higher", lower):
            self.assertTrue(check(claim, upper)["issues"])
        self.assertFalse(check("82.1% or higher than baseline.", upper)["issues"])
        self.assertFalse(snapshot_contains_quote(upper, "82.1% or higher"))
        self.assertFalse(snapshot_contains_quote(lower, "82.1% or lower"))

    def test_notes_do_not_supply_a_limit_or_end_an_unfinished_phrase(self):
        for tail in (" (external validation).", " (or higher sensitivity).", "【以上为预估值】。",
                     " or higher (measured) sensitivity was required.", " or more (as noted) precisely.",
                     "左右（图中）两侧", " or higher" + " " * 140 + "sensitivity."):
            with self.subTest(tail=tail):
                full = "82.1%" + tail
                self.assertFalse(check("82.1%", full)["issues"])
                self.assertTrue(snapshot_contains_quote(full, "82.1%"))

    def test_snapshot_reads_past_the_numeric_window_to_check_a_note_boundary(self):
        note = "(" + "external validation " * 10 + ")"
        self.assertFalse(snapshot_contains_quote("82.1% or higher " + note + ".", "82.1%"))
        self.assertTrue(snapshot_contains_quote("82.1% or higher " + note + " sensitivity.", "82.1%"))

    def test_punctuation_inside_a_note_cannot_hide_the_limit_from_a_short_excerpt(self):
        point = "Model A accuracy was 82.1%"
        prefix = "Background. " + "Long introduction " * 12
        for suffix, note in ((" or higher", " (see Supp. Fig. A)."), (" or less", " (see A; details in B)."),
                             ("以上", "（样本外；见附图）。")):
            source = prefix + point + suffix + note
            with self.subTest(note=note):
                self.assertFalse(snapshot_contains_quote(source, point))
                self.assertTrue(snapshot_contains_quote(source, point + suffix))
                result = check_quantities(point + suffix, {"value": "82.1", "unit": "%"},
                                          [{"id": "a", "quote": source}],
                                          {"subject": "Model A", "evidence_id": "a", "excerpt": point + suffix})
                self.assertFalse(result["issues"])
                match, = result["matches"]
                self.assertEqual(source[match["start"]:match["end"]], "82.1%")

    def test_wrong_bound_holds_the_paper_without_editing_the_review(self):
        quote = "Model A accuracy was 82.1% or higher on the test set."
        record, payload, claim = reviewed(quote=quote, text=quote.replace("higher", "lower"))
        payload["decisions"][0]["claims"].append(
            dict(kind="qualitative", text="The model was evaluated.", evidence_ids=claim["evidence_ids"]))
        original = deepcopy(payload)
        checks = []
        self.assertFalse(apply_review_decisions([record], TOPIC, payload=payload, checks=checks))
        self.assertEqual([row["review_status"] for row in checks], ["blocked_quantity"] * 2)
        self.assertEqual(payload, original)
        claim["text"] = quote
        self.assertEqual(len(apply_review_decisions([record], TOPIC, payload=payload)), 1)
