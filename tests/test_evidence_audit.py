import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from litsearch import evidence_audit
from litsearch.evidence_audit import gate, main, verify_round


CARD = {
    "id": "E01", "doi": "10.0000/synthetic", "url": "https://example.org/source",
    "level": "primary_full_text", "check": "matched",
    "locator": "Results, paragraph 2", "note": "Synthetic measured difference",
    "kind": "quantitative", "metric": "temperature difference", "value": 0,
    "unit": "K", "conditions": "Synthetic treatment at one hour", "baseline": "untreated control",
}


def write_json(path: Path, data: dict) -> None:
    path.write_text(json.dumps(data), encoding="utf-8")


def make_version(directory: Path, *, alternate_names: bool = False) -> dict:
    directory.mkdir(exist_ok=True)
    evidence = directory / "evidence.json"
    write_json(evidence, {"evidence": [CARD]})
    hashes = {}
    for name in ("baseline", "revised"):
        draft = directory / f"{name}.md"
        draft.write_text(f"{name} [E01]\n", encoding="utf-8")
        result = gate(evidence, draft)
        hashes.update(evidence=result["evidence_sha256"], **{name: result["draft_sha256"]})
        filename = f"gate-{name}.json" if alternate_names else f"{name}-gate.json"
        write_json(directory / filename, result)
    return hashes


