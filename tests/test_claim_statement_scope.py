"""An assumption or an explicitly denied result must not become an observation."""
from copy import deepcopy
import unittest

from litsearch.claim_checks import check_quantities
from litsearch.evidence import apply_review_decisions
from tests.test_claim_checks import TOPIC, check, reviewed


class StatementScopeTests(unittest.TestCase):
    def test_a_condition_or_denial_cannot_be_lost_in_a_rewrite(self):
        for result, prefix, suffix in (
            ("Model A accuracy was 82.1%", "If ", ", the alarm would sound."),
            ("Model A accuracy was 82.1%", "It is false that ", "."),
            ("Model A accuracy was 82.1%", "It was not the case that ", "."),
            ("Model A accuracy was 82.1%", "Suppose that ", "."),
            ("Model A accuracy was 82.1%", "", " if the test was repeated."),
            ("模型A准确率为82.1%", "如果", "，则会报警。"),
            ("模型A准确率为82.1%", "并非", "。"),
            ("模型A准确率为82.1%", "假设", "。"),
        ):
            with self.subTest(prefix=prefix, suffix=suffix):
                quote = prefix + result + suffix
                detail = check(result, quote)
                self.assertIn("subject_or_condition_mismatch", detail["issues"])
                self.assertIn("condition", detail["conflicting_fields"])
                self.assertFalse(check(quote, quote)["issues"])

    def test_a_shared_conditional_does_not_override_reading_modifiers(self):
        detail = check("If accuracy was 82.1%, the alarm would sound.",
                       "If accuracy rose 82.1%, the alarm would sound.")
        self.assertIn("unverified_qualifier", detail["issues"])
        self.assertIn("change_basis", detail["unchecked_fields"])

    def test_abbreviations_inside_a_denial_do_not_end_the_statement(self):
        text = "model B measured 2 mV"
        for before in ("If e.g. the light were on, ", "It is false that, for example, ",
                       "If the flag != 1, ", "如果开关状态！＝1，",
                       "It is false that the result in Fig. A shows that "):
            with self.subTest(before=before):
                detail = check(text, before + text + ".", "2", "mV")
                self.assertIn("subject_or_condition_mismatch", detail["issues"])

    def test_clipping_an_entire_statement_does_not_depend_on_unit_or_spacing(self):
        for unit in ("V", "mV", "ms", "%"):
            for pad in ("", " "):
                a = f"model A measured 3{pad}{unit}"
                b = f"model B measured 2{pad}{unit}"
                both = a + " and " + b
                for before, after in (("It is false that ", "."), ("If ", ", the alarm would sound."),
                                      ("", " if disconnected."), ("The rejected hypothesis stated that ", ".")):
                    quote = before + both + after
                    for part, subject, number in ((a, "model A", "3"), (b, "model B", "2")):
                        with self.subTest(quote=quote, part=part):
                            detail = check_quantities(
                                part, {"value": number, "unit": unit}, [{"id": "c", "quote": quote}],
                                {"evidence_id": "c", "subject": subject, "excerpt": part})
                            self.assertIn("invalid_attribution", detail["issues"])
                            self.assertFalse(detail["matches"])

    def test_a_qualified_result_holds_sibling_claims_until_rechecked(self):
        text = "模型B在本次实验所用独立测试数据上的准确率为82.1%"
        quote = "如果" + text + "，就应当报警。"
        rec, payload, claim = reviewed(quote=quote, text=text + "。")
        claim["attribution"] = dict(evidence_id=claim["evidence_ids"][0], subject="模型B", excerpt=text)
        payload["decisions"][0]["claims"].append(
            dict(kind="qualitative", text="The model was evaluated.", evidence_ids=claim["evidence_ids"]))
        original = deepcopy(payload)
        checks = []
        self.assertFalse(apply_review_decisions([rec], TOPIC, payload=payload, checks=checks))
        self.assertEqual([item["review_status"] for item in checks], ["blocked_quantity"] * 2)
        self.assertIn("invalid_attribution", checks[0]["issues"])
        self.assertEqual(payload, original)
        claim["attribution"]["excerpt"] = quote
        self.assertFalse(apply_review_decisions([rec], TOPIC, payload=payload))
        claim["text"] = quote
        paper, = apply_review_decisions([rec], TOPIC, payload=payload)
        self.assertEqual(len(paper["claims"]), 2)
        match, = paper["claims"][0]["quantity_check"]["matches"]
        self.assertEqual(quote[match["start"]:match["end"]], "82.1%")

    def test_independent_statements_and_similar_words_remain_selectable(self):
        b = "model B measured 2 mV"
        for prefix in ("model A measured 3 mV and ", "If needed, the alert sounds. ",
                       "It is false that the light is on; ", "In the IFN analysis, ",
                       "For the IF signal, ", "In an IF experiment, ", "IF = 1 and ", "IF ≥ 1; "):
            with self.subTest(prefix=prefix):
                quote = prefix + b + "."
                detail = check_quantities(
                    b, {"value": "2", "unit": "mV"}, [{"id": "c", "quote": quote}],
                    {"evidence_id": "c", "subject": "model B", "excerpt": b})
                self.assertFalse(detail["issues"])
                self.assertEqual(detail["matches"][0]["start"], quote.index("2 mV"))
        for quote in ("若干轮测试后的准确率为82.1%。", "假设检验后的准确率为82.1%。",
                      "“假设”检验显示准确率为82.1%。", "假设 检验后的准确率为82.1%。",
                      "核查原假设后，准确率为82.1%。", "准确率为82.1%，差异并非来自数据清洗。"):
            with self.subTest(quote=quote):
                self.assertFalse(check("准确率为82.1%", quote)["issues"])
