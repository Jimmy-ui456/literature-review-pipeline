"""Batch report writes without changing encoding or exposing partial results."""

import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from litsearch import claim_links
from litsearch.engineering import digest
from tests.synthesis_fixture import fixture
from tests.test_claim_links import BIB, CLAIM


class ReportOutputTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.source = fixture(self.root / "review")
        self.doc = self.root / "draft.md"
        self.out = self.root / "report"
        lines = [CLAIM + " [1]", '模型 “A” 📊 的读数为 90.2% [1]。', 'See "test" [2].']
        self.doc.write_text("\n".join(lines * 60) + BIB, encoding="utf-8")
        self.before = {p: digest(p) for p in self.root.rglob("*") if p.is_file()}

    def tearDown(self):
        self.assertEqual(self.before, {p: digest(p) for p in self.before})
        self.assertFalse(list(self.root.glob(".links-*")))

    def test_report_has_the_original_bytes_including_native_line_endings(self):
        for small in (False, True):
            with self.subTest(small=small):
                doc = self.doc
                if small:
                    doc = self.root / "one.md"
                    doc.write_text(CLAIM + " [1]" + BIB, encoding="utf-8")
                path = self.root / str(small)
                report = claim_links.run(doc, [self.source], path)
                expected = json.dumps(report, ensure_ascii=False, indent=2).replace("\n", os.linesep)
                self.assertEqual((path / "result.json").read_bytes(), expected.encode("utf-8"))
                self.assertEqual(report["csv_sha256"], digest(path / "claim_links.csv"))
                self.assertFalse(report["scientific_approval"])
                self.assertEqual(report["status"], "matched" if small else "needs_review")

    def test_a_failure_after_a_partial_write_cannot_publish_either_file(self):
        original = Path.open
        writes = []

        def open_file(path, *args, **kwargs):
            stream = original(path, *args, **kwargs)
            if path.name == "result.json" and stream.writable():
                write = stream.write

                def fail_after_first_batch(text):
                    if writes:
                        raise OSError("simulated output failure")
                    writes.append(write(text))
                    return writes[0]

                stream.write = fail_after_first_batch
            return stream

        with patch.object(Path, "open", open_file), self.assertRaisesRegex(OSError, "simulated output failure"):
            claim_links.run(self.doc, [self.source], self.out)
        self.assertGreater(writes[0], 0)
        self.assertFalse(self.out.exists())
        self.assertEqual(claim_links.run(self.doc, [self.source], self.out)["status"], "needs_review")
