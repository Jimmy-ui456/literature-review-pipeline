"""Synthetic controls for section headings beside explicit study labels."""
from __future__ import annotations

import unittest
from copy import deepcopy

from litsearch.claim_checks import _labels, check_quantities
from litsearch.engineering import _quote_replays
from litsearch.evidence import apply_review_decisions, build_evidence_cards, review_template
from tests.test_claim_checks import TOPIC, check, reviewed


class SectionNameTests(unittest.TestCase):
    def test_a_heading_is_not_the_model_or_group_name(self):
        for title in ("Results\n", "3. Results and Discussion\r\n", "Experimental Results\n",
                      "Results ", "Abstract\n", "Results\n[[PAGE 3]]\n"):
            for label in ("模型", "设备", "数据集", "样品", "传感器", "组别", "组"):
                with self.subTest(title=title, label=label):
                    a, b = (f"{label}{name}的准确率为82.1%。" for name in ("A1", "A10"))
                    self.assertFalse(check(a, title + a)["issues"])
                    self.assertTrue(check(a, title + b)["issues"])
                    self.assertTrue(check(title + a, title + b)["issues"])
        self.assertIn("ambiguous_attribution", check("模型A的准确率为82.1%。",
                                                     "Results\n模型A和B的准确率为82.1%。")["issues"])

    def test_an_english_label_can_be_followed_by_another_label(self):
        for title, label in (("groups: ", "Group"), ("Dataset\n", "Model"), ("Group\r\n", "Device")):
            with self.subTest(title=title):
                a, b = (f"{label} {name} accuracy was 82.1%." for name in "AB")
                self.assertFalse(check(a, title + a)["issues"])
                self.assertTrue(check(title + a, title + b)["issues"])
        self.assertEqual(_labels("groups: Group A, Group B, and Group C"), {"group": {"A", "B", "C"}})
        self.assertEqual(_labels("Model\nA"), {"model": {"A"}})
        for name in ("Group-A", "Sensor_2", "Dataset-10"):
            self.assertEqual(_labels("Model " + name), {"model": {name}})

    def test_competing_short_names_need_an_owner_but_metrics_are_not_names(self):
        self.assertIn("ambiguous_attribution", check("X 模型 A 准确率为82.1%。",
                                                     "X 模型 B 准确率为82.1%。")["issues"])
        for metric in ("F1", "R²", "R2", "N = 25", "X = 1", "2 V"):
            self.assertEqual(_labels("ResNet 模型 " + metric + " 分数"), {"model": {"ResNet"}})
        self.assertEqual(_labels("A模型 B 数据集准确率"), {"model": {"A"}, "dataset": {"B"}})
        self.assertEqual(_labels("A模型 B组得分"), {"model": {"A"}, "group": {"B"}})

    def test_statistics_and_metrics_after_a_name_do_not_relabel_it(self):
        for term in ("P 值", "P value", "C 统计量", "Z score"):
            with self.subTest(term=term):
                quote = f"A模型 {term}为0.05，准确率为82.1%。"
                self.assertFalse(check("A模型的准确率为82.1%。", quote)["issues"])
                self.assertTrue(check("B模型的准确率为82.1%。", quote)["issues"])
        for metric in ("F1-score", "AUC", "Accuracy", "R2"):
            with self.subTest(metric=metric):
                quote = f"Model Sensor {metric} was 82.1%."
                self.assertFalse(check(f"Model Sensor had an {metric} of 82.1%.", quote)["issues"])
                self.assertEqual(_labels(quote), {"model": {"Sensor"}})

    def test_an_excerpt_cannot_choose_between_two_names_by_cutting_one_off(self):
        for gap in (" ", "\n[[PAGE 3]]\n"):
            for names in (("X", "A"), ("Ｘ", "Ａ")):
                with self.subTest(gap=gap, names=names):
                    a, b = names
                    end = f"{b}的准确率为82.1%。"
                    excerpt = "模型 " + end
                    source = a + gap + excerpt
                    for piece in (excerpt, end):
                        detail = check_quantities(
                            piece, {"value": "82.1", "unit": "%"}, [{"id": "a", "quote": source}],
                            {"evidence_id": "a", "subject": "准确率", "excerpt": piece},
                        )
                        self.assertIn("invalid_attribution", detail["issues"])
                        self.assertFalse(_quote_replays(piece, source))
                    self.assertTrue(_quote_replays(source, source))
                    self.assertTrue(_quote_replays(excerpt, "Results" + gap + excerpt))
                    self.assertTrue(_quote_replays(excerpt, "X模型的读数为82.1%。" + gap + excerpt))

    def test_swapping_models_holds_the_paper_until_the_claim_is_corrected(self):
        text = "模型A的准确率为82.1%，已在独立的验证数据上复核。"
        record, _, claim = reviewed()
        record.abstract = record.verified_abstract = ""
        record.results_excerpt = "Results\n[[PAGE 3]]\n" + text
        record.results_pages = [2, 3]
        record.pdf_identity_status = "matched"
        record.pdf_sha256 = "d" * 64
        build_evidence_cards(record, TOPIC)
        cards = deepcopy(record.evidence)
        template = review_template([record], TOPIC)
        ids = [cards[-1]["id"]]
        claim.update(text="Results\n" + text.replace("模型A", "模型B"), evidence_ids=ids)
        other = dict(kind="qualitative", text="The model was evaluated.", evidence_ids=ids)
        template["decisions"][0].update(decision="include", reviewer="Tester", reason="Synthetic example",
                                        claims=[claim, other])
        original = deepcopy(template)
        rows = []
        self.assertFalse(apply_review_decisions([record], TOPIC, payload=template, checks=rows))
        self.assertEqual([row["review_status"] for row in rows], ["blocked_quantity"] * 2)
        self.assertEqual((template, record.evidence), (original, cards))
        claim["text"] = text
        approved, = apply_review_decisions([record], TOPIC, payload=template)
        self.assertEqual(len(approved["claims"]), 2)
        self.assertEqual(record.evidence, cards)
