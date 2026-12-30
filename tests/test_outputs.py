from __future__ import annotations

import csv
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from openpyxl import load_workbook

from litsearch import outputs
from litsearch.core import key_for, record_fingerprint
from litsearch.evidence import build_evidence_cards, write_review_bundle
from litsearch.jsonio import loads
from litsearch.models import SOURCE_QUARANTINE, AuditEvent, Record
from litsearch.outputs import (
    TABLE_HEADERS, CheckpointError, RawRecordCheckpoints, _write_workbook, excel_safe,
    write_outputs, write_records_json, write_run_audit,
)
from litsearch.topics import keyword_topic


class OutputSafetyTests(unittest.TestCase):
    def test_csv_projects_columns_and_keeps_quoting_and_formula_guards(self):
        columns = ["id", "题名", "count", "flag", "id"]
        rows = [{"count": -2, "id": " =3", "题名": 'A,"B"\nC', "extra": "private"},
                {"题名": "\x00@name", "id": None, "flag": False, "count": "+9"}]
        expected = ("id,题名,count,flag,id\r\n"
                    "' =3,\"A,\"\"B\"\"\nC\",-2,,' =3\r\n"
                    ",'@name,'+9,False,\r\n")
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "report.csv"
            outputs._write_csv(path, iter(rows), columns)
            self.assertEqual(path.read_bytes(), expected.encode("utf-8-sig"))

    def test_csv_does_not_replace_previous_file_if_row_generation_fails(self):
        def incomplete():
            yield {"id": "first"}
            raise OSError("incomplete data")

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "report.csv"
            path.write_bytes(b"previous")
            with self.assertRaisesRegex(OSError, "incomplete data"):
                outputs._write_csv(path, incomplete(), ["id"])
            self.assertEqual(path.read_bytes(), b"previous")
            self.assertEqual(list(path.parent.iterdir()), [path])

    def test_provenance_batches_match_the_original_compact_json_bytes(self):
        row = {"title": "测量 𝛼\nΔ", "source": 'a\\b"c', "fields": [None, -1.5, {"x": True}]}
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "discovery_provenance.json"
            for count in (0, 1, 16, 17, 32, 129):
                rows = [{**row, "n": i} for i in range(count)]
                data = {"schema_version": 1, 'a"\n': rows, "observations": rows[::-1],
                        "empty": [], "plan": {"name": "Δ"}, "partial": False}
                expected = json.dumps(data, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
                with self.subTest(count=count):
                    outputs.write_discovery_provenance(path, data)
                    self.assertEqual(path.read_bytes(), (expected + os.linesep).encode())
                    self.assertEqual(data, json.loads(expected))
            outputs.write_discovery_provenance(path, {})
            self.assertEqual(path.read_bytes(), ("{}" + os.linesep).encode())

    def test_provenance_limits_each_array_block_and_retains_the_last_complete_file(self):
        encode = json.JSONEncoder.encode
        sizes, objects = [], []

        def track(encoder, value):
            if isinstance(value, list):
                sizes.append(len(value))
            elif isinstance(value, dict):
                objects.append(value)
            return encode(encoder, value)

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "discovery_provenance.json"
            records = [{"n": i} for i in range(513)]
            with patch.object(json.JSONEncoder, "encode", track):
                small = {"observations": records[:16], "plan": {"schema_version": 1}}
                outputs.write_discovery_provenance(path, small)
                self.assertEqual(objects, [small])
                outputs.write_discovery_provenance(path, {"observations": records})
            self.assertGreater(len(sizes), 1)
            self.assertEqual(sum(sizes), len(records))
            original = path.read_bytes()
            for bad, error in ((float("nan"), ValueError), (object(), TypeError)):
                with self.assertRaises(error):
                    outputs.write_discovery_provenance(path, {"observations": [*records, {"bad": bad}]})
                self.assertEqual(path.read_bytes(), original)
                self.assertEqual(list(path.parent.iterdir()), [path])

    def test_streamed_xlsx_preserves_filters_styles_and_text_cells(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "table.xlsx"
            titles = ["#N/A", "校准表", "=1", "段落\n换行", "  +1"]
            for batch in ([], titles):
                _write_workbook(({"序号": i, "标题": title} for i, title in enumerate(batch, 1)), path)
                book = load_workbook(path)
                try:
                    sheet = book["文献总结"]
                    self.assertEqual(sheet.freeze_panes, "A2")
                    self.assertEqual(sheet.auto_filter.ref, f"A1:M{len(batch)+1}")
                    self.assertEqual([cell.value for cell in sheet[1]], TABLE_HEADERS)
                    self.assertTrue(sheet["A1"].font.bold)
                    self.assertEqual(sheet["A1"].fill.fgColor.rgb[-6:], "1F4E78")
                    self.assertEqual(sheet.column_dimensions["C"].width, 48)
                    for i, title in enumerate(batch, 2):
                        cell = sheet.cell(i, 3)
                        self.assertEqual((cell.data_type, cell.value), ("s", excel_safe(title)))
                        self.assertEqual(sheet.cell(i, 1).data_type, "n")
                        self.assertEqual(cell.alignment.vertical, "top")
                        self.assertTrue(cell.alignment.wrap_text)
                finally:
                    book.close()

    def test_failed_workbook_replace_does_not_leave_parts_or_touch_old_copy(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "table.xlsx"
            path.write_bytes(b"previous")
            with patch("litsearch.outputs.os.replace", side_effect=OSError("busy")), self.assertRaises(OSError):
                _write_workbook([{"标题": "new"}], path)
            self.assertEqual(path.read_bytes(), b"previous")
            self.assertEqual(list(path.parent.iterdir()), [path])

    def test_partial_events_and_rejections_are_counted_as_recorded(self):
        with tempfile.TemporaryDirectory() as directory:
            out = Path(directory)
            manifest = {}
            events = [AuditEvent("stage", status, "synthetic record") for status in
                      ("success", "truncated", "truncated", "rejected", "skipped", "failed")]
            write_run_audit(out, events, manifest)
            self.assertEqual(manifest["event_summary"]["truncated"], 2)
            self.assertEqual(sum(manifest["event_summary"].values()), len(events))
            self.assertEqual([json.loads(line) for line in (out / "events.jsonl").read_bytes().splitlines()],
                             [e.to_dict() for e in events])

    def test_streamed_card_bundle_preserves_original_json_bytes(self):
        rows = [Record(title=f"Sensor {i}", evidence=[{"quote": f"段落 {i}", "pages": [1, 2]}] * n)
                for i, n in enumerate([0, 15, 256, 1, 600, 33, 2] + [0] * 140)]
        with tempfile.TemporaryDirectory() as directory:
            out = Path(directory)
            for subset in ([], rows[:1], rows):
                write_review_bundle(out, subset, keyword_topic(["sensor"]), [])
                expected = json.dumps([
                    {"record_key": key_for(rec), "record_hash": record_fingerprint(rec), "cards": rec.evidence}
                    for rec in subset
                ], ensure_ascii=False, indent=2)
                self.assertEqual((out / "evidence_cards.json").read_bytes(), expected.replace("\n", os.linesep).encode())

    def test_card_reader_shows_restrictions_next_to_quotes_without_changing_record_bytes(self):
        topic = keyword_topic(["sensor"])
        rec = Record(
            title='Station "A" 📝', identity_status="verified",
            verified_abstract="One sensor scored 18% in the first test and 21% in the second test.",
            results_excerpt="The sensor read 18 mm [[PAGE 3]] at the first station and 26 mm at the second.",
            results_pages=[2, 3], pdf_sha256="a" * 64, pdf_identity_status="matched",
        )
        build_evidence_cards(rec, topic, supplemental_dependencies=[{"role": "appendix", "sha256": ""}])
        self.assertEqual([card["eligible"] for card in rec.evidence], [True, False])
        self.assertEqual(rec.evidence[1]["pages"], [2, 3])
        self.assertEqual(len(rec.evidence[0]["quantity_candidates"]), 2)
        with tempfile.TemporaryDirectory() as directory:
            out = Path(directory)
            records = [Record(title="No cards"), rec, Record(title="Last")]
            write_records_json(out / "before.json", records)
            write_review_bundle(out, records, topic, [])
            write_records_json(out / "after.json", records)
            self.assertEqual((out / "before.json").read_bytes(), (out / "after.json").read_bytes())
            packets = loads((out / "evidence_cards.json").read_bytes())
            self.assertEqual(packets, [
                {"record_key": key_for(row), "record_hash": record_fingerprint(row), "cards": row.evidence}
                for row in records
            ])
            for card in packets[1]["cards"]:
                self.assertEqual(list(card)[:5], ["id", "source_kind", "eligible", "warning", "quote"])
                self.assertLess(list(card).index("quantity_candidates"), list(card).index("source_text_sha256"))
            text = (out / "evidence_cards.json").read_text(encoding="utf-8")
            self.assertIn('"source_kind": "verified_abstract", "eligible": true', text)
            self.assertIn('"source_kind": "pdf_results", "eligible": false', text)
            self.assertIn('"section": "Results (heuristic)", "page_hint": 2, "pages": [', text)
            for card in packets[1]["cards"]:
                self.assertIn(f'"start": {card["start"]}, "end": {card["end"]}', text)
            self.assertEqual(loads((out / "review_ready.json").read_bytes()), [])

    def test_card_reader_preserves_extensions_and_rejects_nonfinite_values_atomically(self):
        topic = keyword_topic(["sensor"])
        rec = Record(title="Station", abstract="One sensor reported a reading above the threshold.")
        build_evidence_cards(rec, topic)
        original, = rec.evidence
        rec.evidence.append({**original, 'more": [': {"values": [None, '📝\r\n"\\']}})
        with tempfile.TemporaryDirectory() as directory:
            out = Path(directory)
            dest = out / "evidence_cards.json"
            write_review_bundle(out, [rec], topic, [])
            expected = json.dumps([{
                "record_key": key_for(rec), "record_hash": record_fingerprint(rec), "cards": rec.evidence,
            }], ensure_ascii=False, indent=2)
            self.assertEqual(dest.read_bytes(), expected.replace("\n", os.linesep).encode())
            rec.evidence[-1] = {**original, "quantity_candidates": ["10%", float("nan")]}
            with self.assertRaises(ValueError):
                write_review_bundle(out, [rec], topic, [])
            self.assertEqual(dest.read_bytes(), expected.replace("\n", os.linesep).encode())
            self.assertFalse(list(out.glob("*.part")))

    def test_failed_compaction_preserves_each_complete_batch(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            checkpoints = RawRecordCheckpoints(root, [])
            for title in ("A", "B", "C"):
                checkpoints.append([Record(title=title)])
            with patch("litsearch.outputs.os.replace", side_effect=OSError("busy")), self.assertRaises(OSError):
                checkpoints.finish()
            self.assertFalse((root / "raw_records.json").exists())
            self.assertEqual([json.loads(p.read_bytes())[0]["title"] for p in sorted(root.iterdir())],
                             ["A", "B", "C"])
            checkpoints.finish()
            self.assertEqual(list(root.iterdir()), [root / "raw_records.json"])

    def test_compaction_reuses_only_unchanged_batch_bytes_across_chunk_boundaries(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            rows = [Record(title="原始\n题名 []", abstract="第一行 📝 第二行 " * 32_000),
                    Record(title='Last ["]'), Record(title="Final")]
            checkpoints = RawRecordCheckpoints(root, [])
            checkpoints.append(rows[:1])
            checkpoints.append(rows[1:])
            with patch("litsearch.outputs.json.dumps", side_effect=AssertionError("encoded twice")):
                checkpoints.finish()
            expected = json.dumps([r.to_dict() for r in rows], ensure_ascii=False, indent=2) + "\n"
            self.assertEqual((root / "raw_records.json").read_bytes(), expected.replace("\n", os.linesep).encode())

    def test_late_hold_retains_only_original_verified_fields_and_new_restrictions(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            first = Record("第一篇 ✎", pmid="1", abstract="Before\n" * 40000)
            second = Record("Next", pmid="2")
            expected = [first.to_dict(), second.to_dict()]
            checkpoints = RawRecordCheckpoints(root, [])
            checkpoints.append([first, second])
            first.title = "Unrelated later change"
            first.processing_warnings.extend(["ignore this", SOURCE_QUARANTINE])
            second.source_notices.append({"source": "pubmed", "type": "retraction in", "pmid": "3"})
            expected[0]["processing_warnings"] = [SOURCE_QUARANTINE]
            expected[1]["source_notices"] = list(second.source_notices)
            checkpoints.finish()
            text = json.dumps(expected, ensure_ascii=False, indent=2) + "\n"
            self.assertEqual(checkpoints.path.read_bytes(), text.replace("\n", os.linesep).encode("utf-8"))

    def test_checkpoint_tampering_still_fails_when_a_later_page_adds_a_hold(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            row = Record("Good", pmid="1")
            checkpoints = RawRecordCheckpoints(root, [])
            checkpoints.path.write_bytes(b"prior")
            checkpoints.append([row])
            row.processing_warnings.append(SOURCE_QUARANTINE)
            part = root / "raw_records.batch-000001.json"
            before = part.read_bytes()
            part.write_bytes(before.replace(b"Good", b"Fake"))
            with self.assertRaises(CheckpointError):
                checkpoints.finish()
            self.assertEqual(checkpoints.path.read_bytes(), b"prior")
            part.write_bytes(before)
            checkpoints.finish()
            self.assertEqual(json.loads(checkpoints.path.read_bytes())[0]["processing_warnings"], [SOURCE_QUARANTINE])

    def test_published_checkpoint_cannot_supply_its_own_baseline(self):
        for rows in ([Record("Camera A")],
                     [Record("小节\n" * 60_000 + "Camera A")],
                     [Record(str(i)) for i in range(128)] + [Record("Camera A")],
                     [Record("前言", evidence=[{"quote": "内容"}] * 256),
                      Record("Camera A", evidence=[{"quote": "other"}])]):
            with self.subTest(size=len(rows), title_length=len(rows[-1].title)):
                self._check_published_checkpoint(rows)

    def _check_published_checkpoint(self, rows):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            checkpoints = RawRecordCheckpoints(root, [])
            checkpoints.path.write_bytes(b"prior")
            part = root / "raw_records.batch-000001.json"
            replace = os.replace
            originals = []

            def swap(source, target):
                replace(source, target)
                if Path(target) == part:
                    old = part.read_bytes()
                    originals.append(old)
                    part.write_bytes(old.replace(b"Camera A", b"Camera B"))

            with patch("litsearch.outputs.os.replace", side_effect=swap):
                with self.assertRaises(CheckpointError):
                    checkpoints.append(rows)
            self.assertEqual(len(originals), 1)
            self.assertEqual(checkpoints.records, [])
            self.assertEqual(checkpoints.batches, [])
            self.assertEqual(checkpoints.path.read_bytes(), b"prior")
            self.assertEqual(len(part.read_bytes()), len(originals[0]))
            self.assertIn(b"Camera B", part.read_bytes())
            checkpoints.append(rows)
            checkpoints.finish()
            self.assertEqual(checkpoints.path.read_bytes(), originals[0])
            expected = json.dumps([r.to_dict() for r in rows], ensure_ascii=False, indent=2) + "\n"
            self.assertEqual(originals[0], expected.replace("\n", os.linesep).encode("utf-8"))

    def test_publication_frame_errors_stop_the_batch_immediately(self):
        for corrupt in (lambda b: b"{" + b[1:], lambda b: b[:-1], lambda b: b + b" "):
            with self.subTest(corrupt=corrupt), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                part = root / "raw_records.batch-000001.json"
                checkpoints = RawRecordCheckpoints(root, [])
                replace = os.replace

                def swap(source, target):
                    replace(source, target)
                    part.write_bytes(corrupt(part.read_bytes()))

                with patch("litsearch.outputs.os.replace", side_effect=swap), self.assertRaises(CheckpointError):
                    checkpoints.append([Record("Camera A")])
                self.assertEqual(checkpoints.records, [])
                self.assertEqual(list(root.iterdir()), [part])

    def test_failed_checkpoint_publication_keeps_the_earlier_batch(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            checkpoints = RawRecordCheckpoints(root, [])
            checkpoints.append([Record("Saved")])
            with patch("litsearch.outputs.os.replace", side_effect=OSError("publish failed")):
                with self.assertRaisesRegex(CheckpointError, "publish failed"):
                    checkpoints.append([Record("Not saved")])
            self.assertEqual(list(root.iterdir()), [root / "raw_records.batch-000001.json"])
            checkpoints.finish()
            self.assertEqual([r["title"] for r in json.loads(checkpoints.path.read_bytes())], ["Saved"])

    def test_checkpoint_cannot_be_swapped_truncated_or_modified_before_compaction(self):
        for count in (1, 3):
            for mode in ("replace", "truncate", "grow"):
                with self.subTest(count=count, mode=mode), tempfile.TemporaryDirectory() as directory:
                    root = Path(directory)
                    target = root / "raw_records.json"
                    target.write_bytes(b"prior")
                    checkpoints = RawRecordCheckpoints(root, [])
                    for i in range(count):
                        checkpoints.append([Record(title=f"Good title {i}")])
                    batch = root / f"raw_records.batch-{count:06d}.json"
                    data = batch.read_bytes()
                    batch.write_bytes({"replace": data.replace(b"Good", b"Fake"),
                                       "truncate": data[:-3], "grow": data + b" "}[mode])
                    with self.assertRaises(CheckpointError):
                        checkpoints.finish()
                    self.assertEqual(target.read_bytes(), b"prior")
                    self.assertEqual(len(list(root.iterdir())), count + 1)
                    batch.write_bytes(data)
                    checkpoints.finish()
                    self.assertEqual(len(json.loads(target.read_bytes())), count)

    def test_block_json_matches_original_bytes_and_omits_non_fields(self) -> None:
        rows = [Record(title=f"\n示例 {i} [ ]", authors=["A", "B"], evidence=[
            {"quote": "第一行\n第二行", "pages": [i, i + 1], "source": {"id": str(i)}}
        ]) for i in range(273)]
        rows[0].non_record_attribute = "ignore this"
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "records.json"
            for batch in ([], rows[:1], rows[:128], rows):
                write_records_json(path, batch)
                expected = json.dumps([r.to_dict() for r in batch], ensure_ascii=False, indent=2) + "\n"
                self.assertEqual(path.read_bytes(), expected.replace("\n", os.linesep).encode())

    def test_ordered_screen_outputs_encode_shared_rows_once_and_keep_original_bytes(self) -> None:
        rows = [Record(title=f"Study {i}：α\n [{{,}}]", evidence=[{"quote": "text"}] * (i % 6))
                for i in range(277)]
        candidates = rows[1:137] + rows[143:-1]
        encoded = []
        original = json.dumps

        def counted(value, *args, **kwargs):
            if isinstance(value, list) and value and isinstance(value[0], dict) and "identity_checks" in value[0]:
                encoded.extend(item["title"] for item in value)
            return original(value, *args, **kwargs)

        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory)
            with patch("litsearch.outputs.json.dumps", new=counted), patch("litsearch.outputs._write_workbook"):
                write_outputs(candidates, output, all_screened_records=rows)
            for filename, records in (("literature_records.json", candidates), ("all_screened_records.json", rows)):
                expected = json.dumps([r.to_dict() for r in records], ensure_ascii=False, indent=2) + "\n"
                self.assertEqual((output / filename).read_bytes(), expected.replace("\n", os.linesep).encode())
            self.assertEqual(len(encoded), len(rows))
            self.assertEqual(encoded, [r.title for r in rows])

    def test_screen_outputs_keep_reordered_different_and_repeated_objects(self) -> None:
        a, b, c = Record("A"), Record("B"), Record("C")
        separate = Record("A", review_notes="different")
        with tempfile.TemporaryDirectory() as directory, patch("litsearch.outputs._write_workbook"):
            output = Path(directory)
            for candidates, rows in (([a, c, b], [a, b, c]), ([separate], [a, b, c]),
                                     ([a, a], [a, b]), ([a, a], [a, b, a]), ([], [a]), ([b], [])):
                write_outputs(candidates, output, all_screened_records=rows)
                for filename, records in (("literature_records.json", candidates), ("all_screened_records.json", rows)):
                    expected = json.dumps([r.to_dict() for r in records], ensure_ascii=False, indent=2) + "\n"
                    self.assertEqual((output / filename).read_bytes(), expected.replace("\n", os.linesep).encode())

    def test_screen_outputs_propagate_a_second_replace_failure_and_remove_partial_files(self) -> None:
        replace = os.replace
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory)
            full = output / "all_screened_records.json"
            full.write_bytes(b"prior")
            record = Record("New record")

            def busy(source, destination):
                if destination == full:
                    raise OSError("screen busy")
                replace(source, destination)

            with patch("litsearch.outputs.os.replace", new=busy), self.assertRaisesRegex(OSError, "screen busy"):
                write_outputs([record], output, all_screened_records=[record])
            self.assertEqual(full.read_bytes(), b"prior")
            self.assertEqual(json.loads((output / "literature_records.json").read_bytes()), [record.to_dict()])
            self.assertFalse(list(output.glob("*.part")))

    def test_report_failure_does_not_publish_a_staged_full_screen(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory)
            full = output / "all_screened_records.json"
            full.write_bytes(b"prior")
            record = Record("Candidate")
            with patch("litsearch.outputs._write_csv", side_effect=OSError("report unavailable")), \
                    self.assertRaisesRegex(OSError, "report unavailable"):
                write_outputs([record], output, all_screened_records=[record, Record("Other")])
            self.assertEqual(full.read_bytes(), b"prior")
            self.assertEqual(json.loads((output / "literature_records.json").read_bytes()), [record.to_dict()])
            self.assertFalse(list(output.glob("*.part")))

    def test_first_replacement_failure_keeps_both_previous_outputs(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory)
            full = output / "all_screened_records.json"
            kept = output / "literature_records.json"
            full.write_bytes(b"prior screen")
            kept.write_bytes(b"prior candidates")
            record = Record("Candidate")
            with patch("litsearch.outputs.os.replace", side_effect=OSError("busy")), self.assertRaises(OSError):
                write_outputs([record], output, all_screened_records=[record, Record("Other")])
            self.assertEqual(full.read_bytes(), b"prior screen")
            self.assertEqual(kept.read_bytes(), b"prior candidates")
            self.assertFalse(list(output.glob("*.part")))

    def test_failed_json_replace_keeps_previous_file_without_part_files(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "records.json"
            path.write_bytes(b"[]")
            with patch("litsearch.outputs.os.replace", side_effect=OSError("busy")), self.assertRaises(OSError):
                write_records_json(path, [Record(title="New row")])
            self.assertEqual(path.read_bytes(), b"[]")
            self.assertEqual(list(path.parent.iterdir()), [path])

    def test_excel_safe_prefixes_formula_characters(self) -> None:
        for value in ("=cmd()", "+1+1", "-2+3", "@SUM(A1:A2)", "  =1+1"):
            with self.subTest(value=value):
                self.assertTrue(str(excel_safe(value)).startswith("'"))
        self.assertEqual(excel_safe("ordinary title"), "ordinary title")

    def test_cell_cleanup_preserves_text_and_checks_formula_prefix_after_removal(self) -> None:
        for code in (*range(9), 11, 12, *range(14, 32), 0xFFFE, 0xFFFF):
            bad = chr(code)
            with self.subTest(code=code):
                self.assertEqual(excel_safe(f"模型{bad}A{bad}"), "模型A")
                for prefix in "=+-@":
                    self.assertEqual(excel_safe(f"{bad}\t \u3000{bad}{prefix}1"), f"'\t \u3000{prefix}1")
        for text in ("", "Model A · 1.5%", "表格 📄", "a\tb\r\nc", "A\u00a0B\u200b", "\x7f", "'=1"):
            self.assertEqual(excel_safe(text), text)
        for text in ("=1", "  +1", "\u00a0-1", "\r\n@1"):
            self.assertEqual(excel_safe(text), "'" + text)
        for length in (127, 128, 129, 4096):
            text = "=" + "文" * (length - 1)
            self.assertEqual(excel_safe(text), "'" + text)
            self.assertEqual(excel_safe(text[:-1] + "\x01"), "'" + text[:-1])

    def test_cell_cleanup_does_not_inspect_subclass_shortcuts_or_cast_other_values(self) -> None:
        class Label(str):
            def isprintable(self):
                raise AssertionError("unexpected string hook")

            def __len__(self):
                raise AssertionError("unexpected string hook")

        self.assertEqual(excel_safe(Label("\x00=1")), "'=1")
        self.assertEqual(excel_safe(Label("Plain")), "Plain")
        for item in (None, False, 1.5, b"=raw", ["same object"]):
            self.assertIs(excel_safe(item), item)

    def test_csv_and_xlsx_do_not_create_formula_cells(self) -> None:
        record = Record(
            title="=HYPERLINK(\"https://evil.invalid\")",
            doi="10.1000/safe",
            library_tier="核心生产/合成文献",
            screening_reasons=["test"],
        )
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory)
            write_outputs([record], output, all_screened_records=[record])
            with (output / "literature_candidates.csv").open(
                encoding="utf-8-sig", newline=""
            ) as handle:
                row = next(csv.DictReader(handle))
            self.assertTrue(row["标题"].startswith("'="))
            workbook = load_workbook(
                output / "literature_candidates.xlsx",
                data_only=False,
            )
            self.assertTrue(str(workbook["文献总结"]["C2"].value).startswith("'="))

    def test_empty_result_set_still_writes_valid_outputs(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory)
            write_outputs([], output, all_screened_records=[])
            self.assertTrue((output / "literature_records.json").is_file())
            self.assertEqual((output / "literature_records.json").read_text(encoding="utf-8").strip(), "[]")
            self.assertTrue((output / "literature_candidates.xlsx").is_file())


if __name__ == "__main__":
    unittest.main()
