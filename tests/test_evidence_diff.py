"""Comparing runs never imports prior human decisions or copies private extracts."""
from __future__ import annotations

import csv
import hashlib
import json
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from litsearch.evidence import build_evidence_cards
from litsearch.models import Record
from litsearch.outputs import write_records_json
from litsearch.screening_benchmark import main
from litsearch.topics import keyword_topic
from scripts.run_synthetic_demo import network_blocked


class EvidenceComparison(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.path = self.root / "changes.csv"
        self.topic = keyword_topic(["optical fiber"])

    def paper(self, doi="10.1234/optical", page=4, *, source="a", year="2023", verified=True):
        row = Record(title="=Optical fiber study", doi=doi, year=year, identity_status="verified",
                     pdf_identity_status="matched" if verified else "unverified", pdf_sha256=source * 64,
                     results_pages=[page], results_excerpt="Private optical reading for internal checking only.")
        build_evidence_cards(row, self.topic)
        row.review_status, row.review_notes = "approved", "Private reviewer"
        return row

    def save(self, name, rows):
        folder = self.root / name
        path = folder / "all_screened_records.json"
        write_records_json(path, rows)
        (folder / "topic_snapshot.json").write_text(json.dumps(self.topic.to_dict()), "utf8")
        meta = {"status": "completed", "topic_hash": self.topic.fingerprint,
                "counts": {"deduplicated": len(rows)},
                "record_files_sha256": {path.name: hashlib.sha256(path.read_bytes()).hexdigest()}}
        (folder / "run_manifest.json").write_text(json.dumps(meta), "utf8")
        return str(folder)

    def compare(self, a, b, expected=0):
        with network_blocked(), redirect_stdout(StringIO()), redirect_stderr(StringIO()) as messages:
            code = main(["--run", a, "--run", b, "--compare-evidence", str(self.path)])
        self.assertEqual(code, expected, messages.getvalue())
        if expected == 0:
            with self.path.open(encoding="utf-8-sig", newline="") as handle:
                return list(csv.DictReader(handle))

    def test_overlong_pmid_blocks_pairing_even_when_the_doi_matches(self):
        first, second = self.paper(), self.paper()
        second.pmid = "1" * 17
        build_evidence_cards(second, self.topic)
        rows = self.compare(self.save("first", [first]), self.save("second", [second]))
        self.assertEqual([r["变化"] for r in rows], ["需核对编号", "需核对编号"])
        self.assertEqual([(r["第一轮序号"], r["第二轮序号"]) for r in rows], [("1", ""), ("", "1")])
        self.assertIn("编号格式", rows[1]["核对原因"])

    def test_changes_in_source_pages_or_eligibility_are_visible_even_if_the_quote_is_the_same(self):
        a = self.save("one", [self.paper(), self.paper("10.1234/b"), self.paper("10.1234/c")])
        b = self.save("two", [self.paper("10.1234/c"), self.paper("10.1234/b", source="b", verified=False),
                              self.paper(page=5, year="2024")])
        rows = self.compare(a, b)
        self.assertEqual(len(rows), 3)
        by_doi = {r["第一轮DOI"]: r for r in rows}
        moved = by_doi["10.1234/optical"]
        self.assertIn("原文页码", moved["变化字段"])
        self.assertIn("引用书目", moved["变化字段"])
        self.assertEqual((moved["第一轮原文页码"], moved["第二轮原文页码"]), ("4", "5"))
        self.assertEqual(moved["第一轮题名"], "'=Optical fiber study")
        self.assertIn("材料", by_doi["10.1234/b"]["变化字段"])
        self.assertEqual(by_doi["10.1234/b"]["第二轮可送审卡数"], "0")
        self.assertEqual(by_doi["10.1234/c"]["变化"], "两轮相同")
        raw = self.path.read_text("utf-8-sig")
        self.assertNotIn("Private", raw)
        self.assertNotIn("approved", raw)
        self.compare(a, b, 1)
        self.assertEqual(raw, self.path.read_text("utf-8-sig"))

    def test_version_changes_are_distinguished_from_quote_and_quantity_changes(self):
        with patch("litsearch.evidence.EVIDENCE_EXTRACTOR_VERSION", "1.1.0"):
            old = [self.paper(), self.paper("10.1234/other")]
        for row in old:
            row.evidence[0].pop("reference_sha256")
        old[1].evidence[0]["quantity_candidates"] = ["3%"]
        a = self.save("first", old)
        b = self.save("next", [self.paper(), self.paper("10.1234/other")])
        rows = self.compare(a, b)
        self.assertEqual(rows[0]["变化"], "证据有变化")
        self.assertIn("数值提示", rows[0]["变化字段"])
        self.assertEqual(rows[1]["变化"], "仅版本或校验变化")
        self.assertNotIn("引用书目", rows[1]["变化字段"])

    def test_same_cards_still_warn_about_source_issues_on_either_side(self):
        left, right = [[self.paper(f"10.1234/sample{i}") for i in range(5)] for _ in range(2)]
        left[0].identity_status = "retracted"
        right[1].identity_status = "metadata_conflict"
        for row in (left[2], right[2]):
            row.source_notices = [{"source": "pubmed", "type": "erratum in", "pmid": "77"}]
        left[3].review_status = "excluded_by_reviewer"
        left[3].processing_warnings = ["Private warning"]
        right[4].pdf_identity_status = "mismatch_or_unconfirmed"
        rows = self.compare(self.save("first", left), self.save("next", right))
        self.assertEqual([r["变化"] for r in rows], ["两轮相同"] * 5)
        self.assertTrue(all(not r["变化字段"] for r in rows))
        reasons = [r["核对原因"] for r in rows]
        self.assertIn("第一轮有撤稿或撤回线索", reasons[0])
        self.assertIn("第二轮有题录冲突", reasons[1])
        self.assertIn("两轮均有出版变动线索", reasons[2])
        self.assertEqual(reasons[3], "")
        self.assertIn("第二轮需核对 PDF 身份", reasons[4])
        raw = self.path.read_text("utf-8-sig")
        self.assertNotIn("Private", raw)
        self.assertNotIn("excluded_by_reviewer", raw)

    def test_empty_side_can_still_have_a_warning_and_ambiguous_rows_remain_separate(self):
        left = [Record("Empty", doi="10.1234/same", identity_status="retracted"), self.paper(doi="")]
        right = [self.paper("10.1234/same"), self.paper(doi="")]
        right[1].identity_status = "metadata_conflict"
        rows = self.compare(self.save("left", left), self.save("right", right))
        self.assertEqual([r["变化"] for r in rows], ["需核对编号", "需核对编号", "仅第二轮有证据"])
        self.assertNotIn("题录冲突", rows[0]["核对原因"])
        self.assertIn("缺少 DOI", rows[1]["核对原因"])
        self.assertIn("第二轮有题录冲突", rows[1]["核对原因"])
        self.assertIn("第一轮有撤稿或撤回线索", rows[2]["核对原因"])

    def test_notice_direction_and_incomplete_updates_do_not_hide_each_other(self):
        left, right = self.paper(), self.paper()
        left.source_notices = [{"source": "crossref", "relation": "update-to", "type": "retraction"}]
        right.source_notices = [{"source": "crossref", "relation": "updated-by", "type": "retraction"},
                                {"source": "pubmed", "type": "incomplete"}]
        rows = self.compare(self.save("first", [left]), self.save("next", [right]))
        self.assertEqual(rows[0]["变化"], "两轮相同")
        self.assertEqual(rows[0]["核对原因"], "第一轮有出版变动线索。第二轮有撤稿或撤回线索，缺少完整的更新信息。")

    def test_preserves_typed_nested_values_and_card_order(self):
        left, right = self.paper(), self.paper()
        for row in (left, right):
            row.evidence[0]["quantity_candidates"] = [{"text": "A", "value": 1}]
            row.evidence.append(dict(row.evidence[0], id="0" * 24, quote="Private extra reading",
                                     quantity_candidates=[{"text": "A", "value": True}]))
        right.evidence.reverse()
        rows = self.compare(self.save("first", [left]), self.save("next", [right]))
        self.assertEqual(rows[0]["变化"], "证据有变化")
        for field in ("原句或顺序", "数值提示", "卡编号"):
            self.assertIn(field, rows[0]["变化字段"])
        self.assertNotIn("Private", self.path.read_text("utf-8-sig"))

    def test_duplicate_ids_missing_keys_new_or_lost_evidence_are_not_paired_by_title(self):
        a = self.save("first", [self.paper(), self.paper(doi=""), self.paper("10.1234/lost")])
        b = self.save("next", [self.paper(), self.paper(), self.paper(doi=""), self.paper("10.1234/new"),
                               Record("No evidence", doi="10.1234/lost")])
        rows = self.compare(a, b)
        self.assertCountEqual([r["变化"] for r in rows], ["需核对编号"] * 5 + ["仅第二轮有证据", "仅第一轮有证据"])

    def test_no_hash_no_valid_snapshot_no_report(self):
        a = self.save("first", [self.paper()])
        for i, error in enumerate(("missing", "edited", "bad_card", "repeated_id")):
            row = self.paper()
            if error == "bad_card":
                row.evidence[0]["eligible"] = "true"
            if error == "repeated_id":
                row.evidence *= 2
            b = self.save(str(i), [row])
            if error == "missing":
                f = Path(b) / "run_manifest.json"
                m = json.loads(f.read_bytes())
                del m["record_files_sha256"]
                f.write_text(json.dumps(m), "utf8")
            if error == "edited":
                f = Path(b) / "all_screened_records.json"
                f.write_bytes(f.read_bytes().replace(b"2023", b"2024"))
            with self.subTest(error=error):
                self.compare(a, b, 1)
                self.assertFalse(self.path.exists())
