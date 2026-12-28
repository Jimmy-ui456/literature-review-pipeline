"""Replay a selected quote against the original snapshot before testing the paragraph."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from litsearch.engineering import CONTEXT, audit_report, digest, load_protocol, text_digest


class EngineeringQuoteTests(unittest.TestCase):
    def compare(self, snapshot, quote, value, unit, *, stale=False):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            doc, catalog, snap, ledger = (root / name for name in
                                          ("draft.txt", "sources.json", "snap.txt", "claims.json"))
            url = "https://example.org/measurements"
            source = dict(id="s", citation="Synthetic observations", urls=[url], kind="research",
                          access_level="full_text", audit_note="Synthetic regression fixture")
            catalog.write_text(json.dumps({"schema_version": 1, "sources": [source]}), encoding="utf8")
            paragraph = quote + " [1]"
            doc.write_text(paragraph + "\nReferences\n[1] " + url, encoding="utf8")
            snap.write_text(snapshot, encoding="utf8")
            context = dict.fromkeys(CONTEXT, "explicit fixture")
            context.update(metric="other", value=value, unit=unit)
            check = dict(paragraph_sha256=text_digest(paragraph), source_ids=["s"], context=context, quote=quote,
                         locator="Results", snapshot_path=snap.name, snapshot_sha256=digest(snap), source_url=url)
            ledger.write_text(json.dumps(dict(schema_version=1, document_sha256=digest(doc), checks=[check])),
                              encoding="utf8")
            if stale:
                snap.write_text(quote, encoding="utf8")
            before = {p: digest(p) for p in root.iterdir()}
            report = audit_report(doc, catalog, load_protocol("wet_etch"), ledger)
            self.assertEqual(before, {p: digest(p) for p in root.iterdir()})
            self.assertFalse(report["scientific_approval"])
            self.assertFalse(report["hard_issues"])
            row, = report["quantity_checks"]
            return row

    def test_another_occurrence_cannot_supply_a_clipped_reading(self):
        for before, fragment, suffix, value, unit in (
            ("1,", "250 ms for model A", "", "250", "ms"),
            ("1\u202f", "250 ms for model A", "", "250", "ms"),
            ("", "model A measured 3 s", "⁻¹", "3", "s"),
            ("", "model A measured 3 s", "^-1", "3", "s"),
            ("", "model A measured 3 s", "<sup>−1</sup>", "3", "s"),
            ("82.", "1% for model A", "", "1", "%"),
            ("", "model A measured 82.1%", " ± 2.1", "82.1", "%"),
        ):
            other = fragment.replace("model A", "model B")
            source = before + fragment + suffix + " and " + other + "."
            with self.subTest(source=source):
                row = self.compare(source, fragment, value, unit)
                self.assertEqual(row["issues"], ["quote_or_locator_not_replayable"])
                self.assertEqual(row["status"], "needs_review")
                control = self.compare(source, other, value, unit)
                self.assertEqual(control["issues"], [])
                match, = control["matches"]
                self.assertEqual(other[match["start"]:match["end"]], match["reading"])

    def test_shortening_the_source_cannot_remove_a_qualifier_or_a_joint_owner(self):
        for quote, full, value, unit in (
            ("82.1%", "Accuracy was at most 82.1%.", "82.1", "%"),
            ("82.1%", "Accuracy did not increase by 82.1%.", "82.1", "%"),
            ("model B measured 2 mV", "It is false that model B measured 2 mV.", "2", "mV"),
            ("model B measured 2 mV", "If " + "the switch and " * 75 + "model B measured 2 mV.", "2", "mV"),
            ("model B measured 2 mV", "model A and model B measured 2 mV.", "2", "mV"),
            ("模型B测得2 mV", "如果模型B测得2 mV，则报警。", "2", "mV"),
        ):
            with self.subTest(snapshot=full):
                row = self.compare(full, quote, value, unit)
                self.assertIn("quote_or_locator_not_replayable", row["issues"])

    def test_other_sentences_and_complete_readings_remain_usable(self):
        for unit in ("V", "mV"):
            quote = f"model B measured 2 {unit}"
            source = f"If the switch opens, the alarm sounds. model A measured 3 {unit} and {quote}. End."
            with self.subTest(unit=unit):
                row = self.compare(source, quote, "2", unit)
                self.assertEqual(row["issues"], [])
                self.assertEqual(row["status"], "mechanical_checks_complete")
        row = self.compare("Accuracy was at most 82.1%.", "at most 82.1%", "82.1", "%")
        self.assertEqual(row["issues"], [])

    def test_period_at_end_of_selected_quote_belongs_to_that_statement(self):
        quote = "model B measured 2 mV."
        snap = "<p>" + quote + "</p> If the switch opens, the alarm will sound."
        self.assertEqual(self.compare(snap, quote, "2", "mV")["issues"], [])

    def test_page_markers_cannot_hide_a_qualifier_or_part_of_a_measurement(self):
        for left, right, excerpt, value, unit in (
            ("Accuracy was less than", "82.1% for model A.", "82.1% for model A.", "82.1", "%"),
            ("The deviation was −.", "25 V on device A.", "25 V on device A.", "25", "V"),
            ("The deviation was <.", "25 V on device A.", "25 V on device A.", "25", "V"),
            ("The deviation was (.", "25 V) on device A.", "25 V", "25", "V"),
            ("Model A measured 3 s⁻", "¹ for the test.", "Model A measured 3 s⁻", "3", "s"),
            ("The result was p<0.", "05 for this sample.", "p<0", "p<0", "not_applicable"),
            ("The result was r²=0.", "94 for this sample.", "r²=0.", "r²=0", "not_applicable"),
            ("Accuracy was ≥", "82.1% for model A.", "82.1% for model A.", "82.1", "%"),
            ("Accuracy was 82.", "1% for model A.", "1% for model A.", "1", "%"),
            ("Accuracy was !", "=82.1% for model A.", "82.1% for model A.", "82.1", "%"),
            ("Latency was 1,", "250 ms for model A.", "250 ms for model A.", "250", "ms"),
            ("Model A measured 1.250 m", "s during the test.", "Model A measured 1.250 m", "1.250", "m"),
            ("Model A measured 3 s", "⁻¹ in the test.", "Model A measured 3 s", "3", "s"),
            ("Model A achieved 82.1%", "or higher on the test.", "Model A achieved 82.1%", "82.1", "%"),
            ("Model A and", "model B measured 3 V.", "model B measured 3 V.", "3", "V"),
            ("模型A的准确率未", "达到82.1%，需验证。", "82.1%，需验证。", "82.1", "%"),
        ):
            with self.subTest(before=left, after=right):
                source = left + "\n[[PAGE 2]]\n[[PAGE 3]]\n" + right
                report = self.compare(source, excerpt, value, unit)
                self.assertEqual(report["issues"], ["quote_or_locator_not_replayable"])
                self.assertEqual(report["status"], "needs_review")

    def test_complete_readings_are_replayable_after_an_ordinary_break(self):
        for left, right, excerpt, value, unit in (
            ("Accuracy was", "82.1% for model A.", "82.1% for model A.", "82.1", "%"),
            ("The labels are in Table 2.", "1% for model A.", "1% for model A.", "1", "%"),
            ("See Figures 7 and 8.", "5% of measurements failed.", "5% of measurements failed.", "5", "%"),
            ("Sample ID was A12.", "2 mV was observed.", "2 mV was observed.", "2", "mV"),
            ("See Fig. S12.", "2 mV was observed.", "2 mV was observed.", "2", "mV"),
            ("The preceding AUC was 0.912.", "15% for model A.", "15% for model A.", "15", "%"),
            ("The earlier loss was 0.12.", "10% of trials failed.", "10% of trials failed.", "10", "%"),
            ("The number tested was n = 12.", "5% of trials failed.", "5% of trials failed.", "5", "%"),
            ("The AUC was 0.912.", "10% of trials failed.", "The AUC was 0.912.", "0.912", "not_applicable"),
            ("See Figure 8.", "82.1% for model A.", "82.1% for model A.", "82.1", "%"),
            ("Model A measured 3 V and", "model B measured 2 V.", "model B measured 2 V", "2", "V"),
            ("Model A measured 3 V", "on the last pass.", "Model A measured 3 V", "3", "V"),
        ):
            with self.subTest(before=left, after=right):
                result = self.compare(left + "\n[[PAGE 12]]\n" + right, excerpt, value, unit)
                self.assertEqual(result["issues"], [])
                match, = result["matches"]
                self.assertEqual(excerpt[match["start"]:match["end"]], match["reading"])

    def test_a_page_break_never_bypasses_a_changed_source(self):
        result = self.compare("Model A reported\n[[PAGE 5]]\n82.1%.", "82.1%", "82.1", "%", stale=True)
        self.assertEqual(result["issues"], ["source_snapshot_missing_or_changed"])

    def test_blank_pages_and_long_notes_do_not_separate_the_limit_from_its_value(self):
        pages = "".join(f"\n[[PAGE {n}]]\n" for n in range(2, 25))
        note = " (" + "validation set " * 20 + "Fig. D. See the caption)"
        for a, b, excerpt in (
            ("Model A reported less than", "82.1% on the test set.", "82.1% on the test set."),
            ("Model A reached 82.1%", "or higher" + note + " on dataset D.", "Model A reached 82.1%"),
            ("Model A reached 82.1% or", "higher" + note + " on dataset D.", "Model A reached 82.1%"),
        ):
            for gap in ("\n[[PAGE 11]]\n", pages):
                with self.subTest(quote=excerpt, pages=len(gap)):
                    row = self.compare(a + gap + b, excerpt, "82.1", "%")
                    self.assertEqual(row["issues"], ["quote_or_locator_not_replayable"])
        text = "82.1% on the test set."
        self.assertFalse(self.compare("Accuracy was" + pages + text, text, "82.1", "%")["issues"])

    def test_snapshot_fingerprint_still_takes_precedence(self):
        row = self.compare("Accuracy was at most 82.1%.", "82.1%", "82.1", "%", stale=True)
        self.assertEqual(row["issues"], ["source_snapshot_missing_or_changed"])