class EvidenceAuditTests(unittest.TestCase):
    def test_explicit_groups_check_each_card_once_even_when_mixed_with_single_ids(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            evidence, draft = root / "evidence.json", root / "draft.md"
            cards = [CARD, {**CARD, "id": "E02"}, {**CARD, "id": "E03"}]
            write_json(evidence, {"evidence": cards})
            for sep in (", ", "，", "、", ";", "；\r\n"):
                with self.subTest(sep=sep):
                    draft.write_text(f"One [E01]. Two [ E02{sep}E03{sep}E02 ].", encoding="utf-8")
                    report = gate(evidence, draft)
                    self.assertEqual((report["status"], report["linked_evidence"]), ("structural_pass", 3))
            draft.write_text("[label](file) [E01 result] [E01] [E02, E03] [E02，E99]", encoding="utf-8")
            write_json(evidence, {"evidence": [CARD, {**cards[1], "method": "ocr"}, {**cards[2], "unit": ""}]})
            report = gate(evidence, draft)
            self.assertEqual(report["status"], "fail")
            self.assertEqual(report["linked_evidence"], 4)
            self.assertEqual(report["issues"], ["E02: extraction requires a recorded visual check",
                                                "E03: missing unit", "E99: missing evidence"])
            draft.write_text("[ E01, E01 ]", encoding="utf-8")
            self.assertEqual(gate(evidence, draft)["linked_evidence"], 1)

    def test_malformed_lists_never_hide_behind_a_valid_single_reference(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            evidence, draft = root / "evidence.json", root / "draft.md"
            write_json(evidence, {"evidence": [CARD]})
            for marker in ("[E01-E03]", "[E01 – E02]", "[E01,]", "[, E01]", "[E01,,E02]",
                           "[E01, broken]", "[E01 E02]", "[E01, [E02]]", "[E01,\n\nE02]", "[E01, E02"):
                with self.subTest(marker=marker):
                    draft.write_text("Earlier [E01].\nLater " + marker, encoding="utf-8")
                    with self.assertRaisesRegex(ValueError, "explicitly on line 2"):
                        gate(evidence, draft)
            draft.write_text("Label [E01 result](file) [examples] [E01] [ E99 ]", encoding="utf-8")
            self.assertEqual(gate(evidence, draft)["issues"], ["E99: missing evidence"])

    def test_revision_cannot_reuse_an_unchecked_card_or_another_version(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            hashes = make_version(root)
            (root / "review.md").write_text("PASS", encoding="utf-8")
            evidence = root / "evidence.json"
            write_json(evidence, {"evidence": [CARD, {**CARD, "id": "E02", "method": "figure_readout"}]})
            (root / "revised.md").write_text("Later [E01, E02]", encoding="utf-8")
            for role in ("baseline", "revised"):
                outcome = gate(evidence, root / (role + ".md"))
                hashes.update(evidence=outcome["evidence_sha256"], **{role: outcome["draft_sha256"]})
                write_json(root / (role + "-gate.json"), outcome)
            write_json(root / "run.json", {
                "stage": "validated", "independent_review": "review.md", "sha256": hashes,
            })
            self.assertIn("Recomputed gate failed: revised.md", verify_round(root)["issues"])

    def test_gate_accepts_a_numeric_zero_and_reports_missing_evidence(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            evidence, draft = root / "evidence.json", root / "draft.md"
            draft.write_text("Synthetic result [E01]", encoding="utf-8")
            write_json(evidence, {"evidence": [CARD]})
            self.assertEqual(gate(evidence, draft)["status"], "structural_pass")
            draft.write_text("Synthetic claims [E01] [E02] [E99]", encoding="utf-8")
            write_json(evidence, {"evidence": [
                {**CARD, "level": "abstract"},
                {**CARD, "id": "E02", "unit": "", "method": "ocr"},
            ]})
            result = gate(evidence, draft)
            self.assertEqual(result["status"], "fail")
            self.assertTrue(any("primary full-text" in issue for issue in result["issues"]))
            self.assertTrue(any("visual check" in issue for issue in result["issues"]))
            self.assertIn("E02: missing unit", result["issues"])
            self.assertIn("E99: missing evidence", result["issues"])

    def test_verify_cli_uses_opening_verdict_and_leaves_files_untouched(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            review = root / "review.md"
            review.write_text("# Review\n\n**PASS.**\n", encoding="utf-8")
            write_json(root / "run.json", {
                "stage": "validated", "independent_review": review.name, "sha256": make_version(root),
            })
            before = {path.name: path.read_bytes() for path in root.iterdir()}
            with redirect_stdout(io.StringIO()) as stdout:
                self.assertEqual(main(["verify-round", "--round-dir", str(root)]), 0)
            self.assertEqual(json.loads(stdout.getvalue())["status"], "verified")
            self.assertEqual(before, {path.name: path.read_bytes() for path in root.iterdir()})
            review.write_text("# Review\n\n**REWORK.**\n\nMentions PASS later.\n", encoding="utf-8")
            self.assertIn("Opening verdict", verify_round(root)["issues"][0])

    def test_gate_rejects_false_visual_checks_and_nonfinite_numbers(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            evidence, draft = root / "evidence.json", root / "draft.md"
            draft.write_text("Synthetic claim [E01]", encoding="utf-8")
            for visual_check in (False, "false", "  ", "pending"):
                with self.subTest(visual_check=visual_check):
                    write_json(evidence, {"evidence": [{**CARD, "method": "ocr", "visual_check": visual_check}]})
                    self.assertEqual(gate(evidence, draft)["status"], "fail")
            for visual_check in (True, "Matched the digit against the figure"):
                with self.subTest(visual_check=visual_check):
                    write_json(evidence, {"evidence": [{**CARD, "method": "ocr", "visual_check": visual_check}]})
                    self.assertEqual(gate(evidence, draft)["status"], "structural_pass")
            for value in (float("nan"), float("inf")):
                with self.subTest(value=value):
                    write_json(evidence, {"evidence": [{**CARD, "value": value}]})
                    self.assertIn("E01: missing value", gate(evidence, draft)["issues"])

    def test_verify_rechecks_both_versions_and_confines_correction_paths(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            fixed = root / "correction"
            hashes = make_version(root, alternate_names=True)
            fixed_hashes = make_version(fixed)
            (root / "independent-review.md").write_text("REWORK", encoding="utf-8")
            (fixed / "review.md").write_text("PASS", encoding="utf-8")
            run = {
                "stage": "validated", "independent_review": "correction/review.md", "sha256": hashes,
                "correction": {"status": "passed", "sha256": fixed_hashes, "path": "correction"},
            }
            write_json(root / "run.json", run)
            with patch.object(evidence_audit, "_evidence_index", wraps=evidence_audit._evidence_index) as decode:
                self.assertEqual(verify_round(root)["status"], "verified")
                self.assertEqual(decode.call_count, 2)
            run["correction"]["path"] = "../elsewhere"
            write_json(root / "run.json", run)
            self.assertIn("stay within", verify_round(root)["issues"][0])
            run["correction"]["path"] = "correction"
            write_json(root / "run.json", run)
            (fixed / "revised.md").write_text("Modified draft [E01]", encoding="utf-8")
            self.assertIn("SHA256 mismatch", verify_round(root)["issues"][0])

    def test_round_still_checks_evidence_bytes_between_drafts(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            write_json(root / "run.json", {
                "stage": "validated", "independent_review": "review.md", "sha256": make_version(root),
            })
            (root / "review.md").write_text("PASS", encoding="utf-8")
            original = Path.read_bytes
            card = root / "evidence.json"
            before = card.read_bytes()

            def read_then_change(path):
                raw = original(path)
                if path.name == "baseline.md":
                    card.write_bytes(before.replace(b"Results", b"Methods"))
                return raw

            with patch.object(Path, "read_bytes", read_then_change):
                self.assertIn("SHA256 mismatch", verify_round(root)["issues"][0])

    def test_verify_rejects_missing_conflicting_receipts_and_pdf_markers(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            write_json(root / "run.json", {
                "stage": "validated", "independent_review": "review.md", "sha256": make_version(root),
            })
            (root / "review.md").write_text("PASS", encoding="utf-8")
            duplicate = root / "gate-baseline.json"
            write_json(duplicate, {})
            self.assertIn("conflict", verify_round(root)["issues"][0])
            duplicate.unlink()
            gate_path = root / "baseline-gate.json"
            saved = gate_path.read_bytes()
            gate_path.unlink()
            self.assertIn("Missing gate", verify_round(root)["issues"][0])
            gate_path.write_bytes(saved)
            (root / "synthetic-marker.PDF").touch()
            self.assertIn("PDF files", verify_round(root)["issues"][0])


if __name__ == "__main__":
    unittest.main()
