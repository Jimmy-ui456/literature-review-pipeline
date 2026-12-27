"""PDF page numbers must not separate a reading from its meaning."""
from copy import deepcopy
import unittest

from litsearch.claim_checks import check_quantities
from litsearch.evidence import apply_review_decisions, build_evidence_cards, review_template
from tests.test_claim_checks import TEXT, TOPIC, check, reviewed


PAGE = "\n\n[[PAGE 3]]\n"


class ClaimPageBoundaryTests(unittest.TestCase):
    def test_a_suffix_cannot_stand_in_for_a_whole_reading(self):
        for prefix, right, value in (
                ("18", "2.1%", "2.1"), ("82.", "1%", "1"), ("１２，", "３４５％", "345"),
                ("1", ".25%", ".25"), ("3.2e", "5%", "5"), ("3 × 10^", "2%", "2"),
                ("−", "82.1%", "82.1"), ("﹢", "82.1%", "82.1"), ("≤", "82.1%", "82.1"),
                ("<", "82.1%", "82.1"), ("!=", "82.1%", "82.1"), ("~", "82.1%", "82.1"),
                ("80 to", "82.1%", "82.1"), ("80% –", "82.1%", "82.1"), ("82.1% ±", "2.1%", "2.1")):
            with self.subTest(prefix=prefix):
                quote = f"Model A accuracy was {prefix}{PAGE}{right} on dataset D."
                result = check(f"Model A accuracy was {value}% on dataset D.", quote, value)
                self.assertTrue(result["issues"])
                self.assertFalse(result["matches"])
        self.assertTrue(check(TEXT, "Model A accuracy was 8" + PAGE + "2.1% on dataset D.")["issues"])

    def test_the_reading_must_not_end_at_the_page_if_the_unit_or_range_continues(self):
        for reading, tail, value, unit in (
                ("82.1%", "± 2.1%", "82.1", "%"), ("82.1%", "to 92.1%", "82.1", "%"),
                ("3 s", "⁻¹", "3", "s"), ("3 mV", "± 0.2 V", "3", "mV")):
            with self.subTest(reading=reading, tail=tail):
                result = check(reading, reading + PAGE + tail, value, unit)
                self.assertTrue(result["issues"])
                self.assertFalse(result["matches"])

    def test_even_a_notation_that_needs_review_cannot_give_a_valid_operand(self):
        for left, right, value, unit in (("1,2", "50 ms", "50", "ms"), ("3,125", ".2 ms", ".2", "ms"),
                                         ("±1.", "5 V", "5", "V"), ("3 s⁻", "¹", "3", "s"),
                                         ("10⁻", "5 V", "5", "V"), ("1", ",250 ms", "250", "ms")):
            with self.subTest(left=left, right=right):
                text = f"{value} {unit}"
                quote = "The device required " + left + PAGE + right + " for treatment."
                result = check(text, quote, value, unit)
                self.assertTrue(result["issues"])
                self.assertFalse(result["matches"])
                if text in right:
                    fragment = right + " for treatment."
                    bad = check_quantities(fragment, {"value": value, "unit": unit}, [{"id": "a", "quote": quote}],
                                           {"evidence_id": "a", "subject": "treatment", "excerpt": fragment})
                    self.assertIn("invalid_attribution", bad["issues"])
                    self.assertFalse(bad["matches"])

    def test_a_broken_unit_or_operator_cannot_supply_a_different_measurement(self):
        for left, right, value, unit in (("1.250 m", "s", "1.250", "m"), ("82.1% (", "w/w)", "82.1", "%"),
                                         ("82.1% (w/w", ")", "82.1", "%"), ("80 t", "o 90%", "90", "%"),
                                         ("!", "=82.1%", "82.1", "%"), ("3/", "4 V", "4", "V")):
            with self.subTest(left=left):
                quote = "Model A measured " + left + PAGE + right + " for treatment."
                fragment = f"Model A measured {value} {unit}".replace(" %", "%")
                result = check(fragment, quote, value, unit)
                self.assertTrue(result["issues"])
                self.assertFalse(result["matches"])
                if fragment in quote:
                    bad = check_quantities(fragment, {"value": value, "unit": unit}, [{"id": "a", "quote": quote}],
                                           {"evidence_id": "a", "subject": "Model A", "excerpt": fragment})
                    self.assertIn("invalid_attribution", bad["issues"])
                    self.assertFalse(bad["matches"])

    def test_limit_negation_and_direction_survive_a_page_break(self):
        for left, right, wrong in (
                ("less than", "82.1%", "82.1%"), ("at", "least 82.1%", "82.1%"),
                ("did not", "increase by 82.1%", "increased by 82.1%"),
                ("did not reach", "82.1%", "82.1%"), ("未达到", "82.1%", "82.1%"),
                ("82.1%", "or higher", "82.1%"), ("82.1%", "以下", "82.1%"),
                ("82.1%", "increase", "82.1%")):
            with self.subTest(left=left, right=right):
                quote = left + PAGE + right
                self.assertTrue(check(wrong, quote)["issues"])
                good = check(left + " " + right, quote)
                self.assertFalse(good["issues"])
                match, = good["matches"]
                self.assertEqual(quote[match["start"]:match["end"]], "82.1%")

    def test_a_chinese_qualifier_can_straddle_the_break(self):
        for left, right in (("未", "达到82.1%"), ("至", "少82.1%"), ("82.1%以", "下"), ("不", "超过82.1%")):
            with self.subTest(left=left, right=right):
                quote = left + PAGE + right
                self.assertTrue(check("82.1%", quote)["issues"])
                self.assertFalse(check(left + right, quote)["issues"])
        self.assertTrue(check("超过82.1%", "不" + PAGE + "超过82.1%")["issues"])

    def test_empty_pages_and_indentation_do_not_consume_qualifier_context(self):
        for gap in (PAGE + " " * 90, PAGE + "\n[[PAGE 4]]\n[[PAGE 5]]\n[[PAGE 6]]\n"):
            with self.subTest(gap=gap):
                self.assertTrue(check("82.1%", "did not reach" + gap + "82.1%")["issues"])
                self.assertTrue(check("82.1%", "82.1%" + gap + "increase")["issues"])
                self.assertTrue(check("82.1%", "3e" + gap + "82.1%")["issues"])
                self.assertTrue(check("82.1%", "3" + gap + "82.1%")["issues"])
                self.assertFalse(check("82.1% increase", "82.1%" + gap + "increase")["issues"])

    def test_qualifiers_and_separate_sentences_are_not_mistaken_for_numeric_fragments(self):
        for text, quote in (
                ("Model A test set accuracy was 82.1%.", "Model A test" + PAGE + "set accuracy was 82.1%."),
                ("82.1% of samples reached the target.", "See Figure 8." + PAGE + "82.1% of samples reached the target.")):
            with self.subTest(quote=quote):
                result = check(text, quote)
                self.assertFalse(result["issues"])
                self.assertEqual(result["matches"][0]["start"], quote.index("82.1%"))

    def test_a_named_score_must_be_contiguous_even_if_its_metric_is_on_the_other_page(self):
        for phrase, left, right in (("0.912 AUC", "0.912", "AUC"), ("F1 was 0.912", "F1 was", "0.912")):
            text = f"Model A recorded {phrase} on dataset D."
            quote = text.replace(phrase, left + PAGE + right)
            result = check(text, quote, "0.912", "not_applicable")
            self.assertFalse(result["issues"])
            match, = result["matches"]
            self.assertEqual(quote[match["start"]:match["end"]], "0.912")
            wrong = text.replace(phrase, "0.912 AUROC")
            self.assertTrue(check(wrong, quote, "0.912", "not_applicable")["issues"])
        for quote in ("0.91" + PAGE + "2 AUC", "0.912" + PAGE + "AUROC", "0.912" + PAGE + "% AUC",
                      "0.912" + PAGE + "AUC and 0.823 AUC", "at least 0.912" + PAGE + "AUC"):
            with self.subTest(quote=quote):
                self.assertTrue(check("0.912 AUC", quote, "0.912", "not_applicable")["issues"])

    def test_a_numeric_model_label_keeps_the_same_owner_check_with_or_without_a_break(self):
        text = "82.1% of samples reached the target."
        for gap in (" ", PAGE):
            quote = "For comparison with model 8," + gap + text
            self.assertEqual(check(text, quote)["issues"], ["ambiguous_attribution"])
            result = check_quantities(text, {"value": "82.1", "unit": "%"}, [{"id": "a", "quote": quote}],
                                      {"evidence_id": "a", "subject": "samples", "excerpt": text})
            self.assertFalse(result["issues"])
            self.assertEqual(result["matches"][0]["start"], quote.index("82.1%"))

    def test_excerpt_must_keep_context_even_when_it_begins_on_the_next_page(self):
        def audit(quote, fragment, model):
            return check_quantities(fragment, {"value": "82.1", "unit": "%"},
                                    [{"id": "source", "quote": quote}],
                                    {"evidence_id": "source", "subject": model, "excerpt": fragment})

        for left in ("<", "−", "1", "less than", "at least"):
            with self.subTest(left=left):
                clipped = "82.1% for model A"
                other = "82.1% for model B"
                quote = "Accuracy was " + left + PAGE + clipped + " and " + other + "."
                bad = audit(quote, clipped, "model A")
                self.assertIn("invalid_attribution", bad["issues"])
                self.assertFalse(bad["matches"])
                good = audit(quote, other, "model B")
                self.assertFalse(good["issues"])
                self.assertEqual(good["matches"][0]["start"], quote.rindex("82.1%"))

    def test_complete_values_keep_their_original_offsets(self):
        for page in (PAGE, "[[PAGE 125]] ", "\r\n[[PAGE 999999999]]\r\n"):
            for split in ("Model", "accuracy", "was", "82.1%", "on", "dataset"):
                with self.subTest(page=page, split=split):
                    quote = TEXT.replace(split + " ", split + page)
                    result = check(TEXT, quote)
                    self.assertFalse(result["issues"])
                    match, = result["matches"]
                    self.assertEqual(match["start"], quote.index("82.1%"))
                    self.assertEqual(quote[match["start"]:match["end"]], match["reading"])
        self.assertTrue(check("3%", PAGE + "%", "3")["issues"])

    def test_one_missing_limit_holds_the_paper_and_preserves_the_review(self):
        rec, _, item = reviewed()
        rec.abstract = rec.verified_abstract = ""
        rec.results_excerpt = ("Results\nModel A accuracy was less than" + PAGE + "82.1% on dataset D. "
                               "Model B accuracy was 92.1% on dataset D.")
        rec.results_pages = [2, 3]
        rec.pdf_identity_status = "matched"
        rec.pdf_sha256 = "a" * 64
        build_evidence_cards(rec, TOPIC)
        cards = deepcopy(rec.evidence)
        self.assertEqual(cards[0]["pages"], [2, 3])
        payload = review_template([rec], TOPIC)
        other = deepcopy(item)
        other["text"] = cards[1]["quote"]
        other["context"]["value"] = "92.1"
        for claim, card in zip((item, other), cards):
            claim["evidence_ids"] = [card["id"]]
        payload["decisions"][0].update(decision="include", reviewer="Fixture", reason="Synthetic test",
                                       claims=[item, other])
        saved, rows = deepcopy(payload), []
        self.assertFalse(apply_review_decisions([rec], TOPIC, payload=payload, checks=rows))
        self.assertEqual([r["review_status"] for r in rows], ["blocked_quantity"] * 2)
        self.assertTrue(rows[0]["issues"])
        self.assertFalse(rows[1]["issues"])
        self.assertEqual(payload, saved)
        item["text"] = TEXT.replace("was ", "was less than ")
        approved, = apply_review_decisions([rec], TOPIC, payload=payload)
        self.assertEqual(len(approved["claims"]), 2)
        self.assertEqual(rec.evidence, cards)
        self.assertEqual(approved["claims"][0]["evidence"], cards[:1])
