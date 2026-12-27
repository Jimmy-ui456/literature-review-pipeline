"""A manager exchange file can supply candidate metadata, never evidence or approval."""
from __future__ import annotations

import contextlib
import csv
import hashlib
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from litsearch import cli
from litsearch.library_import import read_library
from litsearch.reference_export import REFERENCE_FILES, write_references

SAMPLE = {
    "title": "光纤 sensor A & B < 10²% — Ω", "year": "2024",
    "authors": ["李, 明", "de la Cruz, Ana", "Research and Development,"],
    "journal": "Journal of Optics", "publication_types": ["journal-article"],
    "volume": "21", "issue": "2", "pages": "S17-S28", "doi": "10.1234/sample#x%2&y", "pmid": "1234",
}

XML = """<?xml version="1.0" encoding="UTF-8"?>
<xml><records><record>
<database path="DONOTCOPY.enl">DONOTCOPY</database>
<rec-number>13</rec-number><ref-type name="Journal Article">17</ref-type>
<contributors><authors><author><style face="normal">王, 明</style></author>
<author>Group,, Inc.</author></authors><secondary-authors><author>DONOTCOPY</author></secondary-authors>
</contributors><titles><title><style>Optical sensor </style>10<style face="superscript">2</style>% &amp; Ω</title>
<secondary-title>Journal of Optics</secondary-title></titles>
<pages>e107</pages><volume>14</volume><number>2</number><dates><year>2024</year></dates>
<accession-num>44444</accession-num>
<electronic-resource-num>https://doi.org/10.1234/Sensor%23one</electronic-resource-num>
<abstract>Test <style face="italic">sensor</style> signal.</abstract>
<urls><pdf-urls><url>internal-pdf://DONOTCOPY.pdf</url></pdf-urls>
<web-urls><url>https://example.invalid/?token=DONOTCOPY</url></web-urls></urls>
<notes>DONOTCOPY</notes><research-notes>DONOTCOPY</research-notes>
<review_status>approved</review_status><identity_status>verified</identity_status>
</record></records></xml>"""
RIS = """TY  - JOUR
TI  - Optical sensor
      field test
AU  - Anne Lee
AU  - 王, 明
PY  - 2024/12/31
JO  - Journal of Optics
VL  - 14
IS  - 2
SP  - 112
EP  - 121
DO  - DOI:10.1234/Sensor#one
AB  - Text
      continued.
AN  - 44444
N1  - DONOTCOPY
L1  - file:///DONOTCOPY.pdf
UR  - https://example.invalid/?token=DONOTCOPY
ER  -
"""


