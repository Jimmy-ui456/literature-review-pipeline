"""Check rewritten readings against their own original quotations."""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from litsearch.evidence import _REVIEW_CONTEXT_FIELDS
from litsearch.synthesis import prepare
from litsearch.synthesis_draft import _contexts, _line, read_previous
from litsearch.synthesis_sources import Claim, load_catalog
from tests.synthesis_fixture import fixture, outline, save


def result(uid: str, subject: str, number: str) -> Claim:
    text = f"模型 {subject} 的测试集准确率为 {number}%。"
    data = {"kind": "quantitative", "text": text,
            "context": {"metric": "other", "value": number, "unit": "%"},
            "evidence": [{"quote": f"Model {subject} achieved {number}% accuracy on the test set.",
                          "id": "card-" + uid, "source_kind": "pdf_results"}]}
    return Claim(uid * 24, {}, data, [1])


class ComparisonNotesTests(unittest.TestCase):
    @staticmethod
    def row(uid, **fields):
        claim = result(uid, "A", "82.1")
        defaults = dict.fromkeys(_REVIEW_CONTEXT_FIELDS, "not_applicable")
        claim.data["context"] = {**defaults, **claim.data["context"], **fields}
        return claim

    def test_equal_readings_can_have_different_conditions_or_metric_names(self):
        for key in ("model", "dataset", "split", "group", "subject", "condition", "metric_name",
                    "product", "intervention", "strain", "temperature", "duration", "geometry"):
            with self.subTest(field=key):
                note = _contexts([self.row("a", **{key: "left"}), self.row("b", **{key: "right"})])
                self.assertIn(key, note)
                self.assertIn("勿直接排名", note)
                self.assertNotIn("left", note)
                self.assertNotIn("right", note)

    def test_optional_fields_and_existing_warnings_survive_reordering(self):
        a = self.row("a", time="start")
        b = self.row("b", time="end", dataset="evaluation")
        c = self.row("c", time="start", group="test")
        note = _contexts([a, b, c])
        self.assertEqual(note, _contexts([c, a, b]))
        for key in ("time", "dataset", "group"):
            self.assertEqual(note.count(key), 1)

    def test_numerical_result_and_unrecognized_notes_do_not_determine_comparability(self):
        first = self.row("a", value="82.1", limitations="first")
        other = self.row("b", value="78.6", limitations="second", private_note=["internal"])
        plain = Claim("c" * 24, {}, {"kind": "qualitative"}, [1])
        self.assertIsNone(_contexts([plain, first]))
        self.assertEqual(_contexts([first, plain, other]), "同字段不保证可比，请核对研究对象、样本和对照")

    def test_missing_optional_condition_differs_from_an_explicit_status(self):
        unknown = self.row("a", dataset="not_reported")
        self.assertIn("dataset", _contexts([self.row("b"), unknown]))
        self.assertEqual(_contexts([unknown, self.row("c", dataset="not_reported")]),
                         "同字段不保证可比，请核对研究对象、样本和对照")


class SentenceTests(unittest.TestCase):
    def setUp(self):
        self.a, self.b = result("a", "A", "82.1"), result("b", "B", "78.6")

    def issues(self, text, *sources):
        chosen = {r.uid: r for r in sources or [self.a]}
        markers = ", ".join("@" + uid for uid in chosen)
        return _line(f"{text} [{markers}]", chosen, set(chosen)).issues

    def blocked(self, *args):
        return [message for level, message in self.issues(*args) if level == "阻止"]

    def test_rewrite_matching_its_exact_quote_still_checks_conditions_and_ambiguity(self):
        quote = "Model A achieved a test accuracy of 82.1%."
        self.a.data["evidence"][0]["quote"] = quote
        self.assertFalse(self.blocked(quote))
        for mismatch in ({"metric": "precision"}, {"model": "Model B"}):
            with self.subTest(mismatch=mismatch), patch.dict(self.a.data["context"], mismatch):
                self.assertTrue(self.blocked(quote))
        for phrase in ("Models A and B achieved a test accuracy of 82.1%.",
                       "Training set and test set accuracy reached 82.1%."):
            with self.subTest(phrase=phrase):
                self.a.data["evidence"][0]["quote"] = phrase
                self.assertTrue(self.blocked(phrase))

    def test_preserve_value_but_switch_metric_split_or_model(self):
        self.assertFalse(self.issues(self.a.text))
        for field, replacement in [("准确率", "召回率"), ("测试集", "训练集"), ("模型 A", "模型 B")]:
            with self.subTest(field=field):
                self.assertTrue(self.blocked(self.a.text.replace(field, replacement)))
        safe = self.issues("测试集上模型 A 的准确率达 82.1%。")
        self.assertEqual({level for level, _ in safe}, {"待确认"})

    def test_multiple_cards_do_not_allow_crossing_the_arms(self):
        good = "模型 A 的准确率为 82.1%，模型 B 的准确率为 78.6%。"
        swapped = "模型 A 的准确率为 78.6%，模型 B 的准确率为 82.1%。"
        self.assertFalse(self.blocked(good, self.a, self.b))
        self.assertEqual(len(self.blocked(swapped, self.a, self.b)), 2)
        ambiguous = self.issues("模型 A 和模型 B 的准确率分别为 82.1% 和 78.6%。", self.a, self.b)
        self.assertTrue(any("无法唯一对应" in msg for _, msg in ambiguous))

    def test_negative_and_multiple_sentence_or_hidden_citation(self):
        self.assertTrue(self.blocked("模型 A 的测试集准确率不为 82.1%。"))
        self.assertTrue(self.blocked("模型 A 的测试集准确率为 82.1%。 [PMID 123]"))
        self.assertTrue(self.blocked("模型 A 的测试集准确率为 82.1%。 [1]–[3]"))
        self.assertTrue(self.blocked("模型 A 的测试集准确率为 82.1%。\x00"))
        self.a.data["text"] = "模型 A 的准确率为 82.1%。这个结果不适用于训练集。"
        self.assertTrue(self.blocked(self.a.text))

    def test_a_lock_cannot_turn_a_changed_metric_into_a_verified_reading(self):
        with tempfile.TemporaryDirectory() as tmp, patch("socket.socket.connect", side_effect=AssertionError):
            root = Path(tmp)
            run = fixture(root / "source")
            spec = save(root / "outline.json", outline(*load_catalog([run]).claims))
            v1, v2 = root / "first", root / "second"
            prepare(v1, runs=(run,), outline_file=spec)
            copy = root / "edited.txt"
            copy.write_text((v1 / "draft.txt").read_text(encoding="utf8").replace("准确率", "召回率"), encoding="utf8")
            prepare(v2, runs=(run,), previous=v1, draft=copy)
            self.assertIn("召回率", read_previous(v2).lines["results"][0])
            self.assertNotIn("召回率", (v2 / "manuscript.md").read_text(encoding="utf8"))
            with self.assertRaises(ValueError):
                prepare(root / "blocked", runs=(run,), previous=v2, lock=("results",))
            self.assertFalse((root / "blocked").exists())
