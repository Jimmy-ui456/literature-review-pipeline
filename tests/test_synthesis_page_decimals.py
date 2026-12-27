"""A sentence break at a decimal point must not defeat PDF page checks."""
import json
import unittest
from copy import deepcopy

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
