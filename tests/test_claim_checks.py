"""Independent controls for the claim/card boundary. All examples are synthetic."""
from __future__ import annotations

import csv
import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from litsearch.claim_checks import check_quantities
from litsearch.cli import _validate_args, build_parser, run
from litsearch.evidence import apply_review_decisions, build_evidence_cards, review_template
from litsearch.models import Record
from litsearch.outputs import write_records_json
from litsearch.quantities import readings
from litsearch.topics import keyword_topic

TEXT = "Model A accuracy was 82.1% on dataset D."
TWO = "Model A accuracy was 82.1% and model B accuracy was 92.1% on dataset D."
TOPIC = keyword_topic(["accuracy"])


def reviewed(quote=TEXT, text=TEXT, value="82.1", unit="%", **fields):
    rec = Record(title="Synthetic model accuracy benchmark", doi="10.1234/test-only",
                 abstract=quote, identity_status="verified", verified_abstract=quote)
    rec.relevance_status = "direct_candidate"
    build_evidence_cards(rec, TOPIC)
    review = review_template([rec], TOPIC)
    context = dict.fromkeys(("product", "host", "strain", "intervention", "comparator", "cultivation",
                             "medium", "time", "scale", "limitations"), "not_applicable")
    context.update(metric="other", value=value, unit=unit, **fields)
    claim = dict(kind="quantitative", text=text, context=context, evidence_ids=[rec.evidence[0]["id"]])
    review["decisions"][0].update(decision="include", reviewer="Fixture reviewer",
                                  reason="Synthetic software test", claims=[claim])
    return rec, review, claim


def check(text, quote, value="82.1", unit="%", **extra):
    return check_quantities(text, dict(value=value, unit=unit, **extra), [{"id": "a", "quote": quote}])


class NumericBoundaryTests(unittest.TestCase):
    def test_reading_offsets_preserve_original_spelling(self):
        for amount in ("−2.1%", "≤ 82.1 %", "８２．１　％", "1.3×10⁻³ W", "0.05 mW", "1.1 ± 0.2 ms",
                       "52.1–82.1%", "10%–20%", "21 °C", "0.2 nm/cycle", "95% ± 1.2%", "−0.1‰", "8.1(2)%"):
            with self.subTest(amount=amount):
                text = f"模型A读数为{amount}。"
                reading, = readings(text)
                self.assertEqual(reading.text, amount)
                self.assertEqual(text[reading.start:reading.end], amount)
        self.assertFalse(check("准确率８２．１ ％。", "Accuracy 82.1%.")["issues"])
        self.assertFalse(check("Speed was 2.1 μm/h.", "Speed was 2.1 µm / h.", "2.1", "μm/h")["issues"])

    def test_never_accept_substrings_separate_units_or_changed_operators(self):
        for source in ("182.1%", "−82.1%", "≥82.1%", "82.1%–94%", "82.1 ± 1.2%", "82.1% ± 1.2%",
                       "82.1 wt%", "82.1‰", "82.1% w/v", "82.1 ms and 5%", "0.82 and 1%", "82.1%/day"):
            with self.subTest(source=source):
                result = check("Score 82.1%.", "Reading " + source + ".")
                self.assertIn("numeric_hint_not_in_evidence_quote", result["issues"])
        self.assertTrue(check("Power 3 mW.", "Power 3 MW.", "3", "mW")["issues"])
        self.assertTrue(check("Power 3 W.", "Power 3 mW.", "3", "W")["issues"])
        self.assertTrue(check("Time 3 s.", "Time 30 s.", "3", "s")["issues"])
        self.assertTrue(check("Time 3 s.", "Time 1e-3 s.", "3", "s")["issues"])
        self.assertTrue(check("Score 2.1%.", "Score 82.1%.", "2.1")["issues"])

    def test_owner_split_metric_group_and_condition_conflicts(self):
        for claim, source in (
            ("Model A 82.1%.", "Model B 82.1%."), ("模型A准确率82.1%。", "模型B准确率82.1%。"),
            ("A组准确率82.1%。", "B组准确率82.1%。"), ("Dataset X 82.1%.", "Dataset Y 82.1%."),
            ("Test accuracy 82.1%.", "Validation accuracy 82.1%."), ("精确率为82.1%。", "召回率为82.1%。"),
            ("Control group 82.1%.", "Treatment group 82.1%."), ("测试集准确率82.1%。", "训练集准确率82.1%。"),
        ):
            with self.subTest(claim=claim):
                self.assertIn("subject_or_condition_mismatch", check(claim, source)["issues"])
        self.assertTrue(check(TEXT, TEXT, subject="Model B")["issues"])
        self.assertTrue(check(TEXT, TEXT, time="50 ms")["issues"])
        self.assertFalse(check(TEXT, TEXT, subject="Model A", dataset="dataset D")["issues"])
        self.assertFalse(check("模型A准确率为82.1%。", TEXT)["issues"])

    def test_secondary_condition_cannot_be_borrowed_from_a_different_card(self):
        check_result = check_quantities("Model A accuracy 82.1% at 20 °C.", {"value": "82.1", "unit": "%"},
                                        [{"id": "a", "quote": TEXT}, {"id": "b", "quote": "Model B at 20 °C."}])
        self.assertIn("unlinked_condition", check_result["issues"])
        self.assertFalse(check("Model A accuracy 82.1% at 20 °C.", "Model A accuracy 82.1% at 20 ℃.")["issues"])

    def test_multiple_possible_owners_are_ambiguous_even_for_one_reading(self):
        for source in ("Model A and model B had accuracy 82.1%.", "Control group and treatment group 82.1%.",
                       "训练集和测试集的结果为 82.1%。", "模型A与模型B准确率为82.1%。"):
            with self.subTest(source=source):
                self.assertIn("ambiguous_attribution", check("Accuracy 82.1%.", source)["issues"])

    def test_attribution_cannot_cut_the_first_part_of_a_model_name(self):
        detail = check_quantities("Model A accuracy 82.1%.", {"value": "82.1", "unit": "%"},
                                  [{"id": "x", "quote": "82.1% for Model AA"}],
                                  {"evidence_id": "x", "subject": "Model A", "excerpt": "82.1% for Model A"})
        self.assertIn("invalid_attribution", detail["issues"])


