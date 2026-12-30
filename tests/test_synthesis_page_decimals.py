"""A sentence break at a decimal point must not defeat PDF page checks."""
import json
import unittest
from copy import deepcopy

from litsearch.claim_checks import snapshot_contains_quote
from litsearch.evidence import _reference_fields, apply_review_decisions, build_evidence_cards, review_template
from litsearch.synthesis_sources import _check_approvals
from tests.test_claim_checks import TOPIC, reviewed


LEFT = "The validation accuracy was 82."
RIGHT = "15% on the independent dataset with all runs retained."
GAP = "\n\n[[PAGE 2]]\n"


def example(left=LEFT, right=RIGHT, *, text=None, value="15", unit="%", first=False, gap=GAP, abstract=""):
    rec, _, claim = reviewed(text=text or right, value=value, unit=unit)
    rec.topic_hash = TOPIC.fingerprint
    rec.abstract = rec.verified_abstract = abstract
    rec.results_excerpt = left + gap + right
    rec.results_pages = [1, 2, 3] if "PAGE 3" in gap else [1, 2]
    rec.pdf_identity_status = "matched"
    rec.pdf_sha256 = "b" * 64
    build_evidence_cards(rec, TOPIC)
    claim["evidence_ids"] = [rec.evidence[0 if first else -1]["id"]]
    payload = review_template([rec], TOPIC)
    payload["decisions"][0].update(decision="include", reviewer="Fixture", reason="Synthetic", claims=[claim])
    return rec, payload


