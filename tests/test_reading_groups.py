from __future__ import annotations

import csv
import hashlib
import io
import json
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

from litsearch.core import classify_and_score
from litsearch.library_actions import group_reading, screen
from litsearch.models import MERGED_AUTHOR_CONFLICT, SOURCE_QUARANTINE, Record
from litsearch.reading_groups import main, prepare
from litsearch.topics import keyword_topic


class ReadingGroupsTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.run = self.root / "screen"
        self.topic = keyword_topic(["Optical fiber", "光纤"])

    def save_screen(self, records, kept):
        self.run.mkdir(exist_ok=True)
        for record in records:
            classify_and_score(record, self.topic)
        hashes = {}
        for name, rows in (("all_screened_records.json", records), ("literature_records.json", kept)):
            raw = json.dumps([r.to_dict() for r in rows], ensure_ascii=False).encode()
            (self.run / name).write_bytes(raw)
            hashes[name] = hashlib.sha256(raw).hexdigest()
        manifest = {"topic_hash": self.topic.fingerprint, "status": "completed_with_warnings",
                    "counts": {"retained": len(kept), "deduplicated": len(records)},
                    "input": {"status": "partial"}, "record_files_sha256": hashes}
        (self.run / "run_manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
        (self.run / "topic_snapshot.json").write_text(json.dumps(self.topic.to_dict()), encoding="utf-8")

    def test_offline_screen_roundtrip_never_changes_membership(self):
        library = self.root / "sample.ris"
        library.write_text("TY  - JOUR\nTI  - Optical-fiber device\nAB  - Uses air pressure.\nER  - \n\n"
                           "TY  - JOUR\nTI  - 光纤网络\nER  - \n\n"
                           "TY  - JOUR\nTI  - Other pressure sensor\nKW  - Optical fiber\nER  - \n\n"
                           "TY  - JOUR\nTI  - Correction: Optical fiber pressure\nER  - \n\n"
                           "TY  - JOUR\nTI  - Optical fiber study\nAB  - Pressure stable.\nER  - \n\n"
                           "TY  - JOUR\nTI  - Unrelated\nKW  - Pressure\nER  - \n", encoding="utf-8")
        path = screen((str(library),), "optical fiber\n光纤", str(self.root), keyword_hints=True).report.parent

        def snapshot():
            return {f: f.read_bytes() for f in path.rglob("*") if f.is_file()}

        before = snapshot()
        result = group_reading(str(path), "pressure\nAIR PRESSURE\n air-pressure\n\nstudy pressure", str(self.root))
        data = json.loads(result.report.with_suffix(".json").read_bytes())
        self.assertEqual(data["groups"], {"both": 2, "other": 1, "extra": 1, "check": 1, "rest": 1})
        self.assertEqual(data["focus"], ["pressure", "air pressure", "study pressure"])
        self.assertEqual(sum(data["by_term"]["study pressure"].values()), 0)
        self.assertEqual(data["by_term"]["pressure"]["both"], 2)
        self.assertEqual(data["both_abstract_only"], {"pressure": 2, "air pressure": 1, "study pressure": 0})
        self.assertEqual(data["by_term"]["air pressure"]["both"], 1)
        self.assertEqual(data["retained"], 3)
        self.assertTrue(result.attention)
        self.assertEqual(before, snapshot())
        with result.report.with_suffix(".csv").open(encoding="utf-8-sig", newline="") as f:
            rows = list(csv.DictReader(f))
        self.assertEqual(sorted(int(r["总表序号"]) for r in rows), list(range(1, 7)))
        self.assertEqual(sorted(r["候选序号"] for r in rows if r["原来保留"] == "是"), ["1", "2", "3"])
        self.assertEqual(json.loads((path / "review_ready.json").read_bytes()), [])

    def test_focus_uses_verified_field_only_and_notices_have_priority(self):
        records = [Record("光纤探测", abstract="pressure", identity_status="verified"),
                   Record("光纤研究", verified_abstract="pressure", identity_status="verified"),
                   Record("光纤测温", abstract="pressure", processing_warnings=[MERGED_AUTHOR_CONFLICT]),
                   Record("光纤仪器", abstract="pressure", identity_status="verified_updates_unknown"),
                   Record("光纤 pressure", publication_types=["Preprint"]),
                   Record("Optical fiber pressure", review_status="excluded"),
                   Record("Optical fiber report", pdf_identity_status="mismatch_or_unconfirmed"),
                   Record("Retraction: Optical fiber pressure")]
        self.save_screen(records, records[:-1][::-1])
        data, rows = prepare(self.run, ["pressure"])
        self.assertEqual(data["groups"], {"both": 1, "other": 1, "extra": 0, "check": 6, "rest": 0})
        self.assertEqual(data["check_retained"], 5)
        self.assertEqual(rows["other"][0]["摘要来源"], "无可用摘要")
        self.assertEqual(rows["both"][0]["摘要来源"], "核验摘要")
        self.assertEqual(rows["both"][0]["候选序号"], 6)
        self.assertEqual(rows["check"][-1]["原来保留"], "否")

    def test_duplicate_identifiers_do_not_assign_the_wrong_candidate(self):
        a, b = Record("光纤测温", doi="10.1000/x"), Record("交通测温", doi="10.1000/x")
        self.save_screen([a, b], [a])
        data, rows = prepare(self.run, ["测温"])
        self.assertEqual(rows["both"][0]["题名"], a.title)
        self.assertEqual(rows["extra"][0]["题名"], b.title)
        self.save_screen([a, a], [a])
        with self.assertRaisesRegex(ValueError, "逐条对应"):
            prepare(self.run, ["测温"])
        self.save_screen([a], [b])
        with self.assertRaisesRegex(ValueError, "逐条对应"):
            prepare(self.run, ["测温"])

    def test_integrity_and_wrong_inputs_stop_before_creating_output(self):
        a = Record("Optical fiber")
        self.save_screen([a], [a])
        for word in ("", "optical-fiber", "光纤", "A*", "x" * 121, "\n".join(map(str, range(101)))):
            with self.subTest(word=word), self.assertRaisesRegex(ValueError, "重点词"):
                group_reading(str(self.root), word, str(self.root))
        for filename in ("literature_records.json", "all_screened_records.json"):
            self.save_screen([a], [a])
            with (self.run / filename).open("ab") as f:
                f.write(b" ")
            with self.assertRaisesRegex(ValueError, "不一致"):
                group_reading(str(self.root), "pressure", str(self.root))
        a.processing_warnings.append(SOURCE_QUARANTINE)
        self.save_screen([a], [a])
        with self.assertRaisesRegex(ValueError, "隔离"):
            group_reading(str(self.root), "pressure", str(self.root))
        self.assertEqual(list(self.root.iterdir()), [self.run])

    def test_group_page_expands_beyond_preview_and_shows_both_fields(self):
        records = [Record(f"Optical fiber pressure {i}", abstract="sensor. private passage",
                          doi=f"10.1000/test-{i}") for i in range(8)]
        records[-1].title = "Optical fiber last <img>"
        self.save_screen(records, records[::-1])
        result = group_reading(str(self.run), "pressure\nsensor", str(self.root))
        page = result.report.read_text(encoding="utf-8")
        self.assertIn('href="#group-both"', page)
        self.assertIn("展开其余 3 条", page)
        self.assertIn("重点词只在摘要出现的有 1 条", page)
        self.assertIn("题名命中　pressure", page)
        self.assertIn("原摘要命中　sensor", page)
        self.assertIn("Optical fiber last &lt;img&gt;", page)
        self.assertIn("总表第 8 条　候选第 1 条", page)
        self.assertIn("10.1000/test-7", page)
        self.assertNotIn("<img>", page)
        self.assertNotIn("private passage", page)
        self.assertNotIn("<script", page)

    def test_group_page_keeps_notice_and_unretained_rows_separate(self):
        records = [Record("Optical fiber safe"), Record("Optical fiber pressure",
                          identity_status="verified_updates_unknown"), Record("Pressure alone"),
                   Record("Outside sample")]
        self.save_screen(records, records[:2])
        result = group_reading(str(self.run), "pressure", str(self.root))
        page = result.report.read_text(encoding="utf-8")
        self.assertNotIn('id="group-both"', page)
        self.assertNotIn('href="#group-both"', page)
        for group, record in zip(("other", "check", "extra", "rest"), records, strict=True):
            self.assertIn(f'href="#group-{group}"', page)
            section = page.split(f'id="group-{group}"', 1)[1].split("</section>", 1)[0]
            self.assertEqual(page.count(record.title), 1)
            self.assertIn(record.title, section)
        self.assertIn("身份或更新核验有待查项", page)
        self.assertIn("总表第 3 条　未保留", page)

    def test_expanded_entries_distinguish_checked_abstract_and_escape_identifiers(self):
        selected = Record("Optical fiber", identity_status="verified", abstract="raw private1",
                          verified_abstract="sensor verified private2", doi="10.1000/<b>", pmid="1&2")
        self.save_screen([selected], [selected])
        result = group_reading(str(self.run), "sensor\nraw", str(self.root))
        page = result.report.read_text(encoding="utf-8")
        self.assertIn("核验摘要命中　sensor", page)
        self.assertNotIn("题名命中　", page)
        self.assertNotIn("private", page)
        self.assertIn("DOI 10.1000/&lt;b&gt;", page)
        self.assertIn("PMID 1&amp;2", page)
        self.assertNotIn("展开其余", page)

    def test_long_fields_are_marked_in_html_but_preserved_in_csv(self):
        record = Record("Optical fiber pressure " + "A" * 520 + " last words")
        self.save_screen([record], [record])
        result = group_reading(str(self.run), "pressure", str(self.root))
        page = result.report.read_text(encoding="utf-8")
        self.assertIn("AAAA…", page)
        self.assertNotIn("last words", page)
        with result.report.with_suffix(".csv").open(encoding="utf-8-sig", newline="") as f:
            self.assertEqual(next(csv.DictReader(f))["题名"], record.title)

    def test_large_group_page_discloses_limit_and_csv_stays_complete(self):
        records = [Record(f"Optical fiber pressure item-{i:04d}") for i in range(501)]
        self.save_screen(records, records)
        result = group_reading(str(self.run), "pressure", str(self.root))
        page = result.report.read_text(encoding="utf-8")
        self.assertIn("本组网页仅列前 500 条", page)
        self.assertIn("item-0499", page)
        self.assertNotIn("item-0500", page)
        with result.report.with_suffix(".csv").open(encoding="utf-8-sig", newline="") as f:
            rows = list(csv.DictReader(f))
        self.assertEqual(len(rows), 501)
        self.assertEqual(rows[-1]["题名"], records[-1].title)

    def test_cli_safe_output_and_no_overwrite(self):
        a = Record("=光纤 & pressure <script>alert(1)</script>", abstract="hidden text")
        self.save_screen([a], [a])
        out = self.root / "groups"
        args = ["--run", str(self.run), "--word", "pressure", "--word", "<unsafe>", "--out-dir", str(out)]
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            self.assertEqual(main(args), 0)
            self.assertEqual(main(args), 1)
        page = (out / "reading_groups.html").read_text(encoding="utf-8")
        self.assertIn("只取回部分", page)
        self.assertIn("&lt;unsafe&gt;", page)
        self.assertNotIn("<script>", page)
        self.assertIn("'=光纤", (out / "reading_groups.csv").read_text(encoding="utf-8-sig"))
        for file in out.iterdir():
            self.assertNotIn(b"hidden text", file.read_bytes())
