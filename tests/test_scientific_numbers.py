"""Preserve printed scientific notation all the way to human review."""
from __future__ import annotations

import re
import unittest
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from threading import Event, Lock
from unittest.mock import patch

from litsearch import quantities
from litsearch.core import VALUE_RE, norm_title, normalize_pdf_text, title_key
from litsearch.evidence import QuantitySignal, build_evidence_cards, classify_quantity_signal
from litsearch.models import Record
from litsearch.sources import _pubmed_xml_text
from litsearch.topics import load_topic
from tests.test_publication_quantities import apply_synthetic_review, make_review


class MeasurementTextTests(unittest.TestCase):
    def test_review_pattern_compiles_on_demand_and_caches_only_a_success(self):
        compiled = re.compile(r"\d+ ms", re.I)
        with patch.object(quantities, "re", I=re.I) as regex:
            regex.compile.side_effect = [re.error("compile failed"), compiled]
            load = quantities._review_pattern(compiled.pattern)
            regex.compile.assert_not_called()
            with self.assertRaises(re.error):
                load()
            self.assertIs(load(), compiled)
            self.assertIs(load(), compiled)
            self.assertEqual(regex.compile.call_count, 2)

    def test_review_workers_share_the_first_compilation(self):
        entered, contended = Event(), Event()
        lock = Lock()

        def acquire():
            if not lock.acquire(blocking=False):
                contended.set()
                lock.acquire()

        def compile_pattern(pattern, flags):
            entered.set()
            self.assertTrue(contended.wait(10))
            return re.compile(pattern, flags)

        with patch.object(quantities, "Lock") as factory:
            factory.return_value.__enter__.side_effect = acquire
            factory.return_value.__exit__.side_effect = lock.__exit__
            load = quantities._review_pattern(r"\d+ ms")
        with patch.object(quantities, "re", I=re.I) as regex, ThreadPoolExecutor(1) as worker:
            regex.compile.side_effect = compile_pattern
            first = worker.submit(load)
            self.assertTrue(entered.wait(10))
            self.assertIs(load(), first.result(timeout=10))
            regex.compile.assert_called_once_with(r"\d+ ms", re.I)

    @staticmethod
    def quote_card(text):
        rec = Record("Synthetic optical report", identity_status="verified", verified_abstract=text)
        build_evidence_cards(rec, load_topic())
        return rec.evidence[0]

    def test_hint_keeps_the_whole_spelling_including_percent_words_and_uncertainty(self):
        for quantity in ("3 per cent", "5.1 percent", "−3 percentage points", "0.7个百分点", "千分之七",
                         "百分之三点五", "百分之3.5", "２．８％", "≤ １．２％", "8.13(24)%",
                         "−2 1/4%", "−1.2×10^{-3}%", "2*10^-3%", "5%–7 per cent",
                         "5 μg/L", "7 mg/mL", "2 mg L^{-1}", "3% w/v", "3% (w/w)"):
            sentence = f"The optical report recorded {quantity} after calibration."
            with self.subTest(quantity=quantity):
                card = self.quote_card(sentence)
                self.assertEqual(card["quote"], sentence)
                self.assertEqual(card["quantity_candidates"], [quantity])
                self.assertIs(classify_quantity_signal(sentence), QuantitySignal.QUANTITATIVE)

    def test_typeset_numbers_never_turn_an_exponent_or_uncertainty_into_the_reading(self):
        for quantity in ("2.4e -3%", "1.2 e − 3%", "3.1E− 4 %", "1.5·10^(-3)%", "３．２Ｅ－ ４ ％",
                         "2.1 +/− 0.2 mg/L", "2.1 + / - 0.2 mg/L", "0.2 (±0.01) mg/L",
                         "1.2 mg/L ± 0.2 mg/L", "3% ± 0.4%", "20 wt%", "20 vol.%",
                         "15.2 pct.", "8 % w:v", "10%–20% (wt/vol)"):
            text = f"The optical sensor showed {quantity}" + ("" if quantity.endswith(".") else ".")
            with self.subTest(quantity=quantity):
                self.assertEqual(self.quote_card(text)["quantity_candidates"], [quantity])
                self.assertIs(classify_quantity_signal(text), QuantitySignal.QUANTITATIVE)

    def test_incomplete_or_mixed_readings_do_not_hide_the_next_independent_value(self):
        for quantity in ("1.5x10+3%", "1, 234%", "5,000%–6%", "60%±5", "1.2 mg/L ± 0.2 g/L",
                         "8.2 (0.3)%", "8.2(0.3) %", "0.45 mmol/L·h", "1.2e 3%", "1.8×10(−3)%",
                         "1.61 g/L + / - 0.04 mg/L"):
            text = f"The optical reading was {quantity} and the control was 4.3%."
            with self.subTest(quantity=quantity):
                self.assertEqual(self.quote_card(text)["quantity_candidates"], ["4.3%"])
                self.assertIs(classify_quantity_signal(text), QuantitySignal.NEEDS_REVIEW)

    def test_statistic_and_label_cases_are_separate(self):
        self.assertIs(classify_quantity_signal("P for trend <0.05"), QuantitySignal.QUANTITATIVE)
        self.assertIs(classify_quantity_signal("n=1,200"), QuantitySignal.NEEDS_REVIEW)
        self.assertIs(classify_quantity_signal("图 3A"), QuantitySignal.NONE)
        self.assertIs(classify_quantity_signal("Figure 3 s"), QuantitySignal.QUANTITATIVE)
        self.assertIs(classify_quantity_signal("Sensor model PCT installed in 2021."), QuantitySignal.NONE)

    def test_no_detached_number_for_unclear_power_separator_or_unit(self):
        for quantity in ("1.5 × 10-3%", "1.5 × 1030%", "1.5x103%", "2 × 5%", "1.5 × 10 +3%",
                         "1 000%", "1\u202f000.23%", "3 mg/L/h", "0.5%/day", "5 g L⁻¹ h⁻¹",
                         "1,000.2%", "1,25%", "10+3%", "２＋４ mg/L"):
            sentence = f"The reading was {quantity} with a separate reference of 9.9%."
            with self.subTest(quantity=quantity):
                card = self.quote_card(sentence)
                self.assertEqual(card["quote"], sentence)
                self.assertEqual(card["quantity_candidates"], ["9.9%"])
                self.assertIs(classify_quantity_signal(sentence), QuantitySignal.NEEDS_REVIEW)
                for kind, context in (("qualitative", None), ("quantitative", {})):
                    topic, rec, payload = make_review(sentence, kind=kind, context=context)
                    with self.assertRaisesRegex(ValueError, "疑似数量表达"):
                        apply_synthetic_review(topic, rec, payload)
                    self.assertEqual(rec.review_status, "pending")

    def test_plus_on_a_label_does_not_hide_a_separate_reading(self):
        text = "Group 3+ 7%, R2+ 8%, reference +3%."
        self.assertEqual(self.quote_card(text)["quantity_candidates"], ["7%", "8%", "+3%"])
        self.assertIs(classify_quantity_signal(text), QuantitySignal.QUANTITATIVE)

    def test_statistical_context_and_mixed_word_percentages_cannot_pass_as_qualitative(self):
        for text in ("P<0.05", "p = .03", "n=84", "N = 12", "r=−0.35", "R² = 0.91",
                     "P ≤ 1.2 × 10^{-4}", "差值为３个百分点。", "The change was 5 percent.",
                     "下降百分之三点五。", "95%CI", "5 per cent of readings"):
            with self.subTest(text=text):
                self.assertIs(classify_quantity_signal(text), QuantitySignal.QUANTITATIVE)
                topic, record, payload = make_review(text)
                with self.assertRaisesRegex(ValueError, "必须标为quantitative"):
                    apply_synthetic_review(topic, record, payload)
                self.assertEqual(record.review_status, "pending")

    def test_figure_panel_and_decade_identifiers_do_not_hide_later_measurements(self):
        for reference in ("Fig. 2A", "Table 8A", "Figure 5 A", "Panel 7 A", "In the 1980s",
                          "Model Active-2A", "Model X-5V"):
            with self.subTest(reference=reference):
                self.assertIs(classify_quantity_signal(reference), QuantitySignal.NONE)
                self.assertIs(classify_quantity_signal(reference + " included 3 A."), QuantitySignal.QUANTITATIVE)
        for measurement in ("The duration was 2000s.", "Current 5 A.", "Figure 5 measured 2 V.",
                            "Figure 5 mA", "Panel 7 A showed 2%"):
            self.assertIs(classify_quantity_signal(measurement), QuantitySignal.QUANTITATIVE)

    def test_power_display_is_consistent_across_pdf_pubmed_and_jats(self):
        expected = "A 10² W source and a 1½ m² panel produced 4 × 10⁻³ V."
        xml = "A 10<sup>2</sup> W source and a 1½ m<sup>2</sup> panel produced 4 × 10<sup>-3</sup> V."
        node = ET.fromstring("<title>" + xml + "</title>")
        for actual in (_pubmed_xml_text(node), norm_title(xml), norm_title(xml.replace("sup", "jats:sup")),
                       normalize_pdf_text(expected), norm_title(expected)):
            with self.subTest(actual=actual):
                self.assertEqual(actual, expected)
                self.assertEqual(normalize_pdf_text(actual), expected)
                self.assertEqual(norm_title(actual), expected)
        self.assertNotEqual(title_key("1½ m"), title_key("11/2 m"))
        self.assertNotEqual(title_key("10² W"), title_key("102 W"))

    def test_nested_xml_preserves_text_order_and_decodes_entities_once(self):
        xml = ("<title>Light at 10<sup><i>−2</i></sup> W "
               "and <b>5 <i>cm</i><sup>2</sup></b> &amp;lt; limit.</title>")
        node = ET.fromstring(xml)
        self.assertEqual(_pubmed_xml_text(node), "Light at 10⁻² W and 5 cm² &lt; limit.")
        self.assertEqual(node.findtext("./sup/i"), "−2")

    def test_value_hints_do_not_drop_sign_power_uncertainty_or_range(self):
        for quantity in ("−5.2%", "3.2e-4%", "3 × 10^-4%", "10⁻³%", "−3.2 × 10⁻² g/L",
                         "(3.2 ± 0.2) × 10⁴%", "5 ± 0.5%", "5–10%", "2%–5%", "1/2%", "1½%",
                         "0.1‰", "≤ 12%", "≥3 g L⁻¹", ".2%", "−0.5 to +2.3%"):
            sentence = f"Optical sensors recorded {quantity} in a simulated report."
            with self.subTest(quantity=quantity):
                self.assertEqual(VALUE_RE.findall(sentence), [quantity])
                rec = Record("A simulated optical test", doi="10.1234/device", verified_abstract=sentence,
                             identity_status="verified")
                build_evidence_cards(rec, load_topic())
                self.assertEqual(len(rec.evidence), 1)
                card = rec.evidence[0]
                self.assertEqual(card["quote"], sentence)
                self.assertEqual(sentence[card["start"]:card["end"]], card["quote"])
                self.assertEqual(card["quantity_candidates"], [quantity])

    def test_quantitative_claims_need_context_for_exponents_fractions_and_physical_units(self):
        for text in ("The reading was 7 × 10⁻³ W.", "The voltage was 10² V.", "Power ≤ 10⁻² mW.",
                     "Time was 1½ s.", "损失为0.1‰。", "电阻为5 Ω。", "电流为5 mA。", "能量为5 eV。",
                     "偏差为5 ppm。", "角度为30°。", "温度为77 K。", "温度为−10 °C。", "漂移为2.5 × 10⁻⁴%。"):
            with self.subTest(text=text):
                self.assertIs(classify_quantity_signal(text), QuantitySignal.QUANTITATIVE)
                topic, rec, decision = make_review(text)
                with self.assertRaisesRegex(ValueError, "必须标为quantitative"):
                    apply_synthetic_review(topic, rec, decision)
                self.assertEqual(rec.review_status, "pending")

    def test_review_uncertain_compound_unit_or_ambiguous_quantity(self):
        for text in ("Irradiance was 3 mW/cm².", "Flow was 10 mL h⁻¹.", "We measured 1 W s⁻¹.",
                     "Frequency was 50 Hz and drift was 3 arbitrary units.", "The reading was 1,25%."):
            with self.subTest(text=text):
                self.assertIs(classify_quantity_signal(text), QuantitySignal.NEEDS_REVIEW)

    def test_everyday_counts_and_model_numbers_are_not_measurements(self):
        for text in ("Sensor X123mA", "We selected 5 observations in 2022.", "Series R4K",
                     "Model A500W", "We reviewed 10 optics publications.", "Chapter 3 describes the device."):
            with self.subTest(text=text):
                self.assertIs(classify_quantity_signal(text), QuantitySignal.NONE)
