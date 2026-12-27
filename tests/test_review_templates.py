"""Check the v1 reviewer files against the standard JSON encoder and reader."""
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from litsearch import evidence
from litsearch.models import Record
from litsearch.topics import keyword_topic


class ReviewTemplateFiles(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.out = Path(directory.name)
        self.topic = keyword_topic(["optical sensor"])

    def expected(self, rows):
        data = {"schema_version": 1, "topic_hash": self.topic.fingerprint, "decisions": rows}
        return json.dumps(data, ensure_ascii=False, indent=2).replace("\n", os.linesep).encode("utf-8")

    def write(self, records):
        return evidence._write_review_templates(self.out, records, self.topic)

    def check_parts(self, parts, groups):
        self.assertEqual(len(parts), len(groups))
        for number, (part, rows) in enumerate(zip(parts, groups, strict=True), 1):
            suffix = f".part-{number:06}" if len(groups) > 1 else ""
            name = f"review_decisions{suffix}.template.json"
            self.assertEqual(part, {"file": name, "decisions": len(rows)})
            path = self.out / name
            self.assertEqual(path.read_bytes(), self.expected(rows))
            self.assertEqual(evidence.load_review_payload(path)["decisions"], rows)

    def test_empty_and_duplicate_identity_survive_bisection(self):
        self.check_parts(self.write([]), [[]])
        records = [Record(f"Optical sensor {n}", doi=f"10.1234/sensor-{n}") for n in range(5)]
        records.append(records[0])
        rows = evidence.review_template(records, self.topic)["decisions"]
        self.assertEqual(len(rows), 5)
        self.assertIn("review_warning", rows[0])
        self.assertNotIn("reference_sha256", rows[0])
        limit = len(self.expected(rows[2:]))
        with patch.object(evidence, "_TEMPLATE_TARGET_BYTES", limit):
            self.check_parts(self.write(records), [rows[:2], rows[2:]])

    def test_exact_byte_limit_accounts_for_unicode_escapes_and_native_line_endings(self):
        rows = [{"record_key": '汉字😀\n"\\\t', "claims": []},
                {"record_key": "位置", "claims": [{"note": "line\r\nbreak", "marks": [1, 2]}]}]
        limit = len(self.expected(rows))
        for size, groups in ((limit + 1, [rows]), (limit, [rows]), (limit - 1, [rows[:1], rows[1:]])):
            with self.subTest(size=size), patch.object(evidence, "_TEMPLATE_TARGET_BYTES", size), \
                    patch.object(evidence, "_pending_decisions", return_value=iter(rows)):
                self.check_parts(self.write([]), groups)

    def test_exact_count_limit_and_carry_into_next_part(self):
        rows = [{"record_key": str(i)} for i in range(25_001)]
        for sample, groups in ((rows[:-1], [rows[:-1]]), (rows, [rows[:-1], rows[-1:]])):
            with self.subTest(count=len(sample)), \
                    patch.object(evidence, "_pending_decisions", return_value=iter(sample)):
                self.check_parts(self.write([]), groups)

    def test_duplicate_across_batches_still_blocks_both_original_identities(self):
        records = [Record(f"Optical sensor {i}", pmid=str(1000 + i)) for i in range(7)]
        records.extend([records[0], records[3]])
        rows = evidence.review_template(records, self.topic)["decisions"]
        self.assertEqual([i for i, row in enumerate(rows) if "review_warning" in row], [0, 3])
        with patch.object(evidence, "_TEMPLATE_MAX_DECISIONS", 3):
            self.check_parts(self.write(records), [rows[:3], rows[3:6], rows[6:]])

    def test_oversized_entry_and_failed_install_preserve_existing_file(self):
        records = [Record("One optical sensor")]
        old = self.out / "review_decisions.template.json"
        old.write_bytes(b"previous")
        with patch.object(evidence, "_TEMPLATE_TARGET_BYTES", 10), self.assertRaisesRegex(ValueError, "单项"):
            self.write(records)
        with patch("litsearch.outputs.os.replace", side_effect=OSError("busy")), self.assertRaises(OSError):
            self.write(records)
        self.assertEqual(list(self.out.iterdir()), [old])
        self.assertEqual(old.read_bytes(), b"previous")
