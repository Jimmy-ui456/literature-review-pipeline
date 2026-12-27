import hashlib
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
    def test_shared_locators_preserve_complete_cards_and_only_index_exact_cross_card_matches(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            evidence, draft = root / "evidence.json", root / "draft.md"
            common = {**CARD, "source_sha256": "ab" * 32}
            first = "表 3 | p.1 | 表 3 | p.2"
            cards = [{**common, "locator": first},
                     {**common, "id": "E02", "source_sha256": "AB" * 32, "locator": "p.2 | 表 3", "value": 2},
                     {**common, "id": "E03", "locator": "表 3 "},
                     {**common, "id": "E04", "locator": "表 3", "url": common["url"] + "?other"},
                     {**common, "id": "E05", "locator": "表 3", "doi": "10.0000/other"},
                     {**common, "id": "E06", "locator": "表 3", "source_sha256": "1" * 64},
                     {**CARD, "id": "E07", "locator": "表 3"},
                     {**common, "id": "E08", "locator": "p.1 | p.1"},
                     {**common, "id": "E09", "locator": "p.2"}]
            write_json(evidence, {"evidence": cards})
            draft.write_bytes(b"[E02, E01] [E02]\r[E03, E04, E05, E06, E07]")
            ordinary = evidence_audit.review_map(evidence, draft, columns=True)
            baseline = root / "baseline.md"
            baseline.write_text("[E08, E01] [E07]", encoding="utf-8")
            args = ["review-pair", "--evidence", str(evidence), "--baseline", str(baseline),
                    "--draft", str(draft), "--columns", "--locator-separator", " | "]
            with redirect_stdout(io.StringIO()) as out:
                self.assertEqual(main(args), 0)
            report = json.loads(out.getvalue())
            for key in ("status", "gate", "science_approval"):
                self.assertEqual(report[key], ordinary[key])
            self.assertEqual(report["baseline_gate"], gate(evidence, baseline))
            self.assertEqual(report["baseline_columns"], {"E08": {"1": [2]}, "E01": {"1": [7]}, "E07": {"1": [13]}})
            self.assertEqual(report["draft_columns"]["E07"], {"2": [22]})
            self.assertEqual([c["id"] for c in report["unbound"]], ["E07"])
            self.assertEqual(report["unbound"][0]["reason"], "missing_source_sha256")
            self.assertEqual(report["locator_separator"], " | ")
            self.assertEqual(len(report["sources"]), 4)
            source, *others = report["sources"]
            self.assertEqual(source["url"], common["url"])
            self.assertEqual(source["source_sha256"], common["source_sha256"])
            self.assertEqual(list(source["card_locators"]), ["E02", "E01", "E03", "E08"])
            self.assertEqual(source["card_locators"]["E01"], first)
            self.assertEqual(report["draft_columns"]["E02"], {"1": [2, 13]})
            self.assertNotIn("E08", report["draft_columns"])
            self.assertNotIn("E09", report["draft_columns"])
            self.assertEqual(source["shared"], [
                {"locators": ["p.2", "表 3"], "cards": ["E02", "E01"]},
                {"locators": ["p.1"], "cards": ["E01", "E08"]},
            ])
            self.assertTrue(all(group["shared"] == [] for group in others))

    def test_whole_locator_matches_never_infer_a_delimiter_or_hide_a_failed_gate(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            evidence, draft = root / "evidence.json", root / "draft.md"
            card = {**CARD, "source_sha256": "b" * 64, "locator": "A; B; B"}
            write_json(evidence, {"evidence": [card, {**card, "id": "E02"}, {**card, "id": "E03", "locator": "B"}]})
            draft.write_bytes(b"[E01][E02][E03][E01]")
            baseline = root / "baseline.md"
            baseline.write_bytes(b"[E01][E01]")
            args = ["review-pair", "--evidence", str(evidence), "--baseline", str(baseline), "--draft", str(draft)]
            with redirect_stdout(io.StringIO()) as out:
                self.assertEqual(main(args), 0)
            report = json.loads(out.getvalue())
            self.assertIsNone(report["locator_separator"])
            self.assertEqual(report["draft_lines"]["E01"], {"1": 2})
            self.assertEqual(report["baseline_lines"], {"E01": {"1": 2}})
            self.assertEqual(report["sources"][0]["shared"], [
                {"locators": [card["locator"]], "cards": ["E01", "E02"]},
            ])
            draft.write_bytes(b"[E01][E02][E04]")
            with redirect_stdout(io.StringIO()) as out:
                self.assertEqual(main(args), 2)
            failed = json.loads(out.getvalue())
            self.assertEqual(failed["gate"], gate(evidence, draft))
            self.assertEqual(failed["baseline_gate"], gate(evidence, baseline))
            self.assertEqual(failed["draft_lines"]["E04"], {"1": 1})
            self.assertNotIn("sources", failed)
            draft.write_bytes(b"[E02-E03] [E02]")
            with self.assertRaisesRegex(ValueError, "--draft"):
                evidence_audit.review_pair(evidence, baseline, draft)
            with self.assertRaisesRegex(ValueError, "--baseline"):
                evidence_audit.review_pair(evidence, draft, baseline)

    def test_pair_rejects_an_invalid_baseline_and_checks_shared_cards_in_both_gates(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            evidence, baseline, draft = root / "cards.json", root / "a.md", root / "b.md"
            write_json(evidence, {"evidence": [{**CARD, "method": "ocr"}, {**CARD, "id": "E02"}]})
            baseline.write_bytes(b"[E01]")
            for text in (b"[E02]", b"[E02, E01]"):
                draft.write_bytes(text)
                opened = []
                read = Path.read_bytes

                def record(path):
                    opened.append(path)
                    return read(path)

                with patch.object(Path, "read_bytes", record):
                    report = evidence_audit.review_pair(evidence, baseline, draft)
                self.assertEqual(opened, [evidence, baseline, draft])
                self.assertEqual(report["baseline_gate"], gate(evidence, baseline))
                self.assertEqual(report["gate"], gate(evidence, draft))
                self.assertEqual(report["status"], "fail")
                self.assertEqual(report["science_approval"], "none")
                self.assertNotIn("sources", report)

    def test_pair_binds_both_reports_to_the_single_read_even_if_the_path_is_replaced(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            evidence, baseline, draft = root / "cards.json", root / "a.md", root / "b.md"
            write_json(evidence, {"evidence": [CARD, {**CARD, "id": "E02", "source_sha256": "invalid"}]})
            baseline.write_bytes(b"[E01]")
            draft.write_bytes(b"[E02]")
            expected = [gate(evidence, path) for path in (baseline, draft)]
            read = Path.read_bytes

            def replace(path):
                if path == baseline:
                    write_json(evidence, {"evidence": [{**CARD, "id": "E02", "check": "unchecked"}]})
                return read(path)

            with patch.object(Path, "read_bytes", replace):
                report = evidence_audit.review_pair(evidence, baseline, draft)
            self.assertEqual([report["baseline_gate"], report["gate"]], expected)
            self.assertEqual([card["id"] for card in report["unbound"]], ["E02", "E01"])
            self.assertEqual(report["unbound"][0]["reason"], "invalid_source_sha256")
            self.assertEqual(report["sources"], [])
            self.assertEqual(report["science_approval"], "none")
            self.assertNotEqual(report["gate"]["evidence_sha256"], gate(evidence, draft)["evidence_sha256"])

    def test_pair_does_not_truncate_ambiguous_or_excessive_splits(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            evidence, draft = root / "cards.json", root / "b.md"
            draft.write_bytes(b"[E01][E02]")
            card = {**CARD, "source_sha256": "a" * 64}
            for locator, separator, message in (("a", "", "non-empty"), ("x| |y", "|", "E01: empty"),
                                                ("a|" * 64 + "b", "|", "E01: more than 64")):
                write_json(evidence, {"evidence": [{**card, "locator": locator}, {**card, "id": "E02"}]})
                with self.assertRaisesRegex(ValueError, message):
                    evidence_audit.review_pair(evidence, draft, draft, locator_separator=separator)
                whole = evidence_audit.review_pair(evidence, draft, draft)
                self.assertEqual(whole["sources"][0]["card_locators"]["E01"], locator)

    def test_review_map_preserves_every_use_and_does_not_merge_versions_or_readings(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            evidence, draft = root / "evidence.json", root / "draft.md"
            first = {**CARD, "source_sha256": "ab" * 32, "locator": "Fig. 3; body/sec[2]/p[4] and Table 2"}
            cards = [first, {**first, "id": "E02", "source_sha256": "AB" * 32, "metric": "peak",
                             "url": "https://example.org/other-path"},
                     {**first, "id": "E03", "source_sha256": "2" * 64},
                     {**first, "id": "E04", "doi": "10.0000/another"}, {**first, "id": "E05"}]
            write_json(evidence, {"evidence": cards})
            draft.write_bytes(b"\xef\xbb\xbf# Title\r\n[E02, E01] [E02]\r\n[E03;\n E01]\r[E04]")
            expected = gate(evidence, draft)
            opened = []
            read = Path.read_bytes

            def reading(path):
                opened.append(path)
                return read(path)

            with patch.object(Path, "read_bytes", reading):
                result = evidence_audit.review_map(evidence, draft)
            self.assertCountEqual(opened, [evidence, draft])
            self.assertEqual(result["gate"], expected)
            self.assertEqual(result["status"], "pending_review")
            self.assertEqual(result["science_approval"], "none")
            self.assertEqual(result["unbound"], [])
            groups = result["sources"]
            self.assertEqual([[c["id"] for c in g["cards"]] for g in groups], [["E02", "E01"], ["E03"], ["E04"]])
            self.assertEqual(groups[0]["source_sha256"], first["source_sha256"])
            self.assertEqual(groups[0]["cards"][0]["url"], cards[1]["url"])
            self.assertEqual(groups[0]["cards"][0]["locator"], first["locator"])
            self.assertEqual([c["draft_lines"] for g in groups for c in g["cards"]],
                             [{"2": 2}, {"2": 1, "4": 1}, {"3": 1}, {"5": 1}])

    def test_review_map_keeps_unversioned_cards_separate_and_exposes_failed_positions(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            evidence, draft = root / "evidence.json", root / "draft.md"
            write_json(evidence, {"evidence": [CARD, {**CARD, "id": "E02"},
                                                {**CARD, "id": "E03", "source_sha256": "invalid"}]})
            args = ["review-map", "--evidence", str(evidence), "--draft", str(draft)]
            draft.write_text("Claim [E01、E02、E03]", encoding="utf-8")
            with redirect_stdout(io.StringIO()) as out:
                self.assertEqual(main(args), 0)
            report = json.loads(out.getvalue())
            self.assertEqual(report["sources"], [])
            self.assertEqual([entry["id"] for entry in report["unbound"]], ["E01", "E02", "E03"])
            self.assertEqual([entry["reason"] for entry in report["unbound"]],
                             ["missing_source_sha256", "missing_source_sha256", "invalid_source_sha256"])
            draft.write_text("[E01]\nQuestion [E99, E01]", encoding="utf-8")
            with redirect_stdout(io.StringIO()) as out:
                self.assertEqual(main(args), 2)
            failed = json.loads(out.getvalue())
            self.assertEqual(failed["status"], "fail")
            self.assertEqual(failed["gate"], gate(evidence, draft))
            self.assertEqual(failed["draft_lines"], {"E01": {"1": 1, "2": 1}, "E99": {"2": 1}})
            self.assertNotIn("sources", failed)

    def test_review_map_keeps_unicode_locators_and_counts_repeated_uses_on_a_long_line(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            evidence, draft = root / "evidence.json", root / "draft.md"
            locator = "第 3 页，表 1 与图 2 的注释"
            write_json(evidence, {"evidence": [{**CARD, "locator": locator}]})
            draft.write_text("\n" + "[E01] " * 2400, encoding="utf-8")
            with io.TextIOWrapper(io.BytesIO(), encoding="ascii") as out, redirect_stdout(out):
                self.assertEqual(main(["review-map", "--draft", str(draft), "--evidence", str(evidence)]), 0)
                out.flush()
                row = json.loads(out.buffer.getvalue())["unbound"][0]
            self.assertEqual(row["locator"], locator)
            self.assertEqual(row["draft_lines"], {"2": 2400})
            with io.TextIOWrapper(io.BytesIO(), encoding="ascii") as out, redirect_stdout(out):
                args = ["review-map", "--draft", str(draft), "--evidence", str(evidence), "--columns"]
                self.assertEqual(main(args), 0)
                out.flush()
                entry = json.loads(out.buffer.getvalue())["unbound"][0]
            self.assertEqual(entry["locator"], locator)
            self.assertEqual(entry["draft_columns"], {"2": list(range(2, 14402, 6))})

    def test_columns_point_to_each_identifier_in_raw_unicode_text(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            evidence, draft = root / "evidence.json", root / "draft.md"
            first = {**CARD, "source_sha256": "ab" * 32}
            write_json(evidence, {"evidence": [first, {**CARD, "id": "E02"}]})
            text = "中😀\t[E01，E02] [E01]\r\ne\u0301[E01;\r E02]\n[E01]"
            draft.write_bytes(text.encode("utf-8-sig"))
            original = evidence_audit.review_map(evidence, draft)
            result = evidence_audit.review_map(evidence, draft, columns=True)
            self.assertEqual(result["gate"], original["gate"])
            self.assertEqual(result["science_approval"], "none")
            bound, = result["sources"][0]["cards"]
            other, = result["unbound"]
            self.assertEqual(bound["draft_columns"], {"1": [5, 15], "2": [4], "4": [2]})
            self.assertEqual(other["draft_columns"], {"1": [9], "3": [2]})
            self.assertNotIn("draft_lines", bound)
            self.assertEqual(original["sources"][0]["cards"][0]["draft_lines"], {"1": 2, "2": 1, "4": 1})

    def test_column_mode_reports_missing_card_positions_without_authorizing_a_group(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            evidence, draft = root / "evidence.json", root / "draft.md"
            write_json(evidence, {"evidence": [CARD]})
            draft.write_bytes(b"[E01 hint](link) [E01, E99]\r[E99]")
            with redirect_stdout(io.StringIO()) as out:
                code = main(["review-map", "--draft", str(draft), "--evidence", str(evidence), "--columns"])
            self.assertEqual(code, 2)
            result = json.loads(out.getvalue())
            self.assertEqual(result["draft_columns"], {"E01": {"1": [19]}, "E99": {"1": [24], "2": [2]}})
            self.assertEqual(result["gate"], gate(evidence, draft))
            self.assertNotIn("sources", result)

    def test_invalid_evidence_prevents_reading_a_large_draft_for_the_map(self):
        with tempfile.TemporaryDirectory() as temporary:
            evidence = Path(temporary) / "evidence.json"
            write_json(evidence, {"evidence": [CARD, CARD]})
            for columns in (False, True):
                with self.assertRaisesRegex(ValueError, "duplicate evidence ID"):
                    evidence_audit.review_map(evidence, evidence.with_name("absent.md"), columns=columns)

    def test_explicit_groups_check_each_card_once_even_when_mixed_with_single_ids(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            evidence, draft = root / "evidence.json", root / "draft.md"
            cards = [CARD, {**CARD, "id": "E02"}, {**CARD, "id": "E03"}]
            write_json(evidence, {"evidence": cards})
            for sep in (", ", "，", "、", ";", "；\r\n"):
                with self.subTest(sep=sep):
                    # Keep the intended single CRLF even on Windows, where text mode adds another CR.
                    draft.write_bytes(f"One [E01]. Two [ E02{sep}E03{sep}E02 ].".encode())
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

    def test_an_explicit_range_cannot_hide_behind_a_valid_card(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            evidence, draft = root / "evidence.json", root / "draft.md"
            write_json(evidence, {"evidence": [CARD]})
            for marker in ("[E02..E03]", "[E02 ... E04]", "[E02…E03]", "[E02……E03]", "[E02 to E03]",
                           "[ E2 TO\r\nE120 ](file)", "[E02至E03]", "[E02 到 E03]", "[E02~E03]",
                           "[E02～E03]", "[E02〜E03]", "[E02−E03]", "[E02‑E03]", "[E02－E03]",
                           "[E02‥E03]", "[E02toE03]", "[E02 to E03, E04]", "[E04, E02 to E03]",
                           "[E02..E03、E04 至 E06；E08]", "[E02 to E03,]", "[E02 to E03, E04,]",
                           "[E02到E03,,E04]", "[E02..E03/E04]", "[E02～E03、E04 E05]", "[E02…E03, E04/E05]"):
                with self.subTest(marker=marker):
                    draft.write_bytes(("[E01]\r\nLater " + marker).encode())
                    with self.assertRaisesRegex(ValueError, "explicitly on line 2,"):
                        gate(evidence, draft)

            draft.write_bytes(b"[E01]\r[E02 to E03 title](file) [E04..csv] [E05 to study] [E06 to E07x] "
                              b"[E02 to E03, see appendix](link) [E02..E04, E05 index] "
                              b"[E02 to E03, 2026] [E02 to E03E04]\r[E08]")
            report = evidence_audit.review_map(evidence, draft, columns=True)
            self.assertEqual(report["draft_columns"], {"E01": {"1": [2]}, "E08": {"3": [2]}})
            self.assertEqual(report["gate"]["issues"], ["E08: missing evidence"])

    def test_raw_line_endings_agree_on_group_boundaries_and_error_locations(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            evidence, draft = root / "evidence.json", root / "draft.md"
            write_json(evidence, {"evidence": [CARD, {**CARD, "id": "E02"}]})
            prefix = b"\xef\xbb\xbf[E01]\r\nx\ry\n[E01,"
            for br in (b"\r", b"\r\n", b"\n"):
                with self.subTest(line_break=br):
                    raw = prefix + br + b"  E02]"
                    draft.write_bytes(raw)
                    report = evidence_audit.review_map(evidence, draft)
                    self.assertEqual(report["gate"]["draft_sha256"], hashlib.sha256(raw).hexdigest())
                    self.assertEqual([c["draft_lines"] for c in report["unbound"]], [{"1": 1, "4": 1}, {"5": 1}])
            for gap in (b"\n\r", b"\r\r", b"\r\n\r", b"\r\r\n", b"\r \n", b"\n\n", b"\r\n\t\r\n"):
                with self.subTest(gap=gap):
                    draft.write_bytes(prefix + gap + b"E02]")
                    with self.assertRaisesRegex(ValueError, "explicitly on line 4,"):
                        gate(evidence, draft)
            draft.write_bytes(b"[E01]\r[E01-E02]")
            with self.assertRaisesRegex(ValueError, "explicitly on line 2,"):
                gate(evidence, draft)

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

    def test_recorded_review_hash_checks_exact_bytes_and_legacy_role(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            review = root / "independent-review.md"
            original = b"\xef\xbb\xbf# Review\r\n\r\nPASS. Draft A.\r\n"
            digest = hashlib.sha256(original).hexdigest()
            run = {"stage": "validated", "independent_review": review.name, "sha256": make_version(root)}
            review.write_bytes(original)
            write_json(root / "run.json", run)
            self.assertEqual(verify_round(root)["review_checks"], {review.name: "verdict_only"})
            for name in (review.name, "./" + review.name, "source_review"):
                with self.subTest(name=name):
                    write_json(root / "run.json", {**run, "additional": {name: digest.upper()}})
                    review.write_bytes(original)
                    result = verify_round(root)
                    self.assertEqual(result["review_checks"], {review.name: "sha256_and_verdict"})
                    review.write_bytes(original.replace(b"Draft A", b"Draft B"))
                    self.assertIn("SHA256 mismatch", verify_round(root)["issues"][0])
            review.write_bytes(original)
            for extra in ([], {review.name: None}, {review.name + " ": digest},
                          {review.name: digest, "./" + review.name: digest},
                          {review.name: digest, "source_review": "0" * 64}):
                write_json(root / "run.json", {**run, "additional": extra})
                self.assertEqual(verify_round(root)["status"], "fail")

    def test_original_and_corrected_verdict_use_their_own_bytes(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            fixed = root / "correction"
            old, current = make_version(root), make_version(fixed)
            name = "independent-review.md"
            initial, final = root / name, fixed / name
            initial.write_bytes(b"REWORK. Initial review")
            final.write_bytes(b"PASS. Revised review")
            run = {
                "stage": "validated", "independent_review": "correction/" + name, "sha256": old,
                "correction": {"status": "passed", "sha256": current},
                "additional": {name: hashlib.sha256(initial.read_bytes()).hexdigest(),
                               "source_review": hashlib.sha256(final.read_bytes()).hexdigest()},
            }
            write_json(root / "run.json", run)
            self.assertEqual(verify_round(root)["review_checks"], {
                name: "sha256_and_verdict", "correction/" + name: "sha256_and_verdict",
            })
            run["additional"]["correction/" + name] = run["additional"].pop("source_review")
            write_json(root / "run.json", run)
            self.assertEqual(verify_round(root)["status"], "verified")
            for path in (initial, final):
                original = path.read_bytes()
                path.write_bytes(original.replace(b"review", b"report"))
                self.assertIn("SHA256 mismatch", verify_round(root)["issues"][0])
                path.write_bytes(original)

    def test_round_rejects_duplicate_json_fields_and_noninteger_link_counts(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            review = root / "review.md"
            review.write_text("PASS", encoding="utf-8")
            run = root / "run.json"
            write_json(run, {"stage": "validated", "independent_review": review.name, "sha256": make_version(root)})
            gate_file = root / "baseline-gate.json"
            for path, duplicate in ((run, '"stage":"rejected"'), (gate_file, '"linked_evidence":0')):
                saved = path.read_bytes()
                path.write_bytes(b"{" + duplicate.encode() + b"," + saved[1:])
                self.assertEqual(verify_round(root)["status"], "fail")
                path.write_bytes(saved)
            saved = json.loads(gate_file.read_bytes())
            for value in (True, 1.0):
                write_json(gate_file, {**saved, "linked_evidence": value})
                self.assertIn("Gate receipt mismatch", verify_round(root)["issues"][0])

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

    def test_repeated_evidence_fields_cannot_replace_earlier_values(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            evidence, draft = root / "evidence.json", root / "baseline.md"
            hashes = make_version(root)
            saved = evidence.read_text(encoding="utf-8")
            for raw in ('{"evidence": [], ' + saved[1:],
                        saved.replace('"value": 0', '"value": 1, "val\\u0075e": 0'),
                        saved.replace('"check":', '"check": "failed", "check":'),
                        saved.replace('"id":', '"private_key": 1, "private_key": 2, "id":')):
                self.assertNotEqual(saved, raw)
                evidence.write_text(raw, encoding="utf-8-sig")
                with self.assertRaisesRegex(ValueError, "duplicate JSON key") as failure:
                    gate(evidence, draft)
                self.assertNotIn("private_key", str(failure.exception))
            hashes["evidence"] = hashlib.sha256(evidence.read_bytes()).hexdigest()
            (root / "review.md").write_bytes(b"PASS")
            write_json(root / "run.json", {"stage": "validated", "independent_review": "review.md", "sha256": hashes})
            self.assertIn("duplicate JSON key", verify_round(root)["issues"][0])

    def test_known_tags_keep_their_checks_despite_case_or_padding(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            evidence, draft = root / "evidence.json", root / "draft.md"
            draft.write_text("Claim [E01]", encoding="utf-8")
            for field in ("metric", "value", "unit", "conditions", "baseline"):
                write_json(evidence, {"evidence": [{**CARD, "kind": "  QuAntitative\t", field: None}]})
                self.assertIn(f"E01: missing {field}", gate(evidence, draft)["issues"])
            for method in ("OCR", " image_Table ", "FIGURE_READOUT\n"):
                for checked in (False, "Not   checked", " Not\tChecked ", "PENDING", True, "Reviewed cell 3"):
                    write_json(evidence, {"evidence": [{**CARD, "method": method, "visual_check": checked}]})
                    wanted = "structural_pass" if checked in (True, "Reviewed cell 3") else "fail"
                    self.assertEqual(gate(evidence, draft)["status"], wanted)

    def test_repeated_source_does_not_skip_another_cards_checks(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            evidence, draft = root / "evidence.json", root / "draft.md"
            draft.write_text("[E01, E02, E03, E04, E05]", encoding="utf-8")
            write_json(evidence, {"evidence": [
                CARD, {**CARD, "id": "E02", "unit": "", "method": "OCR", "visual_check": False},
                {**CARD, "id": "E03", "doi": ""}, {**CARD, "id": "E04", "doi": ""},
                {**CARD, "id": "E05", "url": "http://example.org/source"},
            ]})
            self.assertEqual(gate(evidence, draft)["issues"], [
                "E02: missing unit", "E02: extraction requires a recorded visual check",
                "E03: missing DOI or HTTPS source", "E04: missing DOI or HTTPS source",
                "E05: missing DOI or HTTPS source",
            ])

    def test_reader_copy_matches_only_explicit_bytes_not_the_revised_draft(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / "archive"
            copy = Path(temporary) / "copy.md"
            body = b"\xef\xbb\xbf# Report\r\n" + b"source " * 5000 + b"81%\r\n"
            digest = hashlib.sha256(body).hexdigest()
            run = {"stage": "validated", "independent_review": "verdict.md", "sha256": make_version(root),
                   "additional": {"review.md": digest.upper(), "other.md": "irrelevant"}}
            (root / "verdict.md").write_bytes(b"PASS")
            write_json(root / "run.json", run)
            # The caller may have the only surviving copy outside the archive.
            self.assertEqual(verify_round(root)["reader_copy"], "not_checked")
            copy.write_bytes(body)
            report = verify_round(root, reader_copy=copy)
            self.assertEqual(report["reader_copy"], "sha256_matched")
            self.assertEqual(report["review_checks"], {"verdict.md": "verdict_only"})
            for other in (body.replace(b"81%", b"18%"), body[3:], body[:-1], body + b" ",
                          (root / "revised.md").read_bytes()):
                copy.write_bytes(other)
                result = verify_round(root, reader_copy=copy)
                self.assertEqual(result["status"], "fail")
                self.assertIn("review.md", result["issues"][0])
            for bad in (root / "missing.md", root):
                self.assertEqual(verify_round(root, reader_copy=bad)["status"], "fail")
            copy.write_bytes(body)
            for announced in (len(body) - 1, len(body) + 1):
                with patch.object(evidence_audit.os, "fstat") as stat:
                    stat.return_value.st_size = announced
                    with self.assertRaisesRegex(ValueError, "review.md"):
                        evidence_audit._check_reader_copy(copy, digest)
            for extra in ({}, {"review.md": None}, {"review.md": "bad"}, {"./review.md": digest},
                          {"review.md": digest, "./review.md": digest}):
                write_json(root / "run.json", {**run, "additional": extra})
                self.assertEqual(verify_round(root, reader_copy=copy)["status"], "fail")

    def test_reader_copy_cannot_stand_in_for_a_review_or_override_a_correction(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            fixed = root / "correction"
            reader = root / "review.md"
            reader.write_bytes(b"PASS. This is a verdict")
            run = {"stage": "validated", "independent_review": "./review.md", "sha256": make_version(root),
                   "additional": {"review.md": hashlib.sha256(reader.read_bytes()).hexdigest()}}
            write_json(root / "run.json", run)
            self.assertEqual(verify_round(root)["status"], "verified")
            self.assertEqual(verify_round(root, reader_copy=reader)["status"], "fail")
            run["correction"] = {"status": "passed", "sha256": make_version(fixed), "initial_review": reader.name}
            (fixed / "review.md").write_bytes(b"PASS. Updated")
            run["independent_review"] = "correction/review.md"
            reader.write_bytes(b"REWORK")
            run["additional"]["review.md"] = hashlib.sha256(reader.read_bytes()).hexdigest()
            write_json(root / "run.json", run)
            self.assertEqual(verify_round(root, reader_copy=reader)["status"], "fail")
            (root / "initial.md").write_bytes(b"REWORK")
            run["correction"]["initial_review"] = "initial.md"
            reader.write_bytes(b"Result 81%")
            run["additional"]["review.md"] = hashlib.sha256(reader.read_bytes()).hexdigest()
            write_json(root / "run.json", run)
            args = ["verify-round", "--round-dir", str(root), "--reader-copy", str(reader)]
            with redirect_stdout(io.StringIO()) as out:
                self.assertEqual(main(args), 0)
            self.assertEqual(json.loads(out.getvalue())["reader_copy"], "sha256_matched")
            (fixed / "revised.md").write_bytes(b"Changed [E01]")
            with redirect_stdout(io.StringIO()) as out:
                self.assertEqual(main(args), 2)
            self.assertIn("revised.md", json.loads(out.getvalue())["issues"][0])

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
            # Model a broken link even on systems without symlink privileges.
            resolve = Path.resolve
            for missing in (duplicate.name, "baseline-gate.json"):
                def broken(path, *args, **kwargs):
                    if path.name == missing:
                        raise FileNotFoundError("Unavailable receipt target")
                    return resolve(path, *args, **kwargs)

                with patch.object(Path, "resolve", broken):
                    self.assertIn("Unavailable receipt target", verify_round(root)["issues"][0])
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