class PageDecimalTests(unittest.TestCase):
    def check_review(self, pair, held):
        rec, payload = pair
        original = deepcopy((rec.evidence, payload))
        reports = []
        approved = apply_review_decisions([rec], TOPIC, payload=payload, checks=reports)
        self.assertEqual((rec.evidence, payload), original)
        self.assertEqual(len(approved), int(not held))
        self.assertEqual(rec.review_status, "blocked_quantity" if held else "approved")
        row, = reports
        if held:
            self.assertIn("page_split_reading", row["issues"])
            self.assertEqual(json.loads(row["matches_json"]), [])
        else:
            match, = json.loads(row["matches_json"])
            self.assertEqual(row["原句"][match["start"]:match["end"]], match["reading"])

    def test_right_fragment_is_not_evidence_even_when_left_sentence_has_no_card(self):
        for left, gap in ((LEFT, GAP), ("82.", GAP), (LEFT, GAP + "\r\n[[PAGE 3]]\r\n")):
            with self.subTest(left=left, gap=gap):
                pair = example(left, gap=gap)
                self.assertEqual(len(pair[0].evidence), 1 if left == "82." else 2)
                self.check_review(pair, held=True)

    def test_score_on_left_is_checked_against_an_uncarded_continuation(self):
        left = "On the validation cohort, the measured AUC was 0."
        pair = example(left, "912.", text=left, value="0", unit="not_applicable", first=True)
        self.assertEqual(len(pair[0].evidence), 1)
        self.check_review(pair, held=True)

    def test_attribution_rechecks_the_selected_occurrence_only(self):
        for subject, held in (("model A", True), ("model B", False)):
            fragment = "15% for " + subject
            rec, payload = example(right="15% for model A and 15% for model B.", text=fragment)
            claim = payload["decisions"][0]["claims"][0]
            claim["attribution"] = dict(subject=subject, evidence_id=claim["evidence_ids"][0], excerpt=fragment)
            with self.subTest(subject=subject):
                self.check_review((rec, payload), held)

    def test_complete_readings_and_ordinary_sentence_ends_are_unchanged(self):
        self.check_review(example("The study had a separate held-out sample."), held=False)
        self.check_review(example("The sample size was 82.", "Validation accuracy was " + RIGHT), held=False)
        self.check_review(example("The preceding AUC was 0.912."), held=False)
        self.check_review(example(right="15.9% on the evaluation dataset.", value="15.9"), held=False)
        self.check_review(example(right="82." + RIGHT, value="82.15", left="A separate study."), held=False)

    def test_leading_point_and_split_not_equal_are_checked_across_cards(self):
        for left, prefix in (("The observed rate was .", ""), ("The observed rate was −.", ""),
                             ("模型在独立测试集上的准确率为.", ""), ("测试中的测量误差低于.", ""),
                             ("The observed rate was !", "= "), ("The observed rate was ！", "＝")):
            for gap in (GAP, GAP + "\r\n[[PAGE 3]]\r\n"):
                with self.subTest(left=left, prefix=prefix, gap=gap):
                    self.check_review(example(left, prefix + RIGHT, text=RIGHT, gap=gap), held=True)

    def test_spacing_before_point_and_fullwidth_signs_preserve_original_positions(self):
        for space in (" ", "\u2009"):
            left = "The correlation for the validation dataset was r = 0" + space + "."
            with self.subTest(space=space):
                pair = example(left, "56 across all runs.", text="r = 0", value="r = 0",
                               unit="not_applicable", first=True)
                self.check_review(pair, held=True)
                self.assertFalse(snapshot_contains_quote(pair[0].results_excerpt, "r = 0"))
                self.assertFalse(snapshot_contains_quote(pair[0].results_excerpt, left))
                self.check_review(example("The earlier AUC was 0.912" + space + "."), held=False)
        for sign in ("－", "﹣", "＋", "﹢"):
            with self.subTest(sign=sign):
                text = sign + RIGHT
                value = "-15" if sign in "－﹣" else "+15"
                self.check_review(example("The deviation was ！", "＝" + text, text=text, value=value), held=True)

    def test_counts_and_locators_do_not_run_into_the_next_reading(self):
        for left in ("The model is described in Table 2.", "See Figures 7 and 8.",
                     "Sample size (n) = 82.", "Sample size was 1,200.", "See Table 2 .",
                     "The sample size was 82.", "The number tested was n = 82.", "样本量为82."):
            with self.subTest(left=left):
                self.check_review(example(left), held=False)
        for left in ("The mean sample size was 82.", "The sample size was 0.", "The measured value was 1,200."):
            with self.subTest(left=left):
                self.check_review(example(left), held=True)

    def test_context_only_condition_needs_an_intact_occurrence_in_the_same_source(self):
        statement = "Validation accuracy was 82.1% on the independent dataset."
        for left, right, field, value, first, held in (
            ("The exposure time was 0.", "5 h later, " + statement, "time", "5 h", False, True),
            ("The exposure time was 0.", "5 h later, " + statement, "time", "not_reported", False, False),
            ("The exposure time was 0.", "5 h later, after a separate 5 h run, " + statement,
             "time", "5 h", False, False),
            ("The exposure time was 0.", "5 h later, after a separate 2 h run, " + statement,
             "time", "2 h", False, False),
            (statement[:-1] + ", with Pearson r = 0.", "56 across all runs.", "scale", "r = 0", True, True),
        ):
            with self.subTest(left=left, right=right, value=value):
                rec, payload = example(left, right, text=statement, value="82.1", first=first)
                payload["decisions"][0]["claims"][0]["context"][field] = value
                original = deepcopy((rec.evidence, payload))
                rows = []
                approved = apply_review_decisions([rec], TOPIC, payload=payload, checks=rows)
                self.assertEqual((rec.evidence, payload), original)
                self.assertEqual(bool(approved), not held)
                row, = rows
                self.assertEqual("page_split_reading" in row["issues"], held)
                if held:
                    self.assertIn(field, row["冲突字段"])
                self.assertEqual(row["对应读数"], "82.1%")

    def test_same_time_and_score_on_another_arm_cannot_repair_a_selected_excerpt(self):
        a = "5 h after exposure, model A accuracy was 82.1%"
        b = "a separate 5 h later, model B accuracy was 82.1%"
        for subject, excerpt, held in (("model A", a, True), ("model B", b, False)):
            with self.subTest(subject=subject):
                rec, payload = example("The elapsed time was 0.", a + " and " + b + ".",
                                       text=subject + " accuracy was 82.1%", value="82.1")
                claim = payload["decisions"][0]["claims"][0]
                claim["context"]["time"] = "5 h"
                claim["attribution"] = dict(subject=subject, excerpt=excerpt, evidence_id=claim["evidence_ids"][0])
                rows = []
                approved = apply_review_decisions([rec], TOPIC, payload=payload, checks=rows)
                self.assertEqual(bool(approved), not held)
                row, = rows
                self.assertEqual("page_split_reading" in row["issues"], held)
                match, = json.loads(row["matches_json"])
                self.assertEqual(match["start"], row["原句"].index(excerpt) + excerpt.index("82.1%"))

    def test_abstract_matching_the_same_offset_is_not_a_pdf_fragment(self):
        rec, payload = example(first=True, abstract="A" * (len(LEFT + GAP) - 1) + " " + RIGHT)
        self.assertEqual(rec.evidence[0]["source_kind"], "verified_abstract")
        self.assertEqual(rec.verified_abstract.index("15%"), rec.results_excerpt.index("15%"))
        self.check_review((rec, payload), held=False)

    def test_synthesis_rechecks_a_previously_accepted_fragment(self):
        rec, payload = example()
        # Model an older review file without derived claim IDs or quantity checks.
        rec.review_status, rec.review_notes = "approved", "Fixture: Synthetic"
        saved = deepcopy(payload["decisions"][0])
        del saved["decision"]
        saved.update(_reference_fields(rec), topic_hash=TOPIC.fingerprint, identity_checks=rec.identity_checks)
        saved["claims"][0]["evidence"] = rec.evidence[-1:]
        with self.assertRaisesRegex(ValueError, "第 2 批.*数值或归属需复核"):
            _check_approvals([rec], [saved], TOPIC, batch=2)