class LibraryImport(unittest.TestCase):
    def test_thesis_degree_survives_exchange_only_if_explicit(self):
        expected = ["Thesis", "Master's Thesis", "PhD Thesis"]
        items = [dict(SAMPLE, title=f"Optical sensor {i}", publication_types=[kind], doi=f"10.5555/example-{i}",
                      publisher="Test University", pmid="", journal="") for i, kind in enumerate(expected)]
        write_references(self.root, items)
        for name in REFERENCE_FILES:
            with self.subTest(name=name):
                records, _, issues = read_library(self.root / name)
                self.assertEqual(issues, [])
                self.assertEqual([r.publication_types for r in records], [[kind] for kind in expected])
                self.assertEqual([r.publisher for r in records], ["Test University"] * 3)

    def test_degree_disagreements_are_not_hidden_or_inferred_from_titles(self):
        path = self.source("bib", "@mastersthesis{wrong, title={Sensor}, type={PhD Thesis}}\n"
                           "@thesis{unknown, title={Masters and PhD projects}, institution={Test University}}\n"
                           "@article{paper, title={Research}, type={Thesis}, school={Unused}}\n"
                           "@misc{free, title={Other}, type={Internal note}}\n")
        records, _, issues = read_library(path)
        self.assertEqual([r.publication_types for r in records], [["Thesis"], ["Journal Article"], ["Generic"]])
        self.assertEqual([r.publisher for r in records], ["Test University", "", ""])
        self.assertEqual(len(issues), 1)
        self.assertIn("学位", issues[0]["未导入原因"])

    def test_degree_in_howpublished_cannot_turn_into_a_journal_or_hide_an_inconsistency(self):
        path = self.source("bib", "@phdthesis{x, title={Sensor}, howpublished={Master's Thesis}}\n"
                           "@mastersthesis{y, title={Light}, howpublished={Master's Thesis}}\n"
                           "@thesis{z, title={Lens}, howpublished={University Repository}}\n")
        records, _, issues = read_library(path)
        self.assertEqual([(r.title, r.publication_types, r.journal) for r in records],
                         [("Light", ["Master's Thesis"], ""), ("Lens", ["Thesis"], "University Repository")])
        self.assertEqual([issue["文件内序号"] for issue in issues], [1])
        self.assertIn("学位", issues[0]["未导入原因"])

    def test_thesis_school_aliases_do_not_break_other_entries(self):
        path = self.source("bib", "@phdthesis{x, title={A}, institution={Company}, school={University}}\n"
                           "@thesis{y, title={B}, institution={College}, school={College}, publisher={College}}\n"
                           "@article{z, title={C}, publisher={Press}}\n")
        records, _, issues = read_library(path)
        self.assertEqual([(r.title, r.publisher) for r in records], [("B", "College"), ("C", "Press")])
        self.assertEqual([issue["文件内序号"] for issue in issues], [1])
        self.assertIn("学校", issues[0]["未导入原因"])

    def test_contradictory_degree_labels_cannot_merge_two_unnumbered_works(self):
        a = self.source("ris", "TY  - THES\nTI  - Optical sensor\nAU  - Lee\nPY  - 2024\nM3  - PhD Thesis\nER  -\n")
        b = self.source("bib", "@mastersthesis{b, title={Optical sensor}, author={Lee}, year={2024}}\n")
        result = self.run_import(a, self.root / "theses", "--from-library", str(b))
        self.assertEqual((result["raw"], result["deduplicated"], result["review_ready"]), (2, 2, 0))

    def test_incomplete_repeated_citation_is_not_given_its_neighbors_doi(self):
        line = ("TY  - JOUR\nTI  - Optical sensor\nAU  - Lee\nPY  - 2024\n{extra}ER  -\n")
        first = self.source("ris", line.format(extra="DO  - 10.5555/a\n") + line.format(extra="AB  - Extra\n"))
        other = self.source("enw", "%0 Journal Article\n%T Optical sensor\n%A Lee\n%D 2024\n%R 10.5555/a\n")
        for name, options in [("solo", []), ("paired", ["--from-library", str(other)])]:
            out = self.root / name
            summary = self.run_import(first, out, *options)
            self.assertEqual((summary["deduplicated"], summary["review_ready"]), (2, 0))
            self.assertEqual(summary["status"], "completed_with_warnings")
            records = json.loads((out / "all_screened_records.json").read_bytes())
            self.assertEqual({r["doi"]: r["abstract"] for r in records}, {"": "Extra", "10.5555/a": ""})
            self.assertEqual({r["review_status"] for r in records}, {"pending"})
            self.assertTrue(all(r["duplicate_keys"] for r in records))
            self.assertIn("同一文件", (out / "review_overview.html").read_text("utf8"))
            with (out / "library_records.csv").open(encoding="utf-8-sig", newline="") as f:
                rows = list(csv.DictReader(f))
            self.assertEqual([(r["文件序号"], r["文件内序号"]) for r in rows if r["分开保留原因"]],
                             [("1", "2")])
            with (out / "review_queue.csv").open(encoding="utf-8-sig", newline="") as f:
                queue = {r["DOI"]: r["核验待查项"] for r in csv.DictReader(f)}
            self.assertIn("同一文件", queue[""])
            self.assertNotIn("同一文件", queue["10.5555/a"])

    def test_single_file_trace_keeps_input_ids_and_flags_unconfirmed_matches(self):
        sample = "TY  - JOUR\nTI  - Optical sensor\n{extra}ER  -\n"
        source = self.source("ris", sample.format(extra="") * 2 + sample.format(extra="DO  - 10.5555/x\nIS  - 1\n")
                             + sample.format(extra="DO  - 10.5555/x\nIS  - 2\n"))
        out = self.root / "duplicates"
        summary = self.run_import(source, out)
        self.assertEqual((summary["raw"], summary["deduplicated"], summary["review_ready"]), (4, 2, 0))
        self.assertEqual(summary["status"], "completed_with_warnings")
        raw = json.loads((out / "raw_records.json").read_bytes())
        self.assertEqual([r["source_ids"] for r in raw], [[f"ris:{i}"] for i in range(1, 5)])
        with (out / "library_records.csv").open(encoding="utf-8-sig", newline="") as f:
            records = {r["文件内序号"]: (r["文件序号"], r["合并依据"], r["文献类型"]) for r in csv.DictReader(f)}
        self.assertEqual(records, {str(i): ("1", "信息不足" if i < 3 else "编号", "Journal Article")
                                   for i in range(1, 5)})
        with (out / "library_field_changes.csv").open(encoding="utf-8-sig", newline="") as f:
            fields = {(r["文件序号"], r["文件内序号"], r["书目原值"]) for r in csv.DictReader(f)}
        self.assertEqual(fields, {("1", "3", "1"), ("1", "4", "2")})
        page = (out / "review_overview.html").read_text("utf8")
        for label in ["library_records.csv", "library_field_changes.csv", "信息不足"]:
            self.assertIn(label, page)
        self.assertNotIn("library_sources.csv", page)

    def test_complete_matching_doi_with_inconsistent_volume_needs_a_source_comparison(self):
        left = self.source("enw", "%0 Journal Article\n%T Optical sensor\n%V 6\n%R 10.5555/lens\n")
        right = self.source("ris", "TY  - JOUR\nTI  - Optical sensor\nVL  - 7\nDO  - 10.5555/lens\nER  -\n")
        for i, pair in enumerate(((left, right), (right, left))):
            out = self.root / f"volume-{i}"
            result = self.run_import(pair[0], out, "--from-library", str(pair[1]))
            self.assertEqual((result["deduplicated"], result["identity_conflicts"], result["review_ready"]), (1, 1, 0))
            with (out / "library_merge_checks.csv").open(encoding="utf-8-sig", newline="") as f:
                source_rows = list(csv.DictReader(f))
            self.assertEqual({row["卷"] for row in source_rows}, {"6", "7"})
            with (out / "review_queue.csv").open(encoding="utf-8-sig", newline="") as f:
                row, = csv.DictReader(f)
            self.assertEqual(row["缺号题录数"], "0")
            self.assertIn("卷不一致", row["核验待查项"])
            self.assertNotIn("缺少 DOI", row["核验待查项"])
            self.assertIn("library_merge_checks.csv", (out / "review_overview.html").read_text("utf8"))

    def test_prioritize_repeated_or_different_author_lists_only_when_a_number_is_missing(self):
        line = "TY  - JOUR\nTI  - Optical sensor {0}\nAU  - Lee\nPY  - 2024\n{1}ER  -\n"
        first = self.source("ris", line.format("A", "") * 2 + line.format("B", "DO  - 10.5555/b\nAU  - Yan\n")
                            + line.format("C", "DO  - 10.5555/c\n") * 2
                            + line.format("D", "DO  - 10.5555/d\n") + line.format("E", ""))
        other = self.source("enw", "%0 Journal Article\n%T Optical sensor B\n%A Lee\n%D 2024\n\n"
                            "%0 Journal Article\n%T Optical sensor D\n%A Lee\n%D 2024\n")
        for i, (a, b) in enumerate([(first, other), (other, first)]):
            out = self.root / f"priority-{i}"
            result = self.run_import(a, out, "--from-library", str(b))
            self.assertEqual((result["raw"], result["deduplicated"], result["review_ready"]), (9, 5, 0))
            info = json.loads((out / "run_manifest.json").read_bytes())["input"]
            self.assertEqual(info["priority_merges"], 2)
            with (out / "library_merge_checks.csv").open(encoding="utf-8-sig", newline="") as f:
                priority = list(csv.DictReader(f))
            with (out / "review_queue.csv").open(encoding="utf-8-sig", newline="") as f:
                queue = {r["题名"][-1]: r for r in csv.DictReader(f)}
            self.assertEqual(len(priority), 4)
            self.assertEqual({(r["文件序号"], r["文件内序号"], r["DOI"]) for r in priority},
                             {(str(i + 1), "1", ""), (str(i + 1), "2", ""), (str(i + 1), "3", "10.5555/b"),
                              (str(2 - i), "1", "")})
            for row in priority:
                key = row["题名"][-1]
                self.assertEqual(row["合并组"], queue[key]["合并组"])
                self.assertIn({"A": "同一文件", "B": "作者"}[key], row["优先核对原因"])
                self.assertIn(row["优先核对原因"], queue[key]["核验待查项"])
            for key, row in queue.items():
                self.assertEqual("优先核对合并" in row["核验待查项"], key in "AB")
                self.assertEqual("核对合并" in row["核验待查项"], key in "ABD")
            page = (out / "review_overview.html").read_text("utf8")
            self.assertIn('href="library_merge_checks.csv"', page)
            self.assertIn("优先核对 2 组", page)

    def test_rows_show_when_merging_used_metadata_instead_of_identifiers(self):
        same = ("TY  - JOUR\nTI  - Optical sensor A\nDO  - 10.5555/a\nER  -\n"
                "TY  - JOUR\nTI  - Optical sensor B\nAU  - Lee\nPY  - 2024\n{doi}ER  -\n"
                "TY  - JOUR\nTI  - Optical sensor C\nER  -\n")
        first = self.source("ris", same.format(doi="DO  - 10.5555/b\n"))
        other = self.root / "library2.ris"
        other.write_text(same.format(doi="") + "TY  - JOUR\nTI  - Optical sensor D\nER  -\n", encoding="utf8")
        out = self.root / "join-reasons"
        result = self.run_import(first, out, "--from-library", str(other))
        self.assertEqual((result["raw"], result["deduplicated"], result["review_ready"]), (7, 4, 0))
        self.assertEqual(result["status"], "completed_with_warnings")
        info = json.loads((out / "run_manifest.json").read_bytes())["input"]
        self.assertEqual(info["merge_basis"], {"identifier": 1, "metadata": 1, "sparse": 1, "single": 1})
        with (out / "library_records.csv").open(encoding="utf-8-sig", newline="") as f:
            rows = list(csv.DictReader(f))
        self.assertEqual({(r["题名"][-1], r["合并依据"]) for r in rows},
                         {("A", "编号"), ("B", "书目信息"), ("C", "信息不足"), ("D", "单条")})
        self.assertEqual({r["DOI"] for r in rows if r["题名"].endswith("B")}, {"10.5555/b", ""})
        with (out / "review_queue.csv").open(encoding="utf-8-sig", newline="") as f:
            queue = {r["题名"][-1]: r for r in csv.DictReader(f)}
        for suffix, size, missing in [("A", 2, 0), ("B", 2, 1), ("C", 2, 2), ("D", 1, 1)]:
            item = queue[suffix]
            original = [r for r in rows if r["合并组"] == item["合并组"]]
            self.assertEqual(len(original), size)
            self.assertEqual({(r["题名"][-1], r["合并依据"]) for r in original},
                             {(suffix, item["合并依据"])})
            self.assertEqual(item["缺号题录数"], str(missing))
            self.assertEqual(item["原始题录数"], str(size))
            self.assertEqual("核对合并" in item["核验待查项"], suffix in "BC")
        self.assertEqual(queue["B"]["DOI"], "10.5555/b")
        self.assertEqual({r["作者及顺序"] for r in rows if r["题名"].endswith("B")}, {"Lee"})
        overview = (out / "review_overview.html").read_text("utf8")
        self.assertIn("信息不足", overview)
        self.assertIn("合并组", overview)
        self.assertFalse((out / "library_merge_checks.csv").exists())
        self.assertNotIn("library_merge_checks.csv", overview)

    def test_type_mismatch_stays_visible_with_or_without_shared_identifiers(self):
        a = self.source("enw", "%0 Book\n%T Optical sensor\n%A Example, A.\n%D 2024\n%R 10.5555/a\n")
        b = self.source("ris", "TY  - JOUR\nTI  - Optical sensor\nAU  - Example, A.\nPY  - 2024\nER  -\n")
        split = self.root / "separate"
        summary = self.run_import(a, split, "--from-library", str(b))
        self.assertEqual((summary["raw"], summary["deduplicated"]), (2, 2))
        self.assertIn("文献类型", (split / "review_overview.html").read_text("utf8"))
        b.write_text(b.read_text("utf8").replace("ER  -", "DO  - 10.5555/a\nER  -"), "utf8")
        same = self.root / "same"
        summary = self.run_import(a, same, "--from-library", str(b))
        self.assertEqual((summary["raw"], summary["deduplicated"], summary["review_ready"]), (2, 1, 0))
        with (same / "library_field_changes.csv").open(encoding="utf-8-sig", newline="") as f:
            fields = {(r["核对项"], r["书目原值"]) for r in csv.DictReader(f)}
        self.assertEqual(fields, {("文献类型", "Book"), ("文献类型", "Journal Article")})

    def test_different_publications_without_ids_remain_separate_and_traceable(self):
        a = self.source("enw", "%0 Journal Article\n%T Optical sensor\n%A Example, A.\n%D 2024\n"
                               "%J First Journal\n%P 30-50\n")
        b = self.source("ris", "TY  - JOUR\nTI  - Optical sensor\nAU  - Example, A.\nPY  - 2024\n"
                               "JO  - Another Journal\nSP  - 101\nEP  - 104\nER  -\n")
        out = self.root / "ambiguous"
        summary = self.run_import(a, out, "--from-library", str(b))
        self.assertEqual((summary["raw"], summary["deduplicated"], summary["review_ready"]), (2, 2, 0))
        self.assertEqual(summary["status"], "completed_with_warnings")
        records = json.loads((out / "all_screened_records.json").read_bytes())
        self.assertEqual({r["review_status"] for r in records}, {"blocked_ambiguous_identity"})
        with (out / "library_records.csv").open(encoding="utf-8-sig", newline="") as f:
            rows = list(csv.DictReader(f))
        self.assertEqual({r["来源范围"] for r in rows}, {"独有"})
        self.assertEqual({r["页码"] for r in rows}, {"30-50", "101-104"})
        self.assertEqual({r["刊名或来源"] for r in rows}, {"First Journal", "Another Journal"})
        self.assertIn("分开保留", (out / "review_overview.html").read_text("utf8"))

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)

    def source(self, suffix, data, encoding="utf-8"):
        path = self.root / ("文献." + suffix)
        path.write_bytes(data.encode(encoding))
        return path

    def run_import(self, path, out, *opts):
        parser = cli.build_parser()
        args = parser.parse_args([
            "--from-library", str(path), "--out-dir", str(out), "--keyword", "sensor",
            "--cache-dir", str(self.root / "cache"), "--pdf-dir", str(self.root / "pdf"), *opts,
        ])
        cli._validate_args(parser, args)
        with patch("litsearch.cli.HttpClient", side_effect=AssertionError("no network")):
            return cli.run(args)

    def test_library_keyword_switch_needs_both_a_library_and_literal_queries(self):
        parser = cli.build_parser()
        for other in (["--from-library", str(self.root / "input.ris")], ["--keyword", "prism"],
                      ["--from-json", "raw.json", "--keyword", "prism"]):
            args = parser.parse_args(["--library-keyword-hints", *other])
            with self.subTest(other=other), contextlib.redirect_stderr(io.StringIO()) as buf, self.assertRaises(SystemExit):
                cli._validate_args(parser, args)
            self.assertIn("--library-keyword-hints 需要", buf.getvalue())

    def test_optional_library_keyword_hints_are_separate_from_screening_and_private_tags(self):
        sources = {
            "ris": "TY  - JOUR\nTI  - A survey of the beach\nKW  - optical sensor\nKW  - PRIVATE_TAG\nER  -\n",
            "enw": "%0 Journal Article\n%T A survey of the hill\n%K optical-sensor\n%K PRIVATE_TAG\n",
            "xml": ("<xml><records><record><titles><title>A survey of the city</title></titles>"
                    "<keywords><keyword><style>光学</style>传感器</keyword><keyword>PRIVATE_TAG</keyword></keywords>"
                    "</record></records></xml>"),
            "bib": "@article{a, title={A survey of the lake}, keywords={PRIVATE_TAG; optical sensor}}",
        }
        paths = [self.source(ext, data) for ext, data in sources.items()]
        args = [*(f"--from-library={p}" for p in paths[1:]), "--keyword=optical sensor", "--keyword=光学传感器"]
        base, out = self.root / "base", self.root / "with-hints"
        self.run_import(paths[0], base, *args)
        report = "library_keyword_hints.csv"
        self.assertFalse((base / report).exists())
        self.assertNotIn(report, (base / "review_overview.html").read_text("utf8"))
        result = self.run_import(paths[0], out, *args, "--library-keyword-hints")
        self.assertEqual((result["raw"], result["retained"], result["review_ready"]), (4, 0, 0))
        self.assertEqual(result["library_keyword_groups"], 4)
        for f in ("raw_records.json", "literature_records.json", "all_screened_records.json",
                  "review_queue.csv", "screening_decisions.csv", "evidence_cards.json"):
            self.assertEqual((out / f).read_bytes(), (base / f).read_bytes(), f)
        with (out / report).open(encoding="utf-8-sig", newline="") as stream:
            hints = {row["文件序号"]: row for row in csv.DictReader(stream)}
        self.assertEqual(set(hints), {"1", "2", "3", "4"})
        for pos, row in hints.items():
            self.assertEqual(row["文件内序号"], "1")
            self.assertEqual(row["命中检索词"], "光学传感器" if pos == "3" else "sensor | optical sensor")
        self.assertIn(report, (out / "review_overview.html").read_text("utf8"))
        for f in out.rglob("*"):
            if f.is_file():
                self.assertNotIn(b"PRIVATE_TAG", f.read_bytes(), f.name)
        self.assertEqual([p.read_text("utf8") for p in paths], list(sources.values()))

    def test_library_keyword_hints_preserve_positions_and_suppress_duplicate_groups(self):
        ris = self.source("ris", (
            "TY  - JOUR\nKW  - sensor\nER  -\n"
            "TY  - JOUR\nTI  - The garden\nDO  - 10.5555/plant\nKW  - sensor\nKW  - sensor\nER  -\n"
            "TY  - JOUR\nTI  - The kitchen\nDO  - 10.5555/room\nKW  - sensor\nER  -\n"
            "TY  - JOUR\nTI  - The school\nN1  - sensor\nL1  - sensor.pdf\nER  -\n"
            "TY  - JOUR\nTI  - The valley\nKW  - sensorium\nKW  - water\nKW  - table\nER  -\n"))
        enw = self.source("txt", (
            "%0 Journal Article\n%T The garden\n%R 10.5555/plant\n%K sensor\n\n"
            "%0 Journal Article\n%T The kitchen\n%R 10.5555/room\n%X An optical sensor.\n%K sensor\n\n"
            "%0 Journal Article\n%T The street\n%Z sensor\n%K water\ntable\n"))
        out = self.root / "group"
        result = self.run_import(ris, out, "--from-library", str(enw), "--keyword", "water table",
                                 "--library-keyword-hints", "--merge-by-id-only")
        self.assertEqual((result["library_skipped"], result["retained"], result["library_keyword_groups"]), (1, 1, 1))
        with (out / "library_keyword_hints.csv").open(encoding="utf-8-sig", newline="") as stream:
            hints = list(csv.DictReader(stream))
        self.assertEqual([(h["文件序号"], h["文件内序号"]) for h in hints], [("1", "2"), ("2", "1")])
        self.assertEqual(len({h["合并组"] for h in hints}), 1)
        self.assertEqual([h["命中检索词"] for h in hints], ["sensor", "sensor"])

    def test_unreadable_keyword_fields_do_not_drop_entries_or_copy_notes(self):
        bib = self.source("bib", "@article{a, title={Review of lights}, keywords=SENSOR}\n")
        xml = self.source("xml", "<xml><records><record><titles><title>Review of sound</title></titles>"
                          "<keywords><keyword><notes>sensor</notes></keyword></keywords></record></records></xml>")
        out = self.root / "unchecked"
        result = self.run_import(xml, out, "--from-library", str(bib), "--library-keyword-hints")
        self.assertEqual((result["raw"], result["library_skipped"], result["library_keyword_groups"]), (2, 0, 0))
        self.assertFalse((out / "library_keyword_hints.csv").exists())
        with (out / "library_field_checks.csv").open(encoding="utf-8-sig", newline="") as stream:
            self.assertEqual([row["文件序号"] for row in csv.DictReader(stream) if row["核对项"] == "书目关键词"],
                             ["1", "2"])
        html = (out / "review_overview.html").read_text("utf8")
        self.assertIn("书目关键词", html)
        self.assertNotIn("library_keyword_hints.csv", html)

    def test_keyword_processing_error_is_not_a_second_import_status_or_exported_text(self):
        from litsearch.library_import import keyword_hits
        path = self.source("ris", "TY  - JOUR\nTI  - One\nKW  - PRIVATE_TAG\nER  -\n"
                            "TY  - JOUR\nTI  - Two\nKW  - sensor\nER  -\n"
                            "TY  - JOUR\nKW  - No title\nER  -\n")
        def match(terms, *fields):
            if "PRIVATE_TAG" in fields:
                raise ValueError("PRIVATE_TAG")
            return keyword_hits(terms, *fields)
        out = self.root / "field-only"
        with patch("litsearch.library_import.keyword_hits", side_effect=match):
            summary = self.run_import(path, out, "--library-keyword-hints")
        self.assertEqual((summary["raw"], summary["library_skipped"], summary["library_keyword_groups"]),
                         (2, 1, 1))
        info = json.loads((out / "run_manifest.json").read_bytes())["input"]
        self.assertEqual(info["entries"], info["imported"] + info["skipped"])
        self.assertEqual(info["keyword_review_rows"], {"unreadable": [1]})
        self.assertEqual(info["keyword_hints"]["checked"], 1)
        with (out / "library_keyword_hints.csv").open(encoding="utf-8-sig", newline="") as stream:
            self.assertEqual([row["文件内序号"] for row in csv.DictReader(stream)], ["2"])
        for f in out.rglob("*"):
            if f.is_file():
                self.assertNotIn(b"PRIVATE_TAG", f.read_bytes(), f.name)

    def test_endnote_xml_blocks_preserve_rich_text_and_private_field_boundaries(self):
        from litsearch import xml_events

        first = '<xml><records><record><rec-number>1</rec-number><ref-type name="Journal Article">17</ref-type>'
        last = ('<titles><title>图😀 &amp; H<sub>2</sub>O</title></titles><notes>PRIVATE_NOTE</notes>'
                '</record></records></xml>')
        raw = first + " " * (16 * 1024 - len(first) - 4) + last
        path = self.source("xml", raw, "utf-16")
        for chunk in (7, 16 * 1024):
            with self.subTest(chunk=chunk), patch.object(xml_events, "_CHUNK", chunk), \
                    patch("io.StringIO", side_effect=AssertionError("whole XML input copied")):
                numbers = []
                rows, info, issues = read_library(path, endnote_numbers=numbers)
                self.assertEqual((numbers, issues), (["1"], []))
                self.assertEqual(rows[0].title, "图😀 & H₂O")
                self.assertNotIn("PRIVATE_NOTE", repr((rows, info, issues)))

    def test_endnote_bad_tail_must_not_release_partial_citation_numbers(self):
        text = ("<xml><records>\n<record><rec-number>1</rec-number><titles><title>A</title></titles>"
                "</record>\r\n" + " " * 16384 + "<record></wrong></records></xml>")
        numbers = []
        with self.assertRaisesRegex(ValueError, "EndNote XML 结构异常，请检查第 3 行"):
            read_library(self.source("xml", text), endnote_numbers=numbers)
        self.assertEqual(numbers, [])

    def test_nested_endnote_notes_do_not_become_metadata_keywords_or_citations(self):
        records = [
            "<titles><title>First<style><notes>PRIVATE_NOTE</notes></style></title></titles>",
            "<titles><title>Second</title></titles><contributors><authors><author>"
            "Li, Chen<attachment>PRIVATE_FILE</attachment></author></authors></contributors>",
            "<titles><title>Third</title></titles><abstract>Body<style>"
            "<research-notes>sensor PRIVATE_AB</research-notes></style></abstract>",
            "<titles><title>Fourth</title></titles><periodical><full-title>"
            "<custom>PRIVATE_JOURNAL</custom></full-title></periodical>",
            "<titles><title>Optical <i>sensor</i></title></titles><abstract>Sample "
            "<style>H<sub>2</sub>O</style></abstract><notes>PRIVATE_EXTERNAL</notes>",
        ]
        xml = "<xml><records>" + "".join(
            f'<record><ref-type name="Journal Article">17</ref-type><rec-number>{i}</rec-number>{text}</record>'
            for i, text in enumerate(records, 1)) + "</records></xml>"
        path, out = self.source("xml", xml), self.root / "nested"
        numbers = []
        rows, info, issues = read_library(path, endnote_numbers=numbers)
        self.assertEqual(numbers, [])
        self.assertEqual((info["entries"], info["imported"], info["skipped"]), (5, 2, 3))
        self.assertEqual([r["文件内序号"] for r in issues], [1, 2, 4])
        self.assertEqual([(r.title, r.abstract) for r in rows], [("Third", ""), ("Optical sensor", "Sample H₂O")])
        summary = self.run_import(path, out, "--library-keyword-hints")
        self.assertEqual((summary["raw"], summary["retained"], summary["review_ready"]), (2, 1, 0))
        with (out / "library_field_checks.csv").open(encoding="utf-8-sig", newline="") as stream:
            self.assertIn(("3", "XML 摘要"), [(r["文件内序号"], r["核对项"]) for r in csv.DictReader(stream)])
        for f in out.rglob("*"):
            if f.is_file():
                self.assertNotIn(b"PRIVATE_", f.read_bytes(), f.name)
        self.assertEqual(path.read_text("utf8"), xml)

    def test_endnote_formatted_text_keeps_word_boundaries_at_line_and_paragraph_breaks(self):
        xml = ("<xml><records><record><titles><title>Optical<br/>sensor</title></titles>"
               "<abstract><p>First <span><em>sample</em></span></p><p>Second sample</p></abstract>"
               "</record></records></xml>")
        rows, _, issues = read_library(self.source("xml", xml))
        self.assertEqual(issues, [])
        self.assertEqual(rows[0].title, "Optical sensor")
        self.assertEqual(rows[0].abstract, "First sample Second sample")
        with self.assertRaisesRegex(ValueError, "嵌套字段"):
            read_library(self.source("xml", xml.replace("<br/>", "<br>PRIVATE</br>")))

    def test_read_endnote_rich_text_and_ris_with_no_private_data_or_prior_trust(self):
        for suffix, data, encoding in (("XML", XML, "utf-8-sig"), ("xml", XML, "utf-16"), ("ris", RIS, "utf-8")):
            with self.subTest(suffix=suffix):
                path = self.source(suffix, data, encoding)
                original = path.read_bytes()
                out = self.root / ("out-" + encoding)
                result = self.run_import(path, out)
                self.assertEqual(result["raw"], 1)
                self.assertEqual(result["retained"], 1)
                self.assertEqual(result["review_ready"], 0)
                self.assertEqual(path.read_bytes(), original)
                manifest = json.loads((out / "run_manifest.json").read_bytes())
                self.assertEqual(manifest["input"]["sha256"], hashlib.sha256(original).hexdigest())
                self.assertEqual(manifest["queries"], {})
                self.assertEqual(manifest["reference_exports"]["records"], 0)
                for name in REFERENCE_FILES:
                    self.assertEqual(manifest["reference_exports"]["sha256"][name],
                                     hashlib.sha256((out / name).read_bytes()).hexdigest())
                row, = json.loads((out / "raw_records.json").read_bytes())
                self.assertEqual(row["identity_status"], "unverified")
                self.assertEqual(row["review_status"], "pending")
                self.assertEqual(row["evidence"], [])
                self.assertEqual(row["pmid"], "")
                self.assertEqual((row["pdf_file"], row["pdf_urls"]), ("", []))
                self.assertEqual((row["year"], row["doi"]), ("2024", "10.1234/sensor#one"))
                self.assertEqual([row[k] for k in ("journal", "volume", "issue")], ["Journal of Optics", "14", "2"])
                if suffix == "ris":
                    self.assertEqual(row["title"], "Optical sensor field test")
                    self.assertEqual(row["abstract"], "Text continued.")
                    self.assertEqual(row["pages"], "112-121")
                    self.assertEqual(row["authors"], ["Anne Lee", "王, 明"])
                else:
                    self.assertEqual(row["title"], "Optical sensor 10²% & Ω")
                    self.assertEqual(row["abstract"], "Test sensor signal.")
                    self.assertEqual(row["pages"], "e107")
                    self.assertEqual(row["authors"], ["王, 明", "Group,, Inc."])
                for f in out.iterdir():
                    if f.is_file():
                        self.assertNotIn(b"DONOTCOPY", f.read_bytes(), f.name)

    def test_multiple_manager_exports_share_one_screening_with_per_file_provenance(self):
        first = self.source("enw", "%0 Journal Article\n%T Optical sensor A\n%R 10.5555/one\n"
                            "%0 Journal Article\n%T Optical sensor B\n%R 10.5555/two\n")
        other = self.source("ris", "TY  - JOUR\nTI  - Optical sensor A\nDO  - 10.5555/one\nER  -\n"
                            "TY  - JOUR\nDO  - invalid\nER  -\n"
                            "TY  - JOUR\nTI  - Optical sensor C\nDO  - 10.5555/three\nER  -\n")
        third = self.root / "other.ris"
        third.write_text("TY  - JOUR\nTI  - Optical sensor A\nDO  - 10.5555/one\nER  -\n", encoding="utf8")
        paths = [first, other, third]
        expected = [hashlib.sha256(p.read_bytes()).hexdigest() for p in paths]
        out = self.root / "batch"
        result = self.run_import(first, out, "--from-library", str(other), "--from-library", str(third))
        self.assertEqual((result["raw"], result["deduplicated"], result["retained"]), (5, 3, 3))
        self.assertEqual(result["by_source"], {"ris": 3, "endnote_tagged": 2})
        self.assertEqual(result["review_ready"], 0)
        self.assertEqual(result["status"], "completed_with_warnings")
        manifest = json.loads((out / "run_manifest.json").read_bytes())
        info = manifest["input"]
        self.assertEqual((info["entries"], info["imported"], info["skipped"]), (6, 5, 1))
        self.assertEqual([x["sha256"] for x in info["files"]], expected)
        self.assertEqual(expected, [hashlib.sha256(p.read_bytes()).hexdigest() for p in paths])
        self.assertEqual([x["exclusive"] for x in info["files"]], [1, 1, 0])
        self.assertEqual([x["shared"] for x in info["files"]], [1, 1, 1])
        self.assertEqual([x["retained"] for x in info["files"]], [2, 2, 1])
        merged = json.loads((out / "all_screened_records.json").read_bytes())
        ids = {r["doi"]: set(r["source_ids"]) for r in merged}
        self.assertEqual(ids["10.5555/one"], {"endnote_tagged:1:1", "ris:2:1", "ris:3:1"})
        self.assertEqual(ids["10.5555/three"], {"ris:2:3"})
        with (out / "library_import_issues.csv").open(encoding="utf-8-sig", newline="") as f:
            issue, = csv.DictReader(f)
            self.assertEqual((issue["文件序号"], issue["文件内序号"]), ("2", "2"))
        with (out / "library_sources.csv").open(encoding="utf-8-sig", newline="") as f:
            report = list(csv.DictReader(f))
            self.assertEqual([row["仅见于本文件"] for row in report], ["1", "1", "0"])
        page = (out / "review_overview.html").read_text("utf8")
        self.assertIn("library_sources.csv", page)
        self.assertIn("library_records.csv", page)
        with (out / "library_records.csv").open(encoding="utf-8-sig", newline="") as f:
            records = list(csv.DictReader(f))
        self.assertEqual(len(records), 5)
        self.assertEqual({(r["文件序号"], r["文件内序号"], r["题名"]) for r in records
                          if r["来源范围"] == "独有"},
                         {("1", "2", "Optical sensor B"), ("2", "3", "Optical sensor C")})
        self.assertEqual(len({r["合并组"] for r in records if r["来源范围"] == "重叠"}), 1)
        self.assertEqual({r["保留为候选"] for r in records}, {"是"})
        self.assertIn("第 1 份 · EndNote ENW", page)
        self.assertIn("第 3 份 · RIS", page)
        self.assertIn("独有 0 篇 · 重叠 1 篇", page)
        self.assertIn("筛选保留 2 篇 · 未导入 1 条", page)
        self.assertNotIn(first.name, page)
        self.assertIn("3 份书目", page)

    def test_library_batch_validates_every_file_before_using_records(self):
        first = self.source("enw", "%0 Journal Article\n%T Optical sensor A\n%R 10.5555/one\n")
        bad = self.source("xml", "<xml><records>")
        for files, number in (((first, bad), 2), ((bad, first), 1)):
            out = self.root / f"invalid-{number}"
            with self.assertRaisesRegex(ValueError, f"第 {number} 份"):
                self.run_import(files[0], out, "--from-library", str(files[1]))
            self.assertFalse((out / "raw_records.json").exists())
            manifest = json.loads((out / "run_manifest.json").read_bytes())
            self.assertEqual(manifest["status"], "failed")
        missing = self.root / "absent.ris"
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            self.run_import(missing, self.root / "missing", "--from-library", str(first))

    def test_library_batch_obeys_total_limits_and_counts_duplicates_once_per_file(self):
        line = "TY  - JOUR\nTI  - Optical sensor\nDO  - 10.5555/one\nER  -\n"
        first = self.source("ris", line * 2)
        second = self.root / "later.ris"
        second.write_text(line, encoding="utf8")
        total = sum(p.stat().st_size for p in (first, second))
        opts = ("--from-library", str(second))
        for key, limit in (("MAX_ENTRIES", 2), ("MAX_LIBRARY_BYTES", total - 1)):
            with patch("litsearch.library_import." + key, limit), self.assertRaises(ValueError):
                self.run_import(first, self.root / key, *opts)
        out = self.root / "at-limit"
        with patch("litsearch.library_import.MAX_LIBRARY_BYTES", total), patch("litsearch.library_import.MAX_ENTRIES", 3):
            result = self.run_import(first, out, *opts)
        self.assertEqual((result["raw"], result["deduplicated"]), (3, 1))
        info = json.loads((out / "run_manifest.json").read_bytes())["input"]
        self.assertEqual([x["shared"] for x in info["files"]], [1, 1])
        self.assertEqual([x["exclusive"] for x in info["files"]], [0, 0])
        with (out / "library_records.csv").open(encoding="utf-8-sig", newline="") as f:
            self.assertEqual({(r["文件序号"], r["文件内序号"], r["来源范围"]) for r in csv.DictReader(f)},
                             {("1", "1", "重叠"), ("1", "2", "重叠"), ("2", "1", "重叠")})

    def test_file_order_does_not_decide_the_issue_and_the_original_values_stay_visible(self):
        first = self.root / "a.ris"
        second = self.root / "b.ris"
        text = ("TY  - JOUR\nTI  - Optical sensor\nDO  - 10.5555/one\nIS  - {issue}\n"
                "SP  - {pages}\nPB  - {publisher}\nER  -\n")
        first.write_text(text.format(issue="4", pages="21–24", publisher="Company"), encoding="utf8")
        second.write_text(text.format(issue="1", pages="21--24", publisher=""), encoding="utf8")
        selected = []
        for n, (a, b) in enumerate(((first, second), (second, first))):
            out = self.root / f"reversed-{n}"
            x = self.run_import(a, out, "--from-library", str(b))
            merged, = json.loads((out / "all_screened_records.json").read_bytes())
            self.assertEqual((x["deduplicated"], x["review_ready"]), (1, 0))
            self.assertEqual(merged["publisher"], "Company")
            selected.append(merged["issue"])
            self.assertEqual(x["status"], "completed_with_warnings")
            self.assertIn("library_field_changes.csv", (out / "review_overview.html").read_text("utf8"))
            with (out / "library_field_changes.csv").open(encoding="utf-8-sig", newline="") as f:
                rows = list(csv.DictReader(f))
            self.assertEqual(len(rows), 2)
            self.assertEqual({r["核对项"] for r in rows}, {"期"})
            self.assertEqual({r["书目原值"] for r in rows}, {"1", "4"})
            with (out / "library_records.csv").open(encoding="utf-8-sig", newline="") as f:
                self.assertEqual({r["合并组"] for r in rows}, {r["合并组"] for r in csv.DictReader(f)})
            self.assertEqual({r["文件序号"] for r in rows}, {"1", "2"})
        self.assertEqual(selected[0], selected[1])

    def test_identical_files_are_not_counted_as_independent_proof(self):
        book = self.source("enw", "%0 Journal Article\n%T Sensor\n%R 10.5555/one\n")
        other = self.root / "copy.enw"
        other.write_bytes(book.read_bytes())
        out = self.root / "identical"
        summary = self.run_import(book, out, "--from-library", str(other))
        self.assertEqual((summary["raw"], summary["deduplicated"], summary["review_ready"]), (2, 1, 0))
        info = json.loads((out / "run_manifest.json").read_bytes())["input"]
        self.assertEqual(info["files"][1]["duplicate_of"], 1)
        self.assertIn("内容完全相同", (out / "review_overview.html").read_text("utf8"))
        self.assertFalse((out / "library_field_changes.csv").exists())

    def test_import_verify_review_export_and_recheck_notices_end_to_end(self):
        """Only synthetic registry responses and decisions, no external service."""
        from tests.test_v3_adversarial import DOI, RegistryClient

        title = "Calibrating an optical sensor in a dark room"
        reference = f"TY  - JOUR\nTI  - {title}\nDO  - {DOI}\nAU  - Smith, Anne\nER  -\n"
        path = self.source("ris", reference + "TY  - GEN\nTI  - Sensor without identifiers\nER  -\n")

        class Registry(RegistryClient):
            def get_json(self, url):
                data = super().get_json(url)
                if "api.crossref.org/works/" in url:
                    data["message"].update({
                        "container-title": ["Journal of Test Optics"], "volume": "4", "issue": "7",
                        "article-number": "e0721", "publisher": "Optics & Signals",
                        "ISSN": ["0028-0836", "1476-4687"],
                        "page": "101-112", "author": [{"family": "Smith", "given": "Anne", "suffix": "Jr."},
                                                       {"name": "Optics and Sensors, Inc."}],
                    })
                elif "api.crossref.org" not in url:
                    data["resultList"]["result"][0]["abstractText"] = (
                        "The optical sensor recorded a clear signal in the dark room."
                    )
                return data

        def run(name, *options, **flags):
            out = self.root / name
            parser = cli.build_parser()
            args = parser.parse_args([
                "--from-library", str(path), "--keyword", "optical sensor", "--keyword", "sensor",
                "--out-dir", str(out), "--pdf-dir", str(self.root / "pdf"), "--cache-dir", str(self.root / ("cache-" + name)),
                "--verify-online", *options,
            ])
            cli._validate_args(parser, args)
            client = Registry(title=title, **flags)
            with patch("litsearch.cli.HttpClient", return_value=client):
                result = cli.run(args)
            self.assertGreaterEqual(client.calls, 3)
            return out, result

        first, counts = run("initial")
        self.assertEqual((counts["raw"], counts["identity_verified"], counts["review_ready"]), (2, 1, 0))
        payload = json.loads((first / "review_decisions.template.json").read_bytes())
        cards = json.loads((first / "evidence_cards.json").read_bytes())
        checked, = (r for r in cards if r["cards"])
        for d in payload["decisions"]:
            d.update(decision="include", reviewer="Synthetic reviewer", reason="Only for this test",
                     claims=[{"kind": "qualitative", "text": "The sensor recorded a signal.",
                              "evidence_ids": [checked["cards"][0]["id"]]}])
        decisions = self.root / "decisions.json"
        decisions.write_text(json.dumps(payload), encoding="utf8")
        reviewed, counts = run("reviewed", "--review-decisions", str(decisions))
        self.assertEqual(counts["review_ready"], 1)
        for name in REFERENCE_FILES:
            row, = read_library(reviewed / name)[0]
            self.assertEqual((row.title, row.doi, row.year), (title, DOI, "2025"))
            self.assertEqual(row.authors, ["Smith, Anne, Jr.", "Optics and Sensors,, Inc."])
            self.assertEqual((row.journal, row.volume, row.issue, row.pages),
                             ("Journal of Test Optics", "4", "7", "101-112"))
            self.assertEqual((row.article_number, row.publisher), ("e0721", "Optics & Signals"))
            self.assertEqual(row.standard_numbers, ["0028-0836", "1476-4687"])
            self.assertEqual(row.review_status, "pending")
            self.assertNotIn("Synthetic reviewer", (reviewed / name).read_text("utf8"))
        from litsearch.library_check import compare_files
        source = reviewed / "review_references.xml"
        returned = self.root / "returned.xml"
        returned.write_text(source.read_text("utf8").replace("<record>", "<record><rec-number>265</rec-number>"),
                            encoding="utf8")
        out = self.root / "word"
        result = compare_files(source, returned, out, endnote_citations=True)
        self.assertEqual(result["endnote_citations"]["written"], 1)
        self.assertIn("{Smith, 2025 #265}", (out / "endnote_citations.csv").read_text("utf-8-sig"))
        self.assertNotIn("265", (out / "library_check.html").read_text("utf8"))
        for flag in ("updates_fail", "correction", "retract"):
            out, counts = run(flag, "--review-decisions", str(decisions), **{flag: True})
            self.assertEqual(counts["review_ready"], 0)
            for name in REFERENCE_FILES:
                self.assertNotIn(title, (out / name).read_text("utf8"))

    def test_round_trip_all_managers(self):
        write_references(self.root, [SAMPLE, dict(SAMPLE, pmid="200", doi="", pages="e715")])
        for filename in REFERENCE_FILES:
            with self.subTest(filename=filename):
                records, info, issues = read_library(self.root / filename)
                self.assertEqual(len(records), 2)
                self.assertEqual(issues, [])
                self.assertEqual(info["entries"], 2)
                for key in SAMPLE.keys() - {"publication_types"}:
                    self.assertEqual(getattr(records[0], key), SAMPLE[key], key)
                self.assertIn("Journal Article", records[0].publication_types)
                self.assertEqual((records[1].pmid, records[1].doi, records[1].pages), ("200", "", "e715"))

    def test_bibtex_preserves_literals_and_corporate_author_groups(self):
        path = self.source("bib", r"""@article{first,
            Title = {{Optical} sensor \& 10\textsuperscript{2}\% {UV}},
            AUTHOR = {M{\"u}ller, Nina and {Research and Development} and {Company, Inc.}},
            Year = 2024, PMID = {3456}, pages = {e33--e39},
            DOI = {10.1234/Optics\_v1%3f\#ref}, file = {DONOTCOPY}, note = {DONOTCOPY}
        }""")
        records, _, _ = read_library(path)
        row, = records
        self.assertEqual(row.title, "Optical sensor & 10²% UV")
        self.assertEqual(row.doi, "10.1234/optics_v1%3f#ref")
        self.assertEqual(row.pmid, "3456")
        self.assertEqual(row.authors, ["Müller, Nina", "Research and Development,", "Company,, Inc."])
        self.assertEqual(row.pages, "e33-e39")
        self.assertNotIn("DONOTCOPY", str(row))
        with patch.dict(sys.modules, {"bibtexparser": None}), self.assertRaisesRegex(ValueError, "bibtex"):
            read_library(path)

    def test_bibtex_greek_qualifiers_prevent_false_merges_and_keyword_misses(self):
        from litsearch.core import keyword_hits, merge_records
        from litsearch.library_import import LibraryKeywordHints, read_libraries
        from litsearch.topics import keyword_topic
        path = self.source("bib", r"""
            @article{a, title={Analysis of {\textalpha}-arbutin}, year=2024, author={Han, Lu},
                     journal={Synthetic series}, abstract={$\Updelta$ signal}, keywords={\upalpha-arbutin}}
            @article{b, title={Analysis of {\textbeta}-arbutin}, year=2024, author={Han, Lu},
                     journal={Synthetic series}, abstract={$\upmu$ probe}, keywords={$\upbeta$-arbutin}}
            """)
        hints = LibraryKeywordHints(("α-arbutin", "β-arbutin"))
        rows, info, issues = read_libraries([path], keyword_hints=hints)
        self.assertEqual([r.title for r in rows], ["Analysis of α-arbutin", "Analysis of β-arbutin"])
        self.assertEqual([r.abstract for r in rows], ["Δ signal", "μ probe"])
        self.assertEqual(hints.by_entry, {(1, 1): ("α-arbutin",), (1, 2): ("β-arbutin",)})
        self.assertEqual((info["imported"], issues), (2, []))
        for order in (rows, rows[::-1]):
            result = merge_records(order, keyword_topic(["β-arbutin"]))
            self.assertEqual(len(result), 2)
            self.assertEqual([r.title for r in result if r.relevance_status != "out_of_scope"],
                             ["Analysis of β-arbutin"])
        self.assertEqual(keyword_hits(["α-arbutin"], rows[1].title), [])

    def test_bibtex_greek_commands_are_exact_tokens_and_preserve_existing_latex(self):
        path = self.source("bib", r"""@article{g,
            title={\textGamma{} vs \upgamma{} vs $\gamma$ and \textOmega{} vs \upomega},
            abstract={\textmu{}m \textbetaExtra{} sample},
            doi={10.1234/textbeta}, note={\textbeta DONOTCOPY}
        }""")
        rows, _, _ = read_library(path)
        row, = rows
        self.assertEqual(row.title, "Γ vs γ vs γ and Ω vs ω")
        self.assertIn("µm", row.abstract)
        self.assertNotIn("β", row.abstract)
        self.assertEqual(row.doi, "10.1234/textbeta")
        self.assertNotIn("DONOTCOPY", str(row))

    def test_bibtex_numeric_subscripts_are_searchable_in_explicit_math_only(self):
        from litsearch.core import keyword_hits, title_key
        from litsearch.library_import import LibraryKeywordHints, read_libraries
        path = self.source("bib", r"""
            @article{a,title={B$_{12}$ in H$_2$O},abstract={$\mathrm{CO}_{2}$ or \(Co_3O_4\)},
                     keywords={\ensuremath{IC_{50}}},doi={10.1234/sample_2}}
            @article{b,title={$C_6H_{12}O_6$ and B\textsubscript{5}}}
            @article{c,title={Sample\_2 and CO_2, fee \$CO\_2\$}}
            @article{d,title={10$_2$ and x$_n$ with $15 and $5}}
            @article{e,title={H$_2 and an unfinished expression}}
        """)
        hints = LibraryKeywordHints(("IC50", "IC5"))
        rows, info, issues = read_libraries([path], keyword_hints=hints)
        self.assertEqual((info["imported"], issues), (5, []))
        self.assertEqual(hints.by_entry, {(1, 1): ("IC50",)})
        self.assertEqual(rows[0].title, "B₁₂ in H₂O")
        self.assertEqual(rows[0].doi, "10.1234/sample_2")
        self.assertEqual(title_key(rows[0].abstract), title_key("CO2 or Co3O4"))
        terms = ["H2O", "B12", "Co3O4", "CO2", "CO", "B1"]
        self.assertEqual(keyword_hits(terms, rows[0].title, rows[0].abstract), terms[:4])
        self.assertEqual(rows[1].title, "C₆H₁₂O₆ and B₅")
        self.assertEqual(rows[2].title, "Sample_2 and CO_2, fee $CO_2$")
        self.assertFalse(keyword_hits(["CO2", "Sample2"], rows[2].title))
        self.assertEqual(rows[3].title, "10$_2$ and x$_n$ with $15 and $5")
        self.assertEqual(rows[4].title, "H$_2 and an unfinished expression")

    def test_bibtex_will_not_include_macro_names_or_duplicates_as_real_titles(self):
        for text in ("@article{a, title={one}, Title={two}}", "@article{a, title={one}}\n@book{a, title={two}}",
                     "@book{a, title={abc} # {def}}", '@book{a, title="abc" # "def"}',
                     "@book{a, title={{A}}#macro#{B}}",
                     "@string{mytitle={value}}\n@article{x,title=mytitle}"):
            with self.subTest(text=text), self.assertRaises(ValueError):
                read_library(self.source("bib", text))

    def test_jabref_can_save_multiple_imports_without_citation_keys(self):
        data = """@Article{,
              title = {One}, doi = {10.1234/one}
            }
            @Article{x, title={Two}, doi={10.1234/two}}
            @Book{, title={Three}, doi={10.1234/three}}
            @Comment{jabref-meta: databaseType:bibtex;}
        """
        rows, info, _ = read_library(self.source("bib", data))
        self.assertEqual([r.title for r in rows], ["One", "Two", "Three"])
        self.assertEqual(info["imported"], 3)
        self.assertEqual(rows[-1].source_ids, ["bibtex:3"])
        for bad in ("@Book{,title={Four},title={Five}}", "@article{x,title={Repeated key}}"):
            with self.assertRaises(ValueError):
                read_library(self.source("bib", data + "\n" + bad))

    def test_bibtex_literal_hash_and_top_level_site_are_metadata_not_an_attachment(self):
        text = r"""@misc{a, title={Test #3 with "quoted" text}, howpublished={https://example.org/}}
        @misc{b, title="Optical {UV} #2", howpublished={https://example.org/?token=PRIVATE}}
        @misc{c, title={{Optical sensor}}, howpublished={file:///PRIVATE}}
        @misc{d, title={Optical sensor}, howpublished={https://PRIVATE@example.com/}}
        @misc{e, title={Optical sensor}, howpublished={http://127.0.0.1/}}
        """
        rows, _, _ = read_library(self.source("bib", text))
        self.assertEqual([r.journal for r in rows], ["https://example.org/", "", "", "", ""])
        self.assertNotIn("PRIVATE", str(rows))
        self.assertEqual(rows[0].title, 'Test #3 with "quoted" text')
        self.assertEqual(rows[1].title, "Optical UV #2")
        self.assertTrue(all(not r.url and not r.pdf_urls for r in rows))

    def test_rich_text_multiple_styles_and_numeric_reference_type(self):
        xml = XML.replace(' name="Journal Article"', '').replace(
            '<style face="superscript">2</style>', '<style face="bold,superscript"><b>−3</b></style>'
        ).replace("Ω", 'H<style face="italic subscript">2</style>O')
        row, = read_library(self.source("xml", xml))[0]
        self.assertEqual(row.title, "Optical sensor 10⁻³% & H₂O")
        self.assertEqual(row.publication_types, ["Journal Article"])

    def test_ris_submission_dates_never_supply_or_override_publication_year(self):
        prefix = "TY  - JOUR\nTI  - Optical film\n"
        history = "PY  - 2022/12/31/received\nPY  - 2023/02/05/Accepted\n"
        for extra, year in (("PY  - 2024/05/21\n", "2024"), ("Y1  - 2024\n", "2024"),
                            ("DA  - 2025/03/02\n", "2025"), ("", "")):
            with self.subTest(extra=extra):
                row, = read_library(self.source("ris", prefix + extra + history + "ER  -\n"))[0]
                self.assertEqual(row.year, year)

        for tag in ("PY", "Y1", "DA"):
            text = prefix + f"{tag}  - 2021/9/13/received\nER  -\n"
            row, = read_library(self.source("ris", text))[0]
            self.assertEqual(row.year, "")
            conflict = prefix + f"{tag}  - 2020\n{tag}  - 2021/09/13/published\nER  -\n"
            with self.assertRaises(ValueError):
                read_library(self.source("ris", conflict))

    def test_year_range_is_not_silently_reduced_to_its_first_year(self):
        for ext, text in (("xml", XML.replace("2024", "2024–2025")),
                          ("ris", RIS.replace("2024/12/31", "2024/2025")),
                          ("enw", "%0 Journal Article\n%T Sensor\n%D 2024/12/31 to 2025/01/01\n")):
            with self.subTest(ext=ext):
                row, = read_library(self.source(ext, text))[0]
                self.assertEqual(row.year, "2024/2025")
        row, = read_library(self.source("ris", RIS.replace("2024/12/31", "2024/01/01 to 2024/12/31")))[0]
        self.assertEqual(row.year, "2024")

    def test_jabref_xml_retains_explicit_issns_and_deduplicates_the_shared_field(self):
        tags = ("<issn><style>0028-0836</style></issn><issn>1476-4687</issn>"
                "<isbn>00280836; 978-0-123-45678-9</isbn><issn>DONOTCOPY</issn>")
        row, = read_library(self.source("xml", XML.replace("<notes>", tags + "<notes>")))[0]
        self.assertEqual(row.standard_numbers, ["0028-0836", "1476-4687", "978-0-123-45678-9"])
        self.assertNotIn("DONOTCOPY", str(row))

    def test_media_labels_preserve_both_issns_across_exports(self):
        pair = "1532-1827 (Electronic) 0007-0920 (Linking)"
        xml = pair.replace(") ", ")&#xD;")
        for ext, body in (
            ("xml", XML.replace("<notes>", f"<isbn><style>{xml}</style></isbn><notes>")),
            ("bib", "@article{a, title={Optics}, isbn={" + pair + "}}"),
            ("ris", "TY  - JOUR\nTI  - Optics\nSN  - " + pair + "\nSN  - 15321827 (Online)\nER  -\n"),
            ("enw", "%0 Journal Article\n%T Optics\n%@ " + pair.replace("Linking", "Print") + "\n"),
        ):
            with self.subTest(ext=ext):
                row, = read_library(self.source(ext, body))[0]
                self.assertEqual(row.standard_numbers, ["1532-1827", "0007-0920"])

    def test_serial_labels_never_turn_private_text_or_arbitrary_numbers_into_issns(self):
        from litsearch.core import standard_numbers

        self.assertEqual(standard_numbers(["ISSN: 1234-567x (print); 0028-0836 (ONLINE)"]),
                         ["1234-567x", "0028-0836"])
        for raw in ("1234-567X (unknown)", "1234-567X (Print) local/notes.pdf",
                    "file:///data/1234-5678 (Online)", "1234-5678 (Electronic) 12 (Linking)",
                    "1234567890 (Linking)", "ISBN: 1234-5678 (Print)"):
            with self.subTest(raw=raw):
                self.assertEqual(standard_numbers([raw]), [])

    def test_custom_article_field_does_not_copy_attachment_paths(self):
        for value in ("private/notes123.pdf", "private/data7", "dir9/../data", "local001.pdf",
                      r"home\private\copy42.txt", "0123-4567/data9.zip", "record01..pdf"):
            with self.subTest(value=value):
                for ext, body in (("xml", XML.replace("<notes>", f"<custom7>{value}</custom7><notes>")),
                                  ("ris", f"TY  - JOUR\nTI  - Sensor\nC7  - {value}\nER  - \n"),
                                  ("enw", f"%0 Journal Article\n%T Sensor\n%] {value}\n")):
                    rows, _, issues = read_library(self.source(ext, body))
                    self.assertEqual(issues, [])
                    self.assertEqual(rows[0].article_number, "")
                    self.assertNotIn(value, str(rows))
        for number in ("0300-9831/a000762", "ab.197425162", "s75", "A-2022-102"):
            rows, _, _ = read_library(self.source("ris", f"TY  - JOUR\nTI  - Sensor\nC7  - {number}\nER  - \n"))
            self.assertEqual(rows[0].article_number, number)

    def test_endnote_tagged_file_import_is_offline_and_ignores_private_fields(self):
        data = """%0 Journal Article
%A 蔡, 明
%A Lee, Robin
%T Optical sensor for
   transparent samples
%D 2025
%J Journal of Optics
%V 24
%N 5
%P 31-35
%] e031
%@ 0028-0836
%I Optics Press
%R 10.1234/tagged+v1
%M 12345
%~ PubMed
%X Synthetic sensor with 99% confidence.
%> DONOTCOPY
     DONOTCOPY
%Z DONOTCOPY
%< DONOTCOPY
%U https://example.invalid/?token=DONOTCOPY

%0 Book Section
%B Synthetic Collection
%@ 978-0-306-40615-7
%] PRIVATE-847
%T Sensor Handbook
%R https://doi.org/10.1234/tagged%23section"""
        path = self.source("ENW", data.replace("\n", "\r\n"), "utf-8-sig")
        rows, info, issues = read_library(path)
        self.assertEqual((info["format"], info["entries"], issues), ("endnote_tagged", 2, []))
        first, second = rows
        self.assertEqual(first.authors, ["蔡, 明", "Lee, Robin"])
        self.assertEqual(first.title, "Optical sensor for transparent samples")
        self.assertEqual(first.abstract, "Synthetic sensor with 99% confidence.")
        self.assertEqual((first.publisher, first.standard_numbers, first.article_number),
                         ("Optics Press", ["0028-0836"], "e031"))
        self.assertEqual(second.standard_numbers, ["978-0-306-40615-7"])
        self.assertEqual(second.article_number, "")
        self.assertNotIn("PRIVATE", str(rows))
        self.assertEqual((first.pmid, first.doi, first.volume, first.issue, first.pages),
                         ("12345", "10.1234/tagged+v1", "24", "5", "31-35"))
        self.assertEqual((second.publication_types, second.journal, second.doi),
                         (["Book Section"], "Synthetic Collection", "10.1234/tagged#section"))
        self.assertNotIn("DONOTCOPY", str(rows))
        out = self.root / "tagged"
        result = self.run_import(path, out)
        self.assertEqual((result["raw"], result["review_ready"]), (2, 0))
        self.assertIn("文献库文件中有 2 条", (out / "review_overview.html").read_text("utf8"))
        self.assertNotIn("DONOTCOPY", (out / "raw_records.json").read_text("utf8"))

    def test_endnote_tagged_no_cross_record_spill(self):
        for text in ("%T Test", "%0\n%T Test", "%0 Journal Article\n%T Good\n%<private",
                     "%0 Journal Article\n%T Good\n\n%T Unattributed"):
            with self.subTest(text=text), self.assertRaises(ValueError):
                read_library(self.source("enw", text))
        text = "%0 Book\r%T One\r%0 Report\r%T Two\r%Z Private"
        self.assertEqual([r.title for r in read_library(self.source("enw", text, "utf-16"))[0]], ["One", "Two"])

    def test_single_value_conflicts_only_skip_the_affected_record(self):
        first = "TY  - JOUR\nTI  - First\n"
        good = ("TY  - JOUR\nTI  - Second\nPY  - 2024\nY1  - 2023/12\nDA  - 2025/01\n"
                "AU  - Li, Ming\nAU  - Smith, Ann\nSN  - 0028-0836\nSN  - 1476-4687\nER  -\n")
        for tag in ("PY", "VL", "IS", "SP", "EP", "C7"):
            with self.subTest(tag=tag):
                ris = first + f"{tag}  - 2023\n{tag}  - 2024\nER  -\n" + good
                records, info, issues = read_library(self.source("ris", ris))
                self.assertEqual((info["entries"], info["skipped"]), (2, 1))
                self.assertEqual(issues[0]["文件内序号"], 1)
                self.assertNotIn("2023", issues[0]["未导入原因"])
                self.assertEqual((records[0].title, records[0].year), ("Second", "2024"))
                self.assertEqual(len(records[0].authors), 2)
                self.assertEqual(len(records[0].standard_numbers), 2)
        tagged = "%0 Journal Article\n%T First\n%D 2021\n%D 2024\n\n%0 Journal Article\n%T Second\n%D 2025\n"
        records, info, _ = read_library(self.source("enw", tagged))
        self.assertEqual((records[0].title, info["skipped"]), ("Second", 1))
        for tag in ("Y1", "DA", "JO"):
            # Print year and an online date can disagree. Conflicting copies of
            # the same date still need review even with a preferred field.
            ris = first + "PY  - 2024\nJF  - Full title\n" + f"{tag}  - 2021\n{tag}  - 2022\nER  -\n" + good
            with self.subTest(secondary=tag):
                records, info, _ = read_library(self.source("ris", ris))
                self.assertEqual((records[0].title, info["skipped"]), ("Second", 1))

    def test_malformed_rows_are_counted_without_hiding_good_records(self):
        bad = (RIS + RIS.replace("ER  -", "DO  - 10.1000/conflict\nER  -") +
               "TY  - JOUR\nAU  - DONOTCOPY\nER  -\n" +
               RIS.replace("DOI:10.1234/Sensor#one", "invalid") + RIS)
        out = self.root / "partial"
        report = self.run_import(self.source("ris", bad), out)
        self.assertEqual((report["raw"], report["deduplicated"]), (2, 1))
        manifest = json.loads((out / "run_manifest.json").read_bytes())
        self.assertEqual(manifest["status"], "completed_with_warnings")
        self.assertEqual(manifest["input"]["entries"], 5)
        self.assertEqual(manifest["input"]["skipped"], 3)
        with (out / "library_import_issues.csv").open(encoding="utf-8-sig", newline="") as f:
            self.assertEqual([r[0] for r in list(csv.reader(f))[1:]], ["2", "3", "4"])
        self.assertIn("library_import_issues.csv", (out / "review_overview.html").read_text("utf8"))

    def test_tagged_record_boundaries_agree_with_universal_newlines(self):
        from litsearch.pubmed_text import tagged_lines

        block = "Q" * 16_383 + "\r\n\r\nA\x85B\u2028C\u2029D\vE\fF\n\rG\r"
        for ending in ("", "\r", "\n", "\r\n", "\n\r", "end"):
            text = block * 17 + ending
            expected = [s.rstrip("\n") for s in io.StringIO(text, newline=None)]
            self.assertEqual([s.rstrip("\n") for s in tagged_lines(text)], expected)

    def test_large_tagged_files_preserve_physical_lines_without_a_second_full_text_buffer(self):
        examples = {
            "ris": ("TY  - JOUR", "N1  - ", "TI  - ", "DO  - 10.1234/demo\r\nER  -"),
            "enw": ("%0 Journal Article", "%Z ", "%T ", "%R 10.1234/demo\r\n"),
            "nbib": ("PMID- 12345", "AD  - ", "TI  - ", "AID - 10.1234/demo [doi]\r\n"),
        }
        for kind, (start, note, title, tail) in examples.items():
            with self.subTest(kind=kind):
                # Place the CR and LF on opposite sides of a block boundary.
                text = (start + "\r" + note).ljust(16_383, "x") + "\r\n"
                text += note + "私" * 270_000 + "\u2028" + title + "PRIVATE\x85" + title + "HIDDEN\r"
                text += title + "Calibrated optical test\n" + tail
                path = self.source(kind, text, "utf-16")
                with patch("io.StringIO", side_effect=AssertionError("whole tagged input copied")):
                    records, info, issues = read_library(path)
                self.assertEqual(issues, [])
                self.assertEqual([r.title for r in records], ["Calibrated optical test"])
                self.assertEqual(info["sha256"], hashlib.sha256(path.read_bytes()).hexdigest())
                with self.assertRaisesRegex(ValueError, "第 7 行"):
                    read_library(self.source(kind, text + "\nBAD"))

    def test_text_exports_require_a_tagged_record_and_keep_the_original_format(self):
        enw = "%0 Journal Article\n%T Optical sensor\n%A 李, 明\n%R 10.1234/lens\n%Z DONOTCOPY\n"
        for kind, body in (("ris", RIS), ("enw", enw)):
            for encoding in ("utf-8", "utf-8-sig", "utf-16"):
                with self.subTest(format=kind, encoding=encoding):
                    contents = ("\n  \n" + body).replace("\n", "\r\n")
                    reference = self.source(kind, contents, encoding)
                    text = self.source("TXT", contents, encoding)
                    self.assertEqual(read_library(text), read_library(reference))
                    with self.assertRaisesRegex(ValueError, "XML"):
                        read_library(text, endnote_numbers=[])
        for text in ("普通笔记\n" + RIS, XML, "@article{a,title={Demo}}", "%Title\n", "TY -\n", "  "):
            with self.assertRaises(ValueError):
                read_library(self.source("txt", text))

    def test_mixed_exports_cannot_turn_private_fields_into_abstract_continuations(self):
        enw = "%0 Journal Article\n%T Sensor\n%X Safe\n"
        ris = "TY  - JOUR\nTI  - Sensor\nAB  - Safe\n"
        for ext, content in (
            ("enw", enw + RIS), ("enw", enw + "L1  - file:///DONOTCOPY.pdf\n"),
            ("ris", ris + enw + "%Z DONOTCOPY\nER  -\n"), ("ris", ris + "  L1  - file:///DONOTCOPY\nER  -\n"),
            ("enw", enw + "\ufeff" + RIS), ("ris", ris + "\ufeff" + enw + "ER  -\n"),
            ("ris", ris + XML + "\nER  -\n"), ("enw", enw + "@article{a,\nfile={DONOTCOPY}}\n"),
        ):
            for suffix in (ext, "txt"):
                with self.subTest(ext=ext, suffix=suffix), self.assertRaises(ValueError) as caught:
                    read_library(self.source(suffix, content))
                self.assertNotIn("DONOTCOPY", str(caught.exception))
        # A percent sign in a wrapped abstract is not an EndNote field.
        records, _, _ = read_library(self.source("ris", ris + "  % of samples\nER  -\n"))
        self.assertEqual(records[0].abstract, "Safe % of samples")

    def test_malformed_private_tags_do_not_extend_abstracts_or_keyword_fields(self):
        from litsearch.library_import import LibraryKeywordHints, read_libraries
        for tag in ("N1  -PRIVATE", "l1  - file:///PRIVATE", "L2\t-PRIVATE", " n1  - PRIVATE",
                    " KW   - PRIVATE", "RN  -PRIVATE", "U2  -PRIVATE", "ur   -PRIVATE",
                    "L1\u00a0\u00a0- PRIVATE", "%ZPRIVATE", "%K PRIVATE", "%<PRIVATE", "%>PRIVATE"):
            for ext, start, end in (("ris", "TY  - JOUR\nTI  - Example\nAB  - Text\n", "\nER  -\n"),
                                    ("ris", "TY  - JOUR\nTI  - Example\nKW  - Tag\n", "\nER  -\n"),
                                    ("enw", "%0 Journal Article\n%T Example\n%X Text\n", "\n")):
                with self.subTest(tag=tag, ext=ext, start=start):
                    path = self.source(ext, start + tag + end)
                    hints = LibraryKeywordHints(("private",))
                    if ext == "enw" and tag == "%K PRIVATE":
                        # A valid EndNote keyword is allowed here, but never in the abstract.
                        rows, _, errors = read_libraries([path], keyword_hints=hints)
                        self.assertEqual((rows[0].abstract, errors), ("Text", []))
                        self.assertEqual(hints.by_entry, {(1, 1): ("private",)})
                        continue
                    with self.assertRaises(ValueError) as caught:
                        read_libraries([path], keyword_hints=hints)
                    self.assertNotIn("PRIVATE", str(caught.exception))
                    self.assertEqual(hints.checked, 0)
        normal = "TY  - JOUR\nTI  - Example\nAB  - Markers\nN1-methyl\nL1-regularized\n% of data\nER  -\n"
        row, = read_library(self.source("ris", normal))[0]
        self.assertEqual(row.abstract, "Markers N1-methyl L1-regularized % of data")

    def test_ris_lone_or_conflicting_end_page_never_invents_a_page_range(self):
        entries = ["EP  - 91", "SP  - 14-21\nEP  - 23", "SP  - e1-e8, e12\nEP  - e13",
                   "SP  - 55\nEP  - Not Available", "SP  - S11\nEP  - S17", "SP  - 5–20\nEP  - 20"]
        source = self.source("txt", "".join(
            f"TY  - JOUR\nTI  - Sensor {i}\nDO  - 10.5555/fixture.{i}\n{entry}\nER  -\n"
            for i, entry in enumerate(entries)))
        out = self.root / "page-checks"
        summary = self.run_import(source, out)
        self.assertEqual((summary["raw"], summary["library_skipped"], summary["review_ready"]), (6, 0, 0))
        self.assertEqual(summary["status"], "completed_with_warnings")
        raw = json.loads((out / "raw_records.json").read_bytes())
        self.assertEqual([r["pages"] for r in raw], ["", "14-21", "e1-e8, e12", "55", "S11-S17", "5–20"])
        with (out / "library_field_checks.csv").open(encoding="utf-8-sig", newline="") as f:
            checks = list(csv.DictReader(f))
        self.assertEqual(sorted(r["文件内序号"] for r in checks), ["1", "2", "3", "4"])
        self.assertEqual({r["核对项"] for r in checks}, {"RIS 页码"})

    def test_internal_field_conflicts_are_findable_by_file_and_record_without_dropping_candidates(self):
        plain = "TY  - JOUR\nTI  - Sensor A\nAU  - Li, Ming\nA1  - Li,   Ming\nDO  - 10.1111/a\nER  -\n"
        other = plain.replace("Sensor A", "Sensor B").replace("1111/a", "1111/b").replace("Li,   Ming", "Zhao, X")
        a = self.source("ris", plain)
        b = self.source("txt", plain + other)
        out = self.root / "conflicts"
        result = self.run_import(a, out, "--from-library", str(b))
        self.assertEqual((result["raw"], result["library_skipped"], result["review_ready"]), (3, 0, 0))
        with (out / "library_field_checks.csv").open(encoding="utf-8-sig", newline="") as f:
            row, = list(csv.DictReader(f))
        self.assertEqual((row["文件序号"], row["文件内序号"]), ("2", "2"))
        self.assertIn("A1", row["需要核对"])
        self.assertNotIn("Zhao", str(row))
        self.assertIn("library_field_checks.csv", (out / "review_overview.html").read_text("utf8"))

    def test_internal_xml_checks_also_appear_on_a_single_file_screen(self):
        source = XML.replace('name="Journal Article">17', 'name="Journal Article">6')
        out = self.root / "xml-fields"
        result = self.run_import(self.source("xml", source), out)
        self.assertEqual(result["library_skipped"], 0)
        with (out / "library_field_checks.csv").open(encoding="utf-8-sig", newline="") as stream:
            rows = list(csv.DictReader(stream))
        self.assertIn(("1", "1", "XML 文献类型编号"),
                      {(row["文件序号"], row["文件内序号"], row["核对项"]) for row in rows})
        self.assertNotIn("DONOTCOPY", str(rows))

    def test_unsupported_or_incomplete_files_fail_closed(self):
        invalid = [
            ("enl", XML), ("xml", "<other><record/></other>"), ("xml", "<xml><records>"),
            ("xml", '<!DOCTYPE xml [<!ENTITY file SYSTEM "file:///ignored">]>' + XML.split("\n", 1)[1]),
            ("xml", '<xml><records><record><titles><title> </title></titles></record></records></xml>'),
            ("ris", "TY  - JOUR\nTI  - unfinished\n"), ("ris", RIS + "TY  - GEN\n"),
            ("ris", "TY  - JOUR\n" + RIS), ("ris", "not a record"), ("ris", ""),
        ]
        for suffix, data in invalid:
            with self.subTest(suffix=suffix, size=len(data)), self.assertRaises(ValueError):
                read_library(self.source(suffix, data))
        with patch("litsearch.library_import.MAX_LIBRARY_BYTES", 60), self.assertRaises(ValueError):
            read_library(self.source("xml", XML))

    def test_id_only_title_checks_keep_each_source_and_actual_merge_numbers(self):
        def entry(name, doi="", author="Lee, C", year="2024"):
            return ("TY  - JOUR\nTI  - " + name + "\n"
                    + ("DO  - " + doi + "\n" if doi else "")
                    + ("AU  - " + author + "\n" if author else "")
                    + ("PY  - " + year + "\n" if year else "")
                    + "N1  - private note\nER  -\n")

        a = self.source("ris", entry("Light sensor", "10.1234/light") + entry("Light sensor")
                        + entry("Paper sensor", "10.1234/paper") + entry("A unique sensor")
                        + entry("Another sensor", year="2020") + entry("Hidden field", author=""))
        b = self.source("txt", entry("Light sensor", "10.1234/light") + entry("Paper sensor")
                        + entry("Paper sensor", "10.1234/two") + entry("Another sensor")
                        + entry("Hidden field", author=""))
        original = a.read_bytes(), b.read_bytes()
        out = self.root / "separated"
        result = self.run_import(a, out, "--from-library", str(b), "--merge-by-id-only")
        self.assertEqual((result["raw"], result["deduplicated"], result["review_ready"]), (11, 10, 0))
        manifest = json.loads((out / "run_manifest.json").read_bytes())
        self.assertEqual(manifest["input"]["title_checks"],
                         {"sets": 4, "records": 9, "source_rows": 10, "different_ids": 1})
        with (out / "library_title_checks.csv").open(encoding="utf-8-sig", newline="") as f:
            checks = list(csv.DictReader(f))
        with (out / "library_records.csv").open(encoding="utf-8-sig", newline="") as f:
            inputs = list(csv.DictReader(f))
        def key(r):
            return r["文件序号"], r["文件内序号"]

        expected = {key(r): r for r in inputs if r["题名"] != "A unique sensor"}
        self.assertEqual(len(checks), len(expected))
        self.assertEqual(set(map(key, checks)), set(expected))
        for row in checks:
            for field in ("合并组", "题名", "作者及顺序", "DOI", "保留为候选"):
                self.assertEqual(row[field], expected[key(row)][field])
        self.assertEqual([r["题名"] for r in checks[:3]], ["Light sensor"] * 3)
        self.assertEqual(len({r["合并组"] for r in checks[:3]}), 2)
        self.assertEqual(len({r["同题对照组"] for r in checks}), 4)
        hints = {r["题名"]: r["核对提示"] for r in checks}
        self.assertIn("多个 DOI", hints["Paper sensor"])
        self.assertIn("年份", hints["Another sensor"])
        self.assertIn("缺少", hints["Hidden field"])
        self.assertNotIn("private note", str(checks))
        page = (out / "review_overview.html").read_text("utf8")
        self.assertIn('href="library_title_checks.csv"', page)
        self.assertIn("4 组同题名线索", page)
        self.assertEqual(original, (a.read_bytes(), b.read_bytes()))

    def test_title_checks_are_absent_if_no_separated_title_needs_comparison(self):
        for mode, values in (("default", ("", "")), ("strict", ("10.1234/a", "10.1234/b"))):
            with self.subTest(mode=mode):
                a = self.source("ris", "".join("TY  - JOUR\nTI  - Sensor report\n"
                                               + ("DO  - " + doi + "\n" if doi else "")
                                               + "ER  -\n" for doi in values)
                                + "TY  - JOUR\nTI  - Only one sensor\nER  -\n")
                out = self.root / mode
                self.run_import(a, out, *(["--merge-by-id-only"] if mode == "strict" else []))
                self.assertFalse((out / "library_title_checks.csv").exists())
                self.assertNotIn("library_title_checks.csv", (out / "review_overview.html").read_text("utf8"))

    def test_id_only_requires_a_supported_input_and_survives_replay_of_raw_json(self):
        parser = cli.build_parser()
        for flags in ([], ["--from-discovery", str(self.root)]):
            error = io.StringIO()
            args = parser.parse_args(["--merge-by-id-only", *flags])
            with self.subTest(flags=flags), contextlib.redirect_stderr(error), self.assertRaises(SystemExit):
                cli._validate_args(parser, args)
            self.assertIn("--merge-by-id-only", error.getvalue())
        source = self.source("ris", "TY  - JOUR\nTI  - Optical sensor\nER  -\n" * 2)
        out = self.root / "strict"
        result = self.run_import(source, out, "--merge-by-id-only")
        self.assertEqual((result["raw"], result["deduplicated"], result["review_ready"]), (2, 2, 0))
        with (out / "review_queue.csv").open(encoding="utf-8-sig", newline="") as f:
            queue = list(csv.DictReader(f))
        self.assertEqual({row["合并组"] for row in queue}, {"1", "2"})
        self.assertTrue(all(row["合并依据"] == "单条" for row in queue))
        replay = self.root / "replay"
        args = parser.parse_args(["--from-json", str(out / "raw_records.json"), "--keyword", "sensor",
                                  "--merge-by-id-only", "--out-dir", str(replay), "--cache-dir", str(self.root / "cache"),
                                  "--pdf-dir", str(self.root / "pdf")])
        cli._validate_args(parser, args)
        with patch("litsearch.cli.HttpClient", side_effect=AssertionError):
            result = cli.run(args)
        self.assertEqual((result["raw"], result["deduplicated"], result["review_ready"]), (2, 2, 0))
        self.assertIn("单独保留 2 条", (replay / "review_overview.html").read_text("utf8"))

    def test_identifier_issues_distinguish_the_field_from_its_link_without_echoing_input(self):
        template = "TY  - JOUR\nTI  - Optical sensor\n{}ER  -\n"
        entries = [
            ("DO  - PRIVATE\n", "DOI 字段格式异常"),
            ("UR  - https://doi.org/PRIVATE\n", "DOI 网址格式异常"),
            ("DO  - 10.5555/a\nDO  - 10.5555/b\n", "多个不同 DOI"),
            ("DO  - 10.5555/a\nUR  - https://doi.org/10.5555/b\n", "DOI 字段与 DOI 网址"),
            ("AN  - PMID: 123\nUR  - https://pubmed.ncbi.nlm.nih.gov/321/\n", "PMID 字段与 PubMed 网址"),
        ]
        path = self.source("ris", "".join(template.format(data) for data, _ in entries) + template.format(""))
        records, info, issues = read_library(path)
        self.assertEqual((len(records), info["skipped"]), (1, len(entries)))
        for i, ((_, message), issue) in enumerate(zip(entries, issues, strict=True), 1):
            self.assertEqual(issue["文件内序号"], i)
            self.assertIn(message, issue["未导入原因"])
        self.assertNotIn("PRIVATE", str(issues))

    def test_input_flags_remain_exclusive_and_refresh_is_explicit(self):
        path = self.source("ris", RIS)
        for flags in (["--from-json", str(path)], ["--refresh-verification"], ["--source", "openalex"]):
            with self.subTest(flags=flags), contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                self.run_import(path, self.root / "flags", *flags)

    def test_pmid_needs_explicit_accession_source_and_doi_only_from_known_resolver(self):
        ris = (RIS.replace("AN  - 44444", "AN  - 44444\nDB  - PubMed") +
               "TY  - GEN\nTI  - Sensor\nUR  - https://doi.org/10.3456/Other%23x\nER  -\n")
        records, _, issues = read_library(self.source("ris", ris))
        self.assertFalse(issues)
        self.assertEqual(records[0].pmid, "44444")
        self.assertEqual(records[1].doi, "10.3456/other#x")

    def test_mixed_database_names_never_supply_implicit_pmid_in_any_format(self):
        for ext, record in (
            ("ris", "TY  - JOUR\nTI  - Lens\nDB  - PubMed\nDB  - Other\nAN  - 43210\nER  -\n"),
            ("enw", "%0 Journal Article\n%T Lens\n%~ Other\n%~ MEDLINE\n%M 43210\n"),
            ("xml", '<xml><records><record><ref-type name="Journal Article">17</ref-type>'
                    '<titles><title>Lens</title></titles><remote-database-name>Other</remote-database-name>'
                    '<remote-database-name>PubMed</remote-database-name>'
                    '<accession-num>43210</accession-num></record></records></xml>'),
        ):
            with self.subTest(ext=ext):
                records, info, issues = read_library(self.source(ext, record))
                self.assertEqual(issues, [])
                self.assertEqual((records[0].pmid, records[0].url), ("", ""))
                self.assertEqual(info["identifier_review_rows"], {"accession": [1]})
                self.assertNotIn("43210", repr((info, records)))

    def test_only_direct_pubmed_article_links_supply_missing_pmids(self):
        link = "https://pubmed.ncbi.nlm.nih.gov/77889/?token=DONOTCOPY#view"
        for suffix, data in (
            ("ris", f"TY  - JOUR\nTI  - Sensor\nAN  - 345\nUR  - {link}\nER  -\n"),
            ("enw", "%0 Journal Article\n%T Sensor\n%U http://www.ncbi.nlm.nih.gov/pubmed/77889"),
            ("xml", XML.replace("https://example.invalid/?token=DONOTCOPY", link)),
            ("bib", "@article{a,title={Sensor},url={" + link + "}}"),
        ):
            with self.subTest(suffix=suffix), patch("socket.socket", side_effect=AssertionError("network")):
                records, info, issues = read_library(self.source(suffix, data))
                self.assertEqual(issues, [])
                self.assertEqual(info["pmid_url_only_rows"], [1])
                row, = records
                self.assertEqual(row.pmid, "77889")
                self.assertEqual(row.url, "https://doi.org/10.1234/sensor%23one" if row.doi
                                 else "https://pubmed.ncbi.nlm.nih.gov/77889/")
                self.assertEqual((row.identity_status, row.review_status), ("unverified", "pending"))
                self.assertNotIn("DONOTCOPY", str((row, info)))

    def test_pubmed_lookalikes_searches_and_attachment_links_cannot_supply_a_pmid(self):
        site = "pubmed.ncbi.nlm.nih.gov"
        urls = (f"{site}.invalid/11/", f"{site}@example.org/11/", f"user@{site}/11/",
                f"{site}/?term=11", f"{site}/11/22/", f"{site}/0011", f"{site}/0/",
                f"{site}/1234567890", f"{site}/１１/", f"{site}/%31%31", f"{site}/11.pdf",
                f"{site}:8080/11/", f"example.org/?url=https://{site}/11/")
        data = ("TY  - JOUR\nTI  - Sensor\n" + "".join(f"UR  - https://{u}\n" for u in urls) +
                f"L1  - https://{site}/11/\nER  -\n")
        records, _, issues = read_library(self.source("ris", data))
        self.assertFalse(issues)
        self.assertFalse(records[0].pmid or records[0].url or records[0].pdf_urls)

    def test_conflicting_pubmed_links_are_isolated_and_file_numbers_preserved(self):
        entry = "TY  - JOUR\nTI  - Sensor\nUR  - https://pubmed.ncbi.nlm.nih.gov/111/\n{}ER  -\n"
        ris = "".join(entry.format(extra) for extra in (
            "AN  - 222\nDB  - PubMed\n", "UR  - https://pubmed.ncbi.nlm.nih.gov/222/\n",
            "AN  - MEDLINE: 111\n", "UR  - https://pubmed.ncbi.nlm.nih.gov/111\n"))
        records, info, issues = read_library(self.source("ris", ris))
        self.assertEqual([issue["文件内序号"] for issue in issues], [1, 2])
        self.assertTrue(all("PMID" in issue["未导入原因"] for issue in issues))
        self.assertEqual([r.source_ids for r in records], [["ris:3"], ["ris:4"]])
        self.assertEqual(info["pmid_url_only_rows"], [4])


if __name__ == "__main__":
    unittest.main()
