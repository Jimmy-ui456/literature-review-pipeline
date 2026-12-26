"""Distinguish single-letter units in separate reports from shared owners."""
import unittest

from litsearch.claim_checks import check_quantities


class MeasurementOwnerTests(unittest.TestCase):
    def select(self, full, fragment, subject, value="2", unit="V"):
        return check_quantities(fragment, {"value": value, "unit": unit},
                                [{"id": "card", "quote": full}],
                                {"evidence_id": "card", "subject": subject, "excerpt": fragment})

    def test_two_explicit_reports_can_be_selected_independently(self):
        for unit in ("V", "W", "A", "K", "J"):
            for join in (" and ", " versus ", ", "):
                left, right = f"model A measured 3 {unit}", f"model B measured 2 {unit}"
                full = left + join + right + "."
                for fragment, subject, value in ((left, "model A", "3"), (right, "model B", "2")):
                    with self.subTest(full=full, fragment=fragment):
                        result = self.select(full, fragment, subject, value, unit)
                        self.assertFalse(result["issues"])
                        match, = result["matches"]
                        self.assertEqual(match["start"], full.index(f"{value} {unit}"))
        full = "模型A测得3 V，模型B测得2 V。"
        self.assertFalse(self.select(full, "模型B测得2 V", "模型B")["issues"])

    def test_only_the_independently_supported_reading_can_be_used(self):
        left = "model A measured 3 mV ± 0.2 V"
        right = "model B measured 3 mV"
        full = left + " versus " + right + "."
        valid = self.select(full, right, "model B", "3", "mV")
        self.assertFalse(valid["issues"])
        self.assertEqual(valid["matches"][0]["start"], full.rindex("3 mV"))
        self.assertTrue(self.select(full, left, "model A", "3", "mV")["issues"])
        self.assertTrue(self.select(full, left.split(" ±")[0], "model A", "3", "mV")["issues"])

    def test_a_joint_subject_or_ambiguous_label_cannot_be_cut(self):
        right = "model B measured 2 V"
        for prefix in ("V", "group V", "model V", "A", "Trial 2 A", "Group 2 A", "2 A",
                       "model A in trial 2 A", "model A measured group V", "model A measured 3 V and C",
                       "model A measured 3 V and group V", "model A measured 3 V, model C"):
            with self.subTest(prefix=prefix):
                result = self.select(prefix + " and " + right + ".", right, "model B")
                self.assertIn("invalid_attribution", result["issues"])
        shared = "model A measured 3 V and model B and model C measured 2 V."
        self.assertIn("invalid_attribution",
                      self.select(shared, "model C measured 2 V", "model C")["issues"])
        self.assertIn("invalid_attribution", self.select("模型A和模型B测得2 V。", "模型B测得2 V", "模型B")["issues"])

    def test_do_not_discard_a_condition_negation_or_another_possible_owner(self):
        right = "model B measured 2 V"
        both = "model A measured 3 V and " + right
        for full in ("If " + both + ", the alarm would have sounded.",
                     "It is false that " + both + ".",
                     "With load disconnected, " + both + ", and model C measured 1 V.",
                     "model A measured 3 V or " + right + ".",
                     "model A measured 3 V / " + right + ".",
                     both + " if disconnected.", both + " on the test set.",
                     both + " are alternative explanations.",
                     "MODEL B measured 3 V and " + right + ".",
                     "model  B measured 3 V and " + right + "."):
            with self.subTest(full=full):
                self.assertIn("invalid_attribution", self.select(full, right, "model B")["issues"])
        for before, after in (("The rejected hypothesis stated that ", "."),
                              ("The test accuracy study reported ", " on the test set.")):
            right = "model B measured 3 mV"
            full = before + "model A measured 3 mV ± 0.2 V versus " + right + after
            result = self.select(full, right, "model B", "3", "mV")
            self.assertIn("invalid_attribution", result["issues"])

    def test_an_owner_or_predicate_cannot_be_cut_out_of_the_selected_statement(self):
        full = "model A measured 3 V and model B measured 2 V."
        for excerpt, subject, value in (("B measured 2 V", "B", "2"),
                                        ("measured 3 V", "measured", "3"),
                                        ("model A measured 3 V and", "model A", "3")):
            with self.subTest(excerpt=excerpt):
                self.assertIn("invalid_attribution", self.select(full, excerpt, subject, value)["issues"])
