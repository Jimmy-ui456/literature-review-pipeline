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

    def test_snapshot_fingerprint_still_takes_precedence(self):
        row = self.compare("Accuracy was at most 82.1%.", "82.1%", "82.1", "%", stale=True)
        self.assertEqual(row["issues"], ["source_snapshot_missing_or_changed"])