class ReviewLinkTests(unittest.TestCase):
    def test_inconsistent_claim_context_or_card_holds_the_whole_record(self):
        for text, value, unit in ((TEXT, "92.1", "%"), (TEXT.replace("82", "92"), "82.1", "%"),
                                  (TEXT.replace("82", "92"), "92.1", "%"), (TEXT, "82.1", "ms"),
                                  ("Model A accuracy was not recorded.", "82.1", "%")):
            with self.subTest(text=text, value=value, unit=unit):
                rec, payload, bad = reviewed(text=text, value=value, unit=unit)
                bad.update(quantity_check={"issues": []}, claim_id="forged", evidence=[{"quote": text}])
                payload["decisions"][0]["claims"].append(
                    dict(kind="qualitative", text="The model was evaluated.", evidence_ids=bad["evidence_ids"]))
                rows = []
                self.assertEqual(apply_review_decisions([rec], TOPIC, payload=payload, checks=rows), [])
                self.assertEqual(rec.review_status, "blocked_quantity")
                self.assertTrue(rows[0]["issues"])
                self.assertEqual(rows[0]["原句"], TEXT)
                self.assertNotEqual(rows[0]["claim_id"], "forged")
                self.assertEqual([r["review_status"] for r in rows], ["blocked_quantity"] * 2)
                self.assertEqual(rec.review_notes, "Fixture reviewer: Synthetic software test")

    def test_specific_selection_required_for_multiple_arms_and_is_replayable(self):
        rec, payload, claim = reviewed(quote=TWO, text="Model A accuracy was 82.1%.")
        rows = []
        self.assertFalse(apply_review_decisions([rec], TOPIC, payload=payload, checks=rows))
        self.assertIn("ambiguous_attribution", rows[0]["issues"])
        claim["attribution"] = dict(evidence_id=rec.evidence[0]["id"], subject="Model A",
                                    excerpt="Model A accuracy was 82.1%")
        result, = apply_review_decisions([rec], TOPIC, payload=payload)
        checked, = result["claims"]
        match, = checked["quantity_check"]["matches"]
        self.assertEqual(TWO[match["start"]:match["end"]], "82.1%")
        self.assertEqual(match["evidence_id"], claim["evidence_ids"][0])
        for change in (dict(subject="Model B"), dict(evidence_id="unknown"), dict(excerpt="82.1%"),
                       dict(excerpt="Model A accuracy was 82"), dict(excerpt="Model B accuracy was 82.1%")):
            with self.subTest(change=change):
                claim["attribution"] = {**checked["attribution"], **change}
                self.assertFalse(apply_review_decisions([rec], TOPIC, payload=payload))
        claim["text"] = "Model A accuracy was 92.1%."
        claim["context"]["value"] = "92.1"
        claim["attribution"] = dict(evidence_id=rec.evidence[0]["id"], subject="Model A",
                                    excerpt="model B accuracy was 92.1%")
        self.assertFalse(apply_review_decisions([rec], TOPIC, payload=payload))

    def test_ids_are_stable_across_reordering_and_change_with_content(self):
        rec, payload, claim = reviewed()
        claims = payload["decisions"][0]["claims"]
        claims.append(dict(kind="qualitative", text="Model A was tested.", evidence_ids=claim["evidence_ids"]))

        def ids():
            (row,) = apply_review_decisions([rec], TOPIC, payload=payload)
            return [x["claim_id"] for x in row["claims"]]

        before = ids()
        claims.reverse()
        self.assertEqual(before, list(reversed(ids())))
        claim["context"]["limitations"] = "unverified external validity"
        self.assertNotEqual(before[0], ids()[1])
        claims.append(dict(claim))
        with self.assertRaisesRegex(ValueError, "重复"):
            ids()
        self.assertEqual(rec.review_status, "pending")

    def test_stale_material_takes_precedence_over_numeric_checks(self):
        rec, payload, _ = reviewed()
        rec.evidence[0]["quote"] = "A forged excerpt reporting exactly 82.1%."
        rows = []
        self.assertFalse(apply_review_decisions([rec], TOPIC, payload=payload, checks=rows))
        self.assertEqual(rec.review_status, "blocked_evidence")
        self.assertFalse(rows)

    def test_offline_review_outputs_are_consistent_and_keep_unresolved_claims_separate(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            record, payload, claim = reviewed()
            source, review = root / "records.json", root / "review.json"
            write_records_json(source, [record])

            def verify(row, _store):
                row.identity_status, row.verified_abstract = "verified", row.abstract
                return []

            for expected, number in ((0, "92.1"), (1, "82.1")):
                dest = root / str(expected)
                claim["text"] = TEXT.replace("82.1", number)
                review.write_text(json.dumps(payload), encoding="utf8")
                parser = build_parser()
                args = parser.parse_args([
                    "--from-json", str(source), "--review-decisions", str(review), "--keyword", "accuracy",
                    "--out-dir", str(dest), "--cache-dir", str(root / "cache"), "--pdf-dir", str(root / "pdfs"),
                    "--skip-pdf-extraction",
                ])
                _validate_args(parser, args)
                with patch("litsearch.cli.verify_record", side_effect=verify), \
                     patch("litsearch.net.HttpClient.get_json", side_effect=AssertionError("unexpected network")):
                    summary = run(args)
                self.assertEqual(summary["review_ready"], expected)
                data = json.loads((dest / "run_manifest.json").read_bytes())
                self.assertEqual(data["claim_checks"]["flagged_claims"], 1 - expected)
                path = dest / "review_claim_checks.csv"
                self.assertEqual(data["claim_checks"]["sha256"], hashlib.sha256(path.read_bytes()).hexdigest())
                self.assertIn(path.name, (dest / "review_overview.html").read_text("utf8"))
                with path.open(encoding="utf-8-sig", newline="") as handle:
                    row, = csv.DictReader(handle)
                self.assertEqual(row["evidence_id"], claim["evidence_ids"][0])
                self.assertEqual(row["原句"], TEXT)
                ready = json.loads((dest / "review_ready.json").read_bytes())
                self.assertEqual(len(ready), expected)
                self.assertEqual(bool((dest / "review_references.ris").read_bytes()), bool(expected))
                self.assertEqual(row["claim_id"] in (dest / "review_materials.md").read_text("utf8"), bool(expected))
                if expected:
                    self.assertEqual(ready[0]["claims"][0]["claim_id"], row["claim_id"])
                else:
                    self.assertIn("recheck_quantity", data["review_queue"]["by_action"])
                    self.assertEqual(data["status"], "completed_with_warnings")
                    self.assertIn("context_value_or_unit_not_in_claim", row["issues"])
