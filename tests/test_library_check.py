"""Read-only reconciliation across libraries, even when counts agree."""
from __future__ import annotations

import csv
import hashlib
import json
import tempfile
import unittest
import re
from pathlib import Path
from unittest.mock import patch

from litsearch.library_check import compare_files, main
from litsearch.reference_export import write_references
from tests.test_library_import import SAMPLE
from scripts.run_reference_demo import run as demo


class ManagerCheck(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.a = dict(SAMPLE, title="Optical sensor one", doi="10.1234/a", pmid="111")
        self.b = dict(SAMPLE, title="Optical sensor two", doi="10.1234/b", pmid="")
        self.out = self.root / "results"

    def files(self, one, two, ext="ris"):
        folder = self.root / "first"
        folder.mkdir()
        write_references(folder, one)
        folder = self.root / "second"
        folder.mkdir()
        write_references(folder, two)
        return self.root / "first" / "review_references.xml", folder / ("review_references." + ext)

    def test_practice_bundle_is_local_fiction_and_does_not_produce_approved_outputs(self):
        with patch("socket.socket", side_effect=AssertionError("demo attempted network")):
            demo(self.out)
        self.assertFalse(list(self.out.rglob("review_*")))
        guide = (self.out / "index.html").read_text("utf8")
        self.assertIn("虚构", guide)
        self.assertNotRegex(guide, r"(?i)<script|<img|<iframe|https?://")
        for link in re.findall(r'href="([^"]+)"', guide):
            self.assertTrue((self.out / link).is_file())
        for suffix in ("ris", "bib"):
            result = compare_files(self.out / "sample.xml", self.out / ("sample." + suffix), self.root / suffix)
            self.assertEqual(result["counts"]["exact"], 3)
        with self.assertRaises(ValueError):
            demo(self.out)

    def test_practice_distinguishes_missing_fields_from_reordered_keywords(self):
        demo(self.out)
        folder = self.out / "search-fields"
        basic = json.loads((folder / "basic" / "library_check.json").read_text("utf8"))
        self.assertEqual(basic["status"], "matched")
        self.assertNotIn("search_fields", basic)
        report = folder / "comparison"
        checked = json.loads((report / "library_check.json").read_text("utf8"))
        self.assertEqual(checked["status"], "needs_review")
        self.assertEqual(checked["counts"]["exact"], 1)
        self.assertEqual(checked["difference_counts"], {"摘要": 1, "书目关键词": 1})
        with (report / "library_check.csv").open(encoding="utf-8-sig", newline="") as stream:
            changes = [(r["原文件序号"], r["核对项"], r["导回值"]) for r in csv.DictReader(stream)]
        self.assertEqual(changes, [("1", "摘要", "未见"), ("2", "书目关键词", "内容有变，1 项")])
        for path in (folder / "basic", report):
            for output in path.iterdir():
                self.assertNotRegex(output.read_text("utf8"), "本例记录光纤|noise spectrum|波长校准")
        for path in self.out.glob("sample.*"):
            self.assertNotRegex(path.read_text("utf8"), "本例记录光纤|noise spectrum|波长校准")

    def test_read_only_matches_reordered_rows_across_formats(self):
        a, b = self.files([self.a, self.b], [self.b, dict(self.a, pages="S17–S28")], "bib")
        before = a.read_bytes(), b.read_bytes()
        with patch("socket.socket", side_effect=AssertionError("unexpected network")):
            result = compare_files(a, b, self.out)
        self.assertEqual(result["status"], "matched")
        self.assertEqual(result["counts"]["exact"], 2)
        self.assertEqual((a.read_bytes(), b.read_bytes()), before)
        self.assertEqual(json.loads((self.out / "library_check.json").read_bytes()), result)
        self.assertFalse((self.out / "review_ready.json").exists())
        with self.assertRaises(ValueError):
            compare_files(a, b, self.out)
        with self.assertRaises(ValueError):
            compare_files(a, a, self.root / "same")

    def endnote_files(self, nums=("901", "7"), **first):
        from litsearch.evidence import apply_review_decisions, build_evidence_cards, review_template
        from litsearch.models import Record
        from litsearch.topics import keyword_topic

        row = {**self.a, "authors": ["de la Cruz, Ana"], **first}
        b = {**self.b, "authors": ["张, 明"]}
        a, returned = self.files([row, b], [b, row], "xml")
        xml = returned.read_text("utf8").split("<record>")
        for i, value in enumerate(nums, 1):
            xml[i] = f"<rec-number>{value}</rec-number>" + xml[i]
        returned.write_text("<record>".join(xml), "utf8")
        topic = keyword_topic(["Optical sensor"])
        records = [Record(**r, identity_status="verified", verified_abstract="The optical sensor recorded a clear signal.")
                   for r in (row, b)]
        payload = review_template(records, topic)
        for rec, d in zip(records, payload["decisions"], strict=True):
            build_evidence_cards(rec, topic)
            d.update(decision="include", reviewer="Synthetic reviewer", reason="For software tests only",
                     claims=[dict(kind="qualitative", text="The sensor showed a signal.", evidence_ids=[rec.evidence[0]["id"]])])
        ready = a.parent / "review_ready.json"
        ready.write_text(json.dumps(apply_review_decisions(records, topic, payload=payload)), "utf8")
        manifest = {"status": "completed", "topic_hash": topic.fingerprint,
                    "counts": {"review_ready": 2}, "review_input": {"decisions": 2},
                    "reference_exports": {"source": ready.name, "records": 2, "sha256": {
                        path.name: hashlib.sha256(path.read_bytes()).hexdigest() for path in (a, ready)}}}
        (a.parent / "run_manifest.json").write_text(json.dumps(manifest), "utf8")
        return a, returned

    def test_citations_require_individual_links_even_if_manifest_hashes_match(self):
        a, b = self.endnote_files()
        ready, run = a.parent / "review_ready.json", a.parent / "run_manifest.json"
        raw = ready.read_bytes()
        manifest = json.loads(run.read_bytes())
        for i, (change, message) in enumerate([
            (lambda rows: rows.clear(), "实际条数"),
            (lambda rows: rows.reverse(), "原书目第 1 条"),
            (lambda rows: rows[1].update(review_status="pending"), "清单第 2 条"),
            (lambda rows: rows[1].update(record_key=rows[0]["record_key"]), "清单第 2 条"),
            (lambda rows: rows[1].update(title="A different study"), "清单第 2 条"),
            (lambda rows: rows[1].update(claims=rows[0]["claims"]), "清单第 2 条"),
            (lambda rows: rows[1].update(topic_hash="f" * 64), "清单第 2 条"),
            (lambda rows: rows[1].update(record_hash="0" * 64), "清单第 2 条"),
            (lambda rows: rows[1]["claims"][0]["evidence"][0].update(eligible=False), "清单第 2 条"),
            (lambda rows: rows[1]["claims"][0]["evidence"][0].update(pages=[5]), "清单第 2 条"),
            (lambda rows: rows[1]["claims"][0].update(evidence_ids=[]), "清单第 2 条"),
            (lambda rows: rows[1].update(claims=[None]), "清单第 2 条"),
        ]):
            with self.subTest(case=i):
                items = json.loads(raw)
                change(items)
                ready.write_text(json.dumps(items), "utf8")
                manifest["reference_exports"]["sha256"][ready.name] = hashlib.sha256(ready.read_bytes()).hexdigest()
                run.write_text(json.dumps(manifest), "utf8")
                with self.assertRaisesRegex(ValueError, message):
                    compare_files(a, b, self.out, endnote_citations=True)
                self.assertFalse(self.out.exists())
        self.assertEqual(compare_files(a, b, self.out)["status"], "matched")

    def test_citations_block_when_export_pair_belongs_to_another_review(self):
        a, b = self.endnote_files()
        for path in a, b:
            path.write_bytes(path.read_bytes().replace(b"Optical sensor two", b"Optical sensor three"))
        run = a.parent / "run_manifest.json"
        manifest = json.loads(run.read_bytes())
        manifest["reference_exports"]["sha256"][a.name] = hashlib.sha256(a.read_bytes()).hexdigest()
        run.write_text(json.dumps(manifest), "utf8")
        with self.assertRaisesRegex(ValueError, "原书目第 2 条"):
            compare_files(a, b, self.out, endnote_citations=True)
        self.assertFalse(self.out.exists())

    def test_citations_read_ready_once_with_a_size_limit_and_strict_json(self):
        a, b = self.endnote_files()
        ready, run = a.parent / "review_ready.json", a.parent / "run_manifest.json"
        with patch("litsearch.endnote_citations.MAX_INPUT_JSON_BYTES", ready.stat().st_size - 1):
            with self.assertRaisesRegex(ValueError, "超过"):
                compare_files(a, b, self.out, endnote_citations=True)
        manifest = json.loads(run.read_bytes())
        ready.write_bytes(ready.read_bytes().replace(b'"title":', b'"title": "duplicate", "title":', 1))
        manifest["reference_exports"]["sha256"][ready.name] = hashlib.sha256(ready.read_bytes()).hexdigest()
        run.write_text(json.dumps(manifest), "utf8")
        with self.assertRaisesRegex(ValueError, "无法读取"):
            compare_files(a, b, self.out, endnote_citations=True)
        self.assertFalse(self.out.exists())

    def test_temporary_citations_only_on_request_use_returned_numbers_not_file_order(self):
        a, b = self.endnote_files()
        ordinary = self.root / "ordinary"
        self.assertNotIn("endnote_citations", compare_files(a, b, ordinary))
        self.assertFalse((ordinary / "endnote_citations.csv").exists())
        args = ["--original", str(a), "--returned", str(b), "--out-dir", str(self.out), "--endnote-citations"]
        with patch("builtins.print"):
            self.assertEqual(main(args), 0)
        with (self.out / "endnote_citations.csv").open(encoding="utf-8-sig") as handle:
            rows = {r["题名"]: r["临时引文"] for r in csv.DictReader(handle)}
        self.assertEqual(rows, {self.a["title"]: "{de la Cruz, 2024 #7}", self.b["title"]: "{张, 2024 #901}"})
        self.assertIn("endnote_citations.csv", (self.out / "library_check.html").read_text("utf8"))
        self.assertFalse((self.out / "endnote_citation_issues.csv").exists())

    def test_optional_migration_check_also_reads_endnote_numbered_records(self):
        a, b = self.endnote_files()
        b.write_text(b.read_text("utf8").replace("</record>",
                     "<keywords><keyword>PRIVATE_TAG</keyword></keywords></record>", 1), "utf8")
        self.assertEqual(compare_files(a, b, self.root / "basic", endnote_citations=True)
                         ["endnote_citations"]["status"], "ready")
        data = compare_files(a, b, self.out, check_search_fields=True, endnote_citations=True)
        self.assertEqual(data["endnote_citations"]["status"], "blocked")
        self.assertEqual(data["search_fields"]["keywords"]["only_returned"], 1)
        self.assertFalse((self.out / "endnote_citations.csv").exists())

    def test_assistant_distinguishes_ready_and_blocked_citations(self):
        from litsearch.library_actions import check

        a, b = self.endnote_files()
        checked = check(str(a), str(b), str(self.root), True)
        self.assertFalse(checked.attention)
        self.assertIn("临时引文 2 条", checked.message)
        self.assertTrue((checked.report.parent / "endnote_citations.csv").is_file())
        b.write_text(b.read_text("utf8").replace("<rec-number>901", "<rec-number>7"), "utf8")
        failed = check(str(a), str(b), str(self.root), True)
        self.assertTrue(failed.attention)
        self.assertIn("未生成临时引文", failed.message)
        self.assertTrue((failed.report.parent / "endnote_citation_issues.csv").is_file())
        self.assertFalse((failed.report.parent / "endnote_citations.csv").exists())

    def test_endnote_issue_rows_refer_to_the_returned_export_without_private_values(self):
        original, returned = self.endnote_files()
        source = returned.read_text("utf8")
        first = "<rec-number>901</rec-number>"
        for i, (replacement, affected, message) in enumerate([
            ("", ["1"], "缺少记录号"),
            ("<rec-number>7</rec-number>", ["1", "2"], "记录号重复"),
            ("<rec-number>private-value</rec-number>", ["1"], "记录号格式"),
            (first + first, ["1"], "多处记录号"),
            ('<source-app name="private-value"/>' + first, ["1"], "导出软件"),
            ('<foreign-keys><key app="EN">222</key></foreign-keys>' + first, ["1"], "关联编号"),
        ]):
            with self.subTest(issue=i):
                returned.write_text(source.replace(first, replacement), "utf8")
                out = self.root / f"verify-{i}"
                result = compare_files(original, returned, out, endnote_citations=True)
                self.assertEqual(result["status"], "matched")
                self.assertEqual(result["endnote_citations"]["status"], "blocked")
                self.assertFalse((out / "endnote_citations.csv").exists())
                with (out / "endnote_citation_issues.csv").open(encoding="utf-8-sig") as f:
                    issues = list(csv.DictReader(f))
                self.assertEqual([row["导回序号"] for row in issues], affected)
                self.assertTrue(all(message in row["需要核对"] for row in issues))
                page = (out / "library_check.html").read_text("utf8")
                self.assertIn(message, page)
                self.assertIn("endnote_citation_issues.csv", page)
                for path in out.iterdir():
                    self.assertNotIn("private-value", path.read_text("utf-8-sig"))
        no_numbers = compare_files(original, returned, self.out)
        self.assertNotIn("endnote_number_issues", no_numbers["returned"])
        self.assertFalse((self.out / "endnote_citation_issues.csv").exists())

    def test_citation_diagnostics_include_skipped_rows_without_renumbering_the_rest(self):
        original, returned = self.endnote_files()
        xml = returned.read_text("utf8").replace("<record>", "<record></record><record>", 1)
        returned.write_text(xml.replace("<rec-number>901</rec-number>", "<rec-number>7</rec-number>"), "utf8")
        data = compare_files(original, returned, self.out, endnote_citations=True)
        self.assertEqual(data["status"], "needs_review")
        self.assertFalse((self.out / "endnote_citations.csv").exists())
        with (self.out / "endnote_citation_issues.csv").open(encoding="utf-8-sig") as f:
            issues = list(csv.DictReader(f))
        self.assertEqual([x["导回序号"] for x in issues], ["1", "2", "3"])
        self.assertIn("缺少记录号", issues[0]["需要核对"])
        self.assertIn("记录号重复", issues[1]["需要核对"])

    def test_duplicate_is_not_hidden_by_an_internal_key_conflict(self):
        from litsearch.library_import import read_library

        original, returned = self.endnote_files()
        xml = returned.read_text("utf8").replace(
            "<rec-number>901</rec-number>",
            '<rec-number>7</rec-number><foreign-keys><key app="EN">901</key></foreign-keys>')
        returned.write_text(xml, "utf8")
        numbers = []
        _, metadata, _ = read_library(returned, endnote_numbers=numbers)
        self.assertEqual(metadata["endnote_number_issues"], {"key": [1], "duplicate": [1, 2]})
        self.assertFalse(any(numbers))
        result = compare_files(original, returned, self.out, endnote_citations=True)
        self.assertEqual(result["endnote_citations"]["status"], "blocked")
        self.assertFalse((self.out / "endnote_citations.csv").exists())
        with (self.out / "endnote_citation_issues.csv").open(encoding="utf-8-sig") as f:
            items = list(csv.DictReader(f))
        self.assertEqual([row["导回序号"] for row in items], ["1", "1", "2"])
        self.assertFalse(any("901" in row["需要核对"] for row in items))

    def test_two_journal_fields_and_known_endnote_type_codes_must_agree(self):
        original, returned = self.endnote_files()
        xml = returned.read_text("utf8")
        for name, old, new, reason in (
            ("secondary", "<secondary-title>", "<secondary-title>Other ", "XML 刊名"),
            ("full", "<full-title>", "<full-title>Other ", "XML 刊名"),
            ("other-type", ">17</ref-type>", ">6</ref-type>", "XML 文献类型编号"),
            ("bad-type", ">17</ref-type>", ">17x</ref-type>", "XML 文献类型编号"),
        ):
            with self.subTest(case=name):
                self.assertIn(old, xml)
                returned.write_text(xml.replace(old, new, 1), "utf8")
                out = self.root / name
                report = compare_files(original, returned, out, endnote_citations=True)
                self.assertEqual((report["status"], report["returned"]["imported"]), ("needs_review", 2))
                self.assertEqual(report["counts"]["changed"], 1)
                self.assertEqual(report["difference_counts"][reason], 1)
                self.assertEqual(report["endnote_citations"]["status"], "blocked")
                self.assertFalse((out / "endnote_citations.csv").exists())

    def test_equivalent_journals_and_plain_numeric_xml_type_still_work(self):
        original, returned = self.endnote_files(journal="Éditions d'optique")
        xml = returned.read_text("utf8").replace(' name="Journal Article"', "")
        xml = xml.replace("<secondary-title>Éditions", "<secondary-title>E\u0301ditions ")
        returned.write_text(xml, "utf8")
        report = compare_files(original, returned, self.out, endnote_citations=True)
        self.assertEqual(report["endnote_citations"]["written"], 2)

    def test_non_endnote_codes_can_match_bibliography_but_not_supply_word_numbers(self):
        original, returned = self.endnote_files()
        xml = returned.read_text("utf8").replace(">17</ref-type>", ">1</ref-type>")
        app = '<source-app name="JabRef">JabRef</source-app>'
        returned.write_text(xml.replace("<record>", "<record>" + app), "utf8")
        report = compare_files(original, returned, self.out, endnote_citations=True)
        self.assertEqual(report["status"], "matched")
        self.assertEqual(report["endnote_citations"]["status"], "blocked")
        self.assertFalse((self.out / "endnote_citations.csv").exists())

    def test_another_manager_numeric_code_is_not_an_endnote_type(self):
        # JabRef can use 6 for a thesis. In EndNote XML this is a book.
        book = dict(self.a, publication_types=["Book"], journal="", volume="", issue="", pages="")
        original, returned = self.files([book], [book], "xml")
        xml = returned.read_text("utf8")
        tag = '<ref-type name="Book">6</ref-type>'
        self.assertIn(tag, xml)
        for i, app in enumerate(('<source-app name="JabRef">JabRef</source-app>',
                                 '<source-app name="EndNote">Other</source-app>')):
            returned.write_text(xml.replace(tag, app + "<ref-type>6</ref-type>"), "utf8")
            report = compare_files(original, returned, self.root / f"number-{i}")
            self.assertEqual(report["status"], "needs_review")
            self.assertEqual(report["returned"]["xml_review_rows"], {"unknown_type": [1]})
            self.assertEqual(report["difference_counts"].get("文献类型"), 1)
        returned.write_text(xml.replace(tag, '<source-app name="JabRef"/>' + '<ref-type name="Book">2</ref-type>'), "utf8")
        self.assertEqual(compare_files(original, returned, self.out)["status"], "matched")

    def test_a_changed_degree_is_flagged_when_a_bibliography_is_returned(self):
        thesis = dict(self.a, publication_types=["Thesis"])
        a, b = self.files([thesis], [dict(thesis, publication_types=["PhD Thesis"])], "bib")
        report = compare_files(a, b, self.out)
        self.assertEqual(report["status"], "needs_review")
        self.assertEqual(report["difference_counts"], {"文献类型": 1})

    def test_only_consistent_endnote_library_and_number_markers_allow_citations(self):
        original, returned = self.endnote_files()
        xml = returned.read_text("utf8")
        pieces = xml.split("<record>")
        for i, n in enumerate(("901", "7"), 1):
            pieces[i] = ('<source-app name="EndNote" version="20">EndNote</source-app>'
                         '<database path="private-folder/one.enl">one.enl</database>'
                         '<foreign-keys><key app="OTHER">101</key>'
                         f'<key app="EN" db-id="private-id">{n}</key></foreign-keys>' + pieces[i])
        consistent = "<record>".join(pieces)
        for name, old, new in (
            ("same", "", ""),
            ("id", "private-id", "other-id"),
            ("path", "one.enl", "different.enl"),
            ("key", ">901</key>", ">90</key>"),
            ("nested", "<rec-number>901", "<rec-number>90<label>1</label>"),
            ("source", ">EndNote</source-app>", ">Other</source-app>"),
        ):
            with self.subTest(case=name):
                self.assertIn(old, consistent)
                returned.write_text(consistent.replace(old, new, 1), "utf8")
                out = self.root / name
                result = compare_files(original, returned, out, endnote_citations=True)
                self.assertEqual(result["status"], "matched")
                self.assertEqual(result["endnote_citations"]["status"], "ready" if name == "same" else "blocked")
                self.assertEqual((out / "endnote_citations.csv").exists(), name == "same")
                if name in {"id", "path"}:
                    with (out / "endnote_citation_issues.csv").open(encoding="utf-8-sig") as f:
                        issue, = csv.DictReader(f)
                    self.assertEqual(issue["导回序号"], "2")
                    self.assertIn("文献库标记", issue["需要核对"])
                for path in out.iterdir():
                    self.assertNotRegex(path.read_text("utf-8-sig"), r"private-id|private-folder|[.]enl")

    def test_separate_issn_tag_matches_and_never_hides_an_extra_identifier(self):
        a, b = self.endnote_files(standard_numbers=["0028-0836", "1476-4687"])
        xml = b.read_text("utf8")
        tag = "<isbn>0028-0836; 1476-4687</isbn>"
        self.assertIn(tag, xml)
        for i, replacement in enumerate(("<issn>14764687; 00280836</issn>",
                                         tag + "<issn>1234-567X</issn>", "<issn>14764687</issn>")):
            with self.subTest(i=i):
                b.write_text(xml.replace(tag, replacement), "utf8")
                out = self.root / f"serials-{i}"
                report = compare_files(a, b, out, endnote_citations=True)
                self.assertEqual(report["counts"]["changed"], int(i != 0))
                self.assertEqual(report["status"], "matched" if i == 0 else "needs_review")
                self.assertEqual((out / "endnote_citations.csv").exists(), i == 0)

    def test_lost_linking_issn_in_an_annotated_pair_is_a_real_change(self):
        a, b = self.files([self.a], [self.a], "xml")
        for file, serials in ((a, "1532-1827 (Electronic)&#xD;0007-0920 (Linking)"),
                              (b, "1532-1827 (Electronic)")):
            xml = file.read_text("utf8").replace("</record>", f"<isbn><style>{serials}</style></isbn></record>")
            file.write_text(xml, "utf8")
        check = compare_files(a, b, self.out)
        self.assertEqual(check["status"], "needs_review")
        self.assertEqual(check["counts"]["changed"], 1)
        with (self.out / "library_check.csv").open(encoding="utf-8-sig", newline="") as stream:
            diff, = csv.DictReader(stream)
        self.assertEqual(diff["核对项"], "ISBN 或 ISSN")
        self.assertIn("0007-0920", diff["原值"])
        self.assertEqual(diff["导回值"], "1532-1827")

    def test_conflicting_second_value_in_returned_xml_blocks_citations_in_either_order(self):
        original, returned = self.endnote_files(article_number="e102")
        xml = returned.read_text("utf8")
        for tag, old, other in (("year", "2024", "2021"), ("volume", "21", "31"),
                                ("number", "2", "9"), ("pages", "S17-S28", "S80-S82"),
                                ("custom7", "e102", "e444"), ("full-title", "Journal of Optics", "Other"),
                                ("secondary-title", "Journal of Optics", "Other")):
            marker, extra = f"<{tag}>{old}</{tag}>", f"<{tag}>{other}</{tag}>"
            self.assertIn(marker, xml)
            for n, replacement in enumerate((marker + extra, extra + marker, marker + marker)):
                with self.subTest(tag=tag, variant=n):
                    returned.write_text(xml.replace(marker, replacement, 1), "utf8")
                    out = self.root / f"repeat-{tag}-{n}"
                    report = compare_files(original, returned, out, endnote_citations=True)
                    self.assertEqual(report["returned"]["skipped"], int(n != 2))
                    self.assertEqual(report["status"], "matched" if n == 2 else "needs_review")
                    self.assertEqual((out / "endnote_citations.csv").exists(), n == 2)

    def test_additional_year_in_returned_date_is_a_change_that_blocks_temporary_citations(self):
        original, returned = self.endnote_files()
        xml = returned.read_text("utf8").replace("<year>2024</year>", "<year>2024–2025</year>", 1)
        returned.write_text(xml, "utf8")
        report = compare_files(original, returned, self.out, endnote_citations=True)
        self.assertEqual((report["counts"]["changed"], report["returned"]["skipped"]), (1, 0))
        self.assertEqual(report["endnote_citations"]["status"], "blocked")
        self.assertFalse((self.out / "endnote_citations.csv").exists())

    def test_qualified_year_must_not_silently_become_a_single_endnote_citation_year(self):
        original, returned = self.endnote_files()
        source = returned.read_text("utf8")
        for i, value in enumerate(("2024–25", "2024/25", "2024?", "2024a", "约 2024", "2024 [in press]")):
            with self.subTest(value=value):
                xml = source.replace("<year>2024</year>", f"<year>{value}</year>", 1)
                returned.write_text(xml, "utf8")
                folder = self.root / f"uncertain-year-{i}"
                report = compare_files(original, returned, folder, endnote_citations=True)
                self.assertEqual(report["status"], "needs_review")
                self.assertEqual(report["returned"]["xml_review_rows"], {"year": [1]})
                self.assertEqual((report["counts"]["changed"], report["returned"]["skipped"]), (1, 0))
                self.assertEqual(report["difference_counts"], {"XML 年份写法": 1})
                self.assertEqual(report["endnote_citations"]["status"], "blocked")
                self.assertFalse((folder / "endnote_citations.csv").exists())
        returned.write_text(source.replace("<year>2024</year>", "<year><style> 2024 </style></year>"), "utf8")
        report = compare_files(original, returned, self.out, endnote_citations=True)
        self.assertEqual(report["endnote_citations"]["written"], 2)

    def test_accession_sources_cannot_be_resolved_by_order_or_conceal_a_changed_number(self):
        original, returned = self.endnote_files()
        xml = returned.read_text("utf8")
        tag = "<accession-num>PMID: 111</accession-num>"
        for n, (sources, extra, matched) in enumerate((
            (("Other", "PubMed"), "987", False), (("MEDLINE", "Other"), "987", False),
            (("PubMed", "Other"), "987", False), (("Other", "MEDLINE"), "987", False),
            (("PUBMED", "medline"), "111", True), (("MEDLINE", "PUBMED"), "111", True),
            (("Other", "Other"), "987", True), (("Other", "PubMed"), "PMID: 111", True),
            (("PubMed",), "000000", False), (("PubMed",), "44x", False),
            (("PubMed",), "MEDLINE: 9x", False),
        )):
            with self.subTest(sources=sources, accession=extra):
                fields = "".join(f"<remote-database-name>{s}</remote-database-name>" for s in sources)
                addition = fields + f"<accession-num>{extra}</accession-num>"
                returned.write_text(xml.replace(tag, tag + addition), "utf8")
                out = self.root / f"db-{n}"
                result = compare_files(original, returned, out, endnote_citations=True)
                self.assertEqual(result["status"], "matched" if matched else "needs_review")
                self.assertEqual((out / "endnote_citations.csv").exists(), matched)
                if len(sources) == 2 and not matched:
                    self.assertEqual(result["returned"]["imported"], 2)
                    self.assertEqual(result["difference_counts"], {"PMID 来源": 1})

    def test_missing_or_unknown_type_is_not_equivalent_to_an_explicit_generic_type(self):
        original, returned = self.endnote_files(publication_types=["Generic"])
        xml = returned.read_text("utf8")
        tag = '<ref-type name="Generic">13</ref-type>'
        self.assertIn(tag, xml)
        for n, (value, matched) in enumerate((
            ("", False), ("<ref-type/>", False), ("<ref-type>917</ref-type>", False),
            ("<ref-type>13</ref-type>", True), ('<ref-type name="Generic"/>', True),
        )):
            with self.subTest(value=value):
                returned.write_text(xml.replace(tag, value), "utf8")
                out = self.root / f"generic-{n}"
                result = compare_files(original, returned, out, endnote_citations=True)
                self.assertEqual(result["status"], "matched" if matched else "needs_review")
                self.assertEqual((out / "endnote_citations.csv").exists(), matched)
                if not matched:
                    self.assertEqual(result["difference_counts"], {"XML 文献类型缺失或未知": 1})

    def test_endnote_pmid_only_in_link_or_conflicting_link_withholds_citations(self):
        original, returned = self.endnote_files(doi="")
        xml = returned.read_text("utf8")
        link = "https://pubmed.ncbi.nlm.nih.gov/111/"
        self.assertIn(link, xml)
        for name, replacement in (
            ("conflict", xml.replace(link, link.replace("111", "222"))),
            ("moved", xml.replace("<accession-num>PMID: 111</accession-num>", "")),
            ("intact", xml),
        ):
            with self.subTest(name=name):
                returned.write_text(replacement, "utf8")
                out = self.root / name
                result = compare_files(original, returned, out, endnote_citations=True)
                self.assertEqual(result["status"], "matched" if name == "intact" else "needs_review")
                self.assertEqual((out / "endnote_citations.csv").exists(), name == "intact")
                if name == "conflict":
                    self.assertEqual(result["returned"]["skipped"], 1)
                if name == "moved":
                    self.assertEqual(result["difference_counts"], {"PMID 存放位置": 1})
                    self.assertEqual(result["counts"]["changed"], 1)
                    self.assertIn("仅网址", (out / "library_check.csv").read_text("utf-8-sig"))

    def test_returned_issue_alias_cannot_hide_a_contradictory_number(self):
        original, returned = self.endnote_files()
        xml = returned.read_text("utf8")
        for value in ("2", "9"):
            returned.write_text(xml.replace("</number>", f"</number><issue>{value}</issue>", 1), "utf8")
            out = self.root / f"issue-{value}"
            report = compare_files(original, returned, out, endnote_citations=True)
            self.assertEqual(report["returned"]["skipped"], int(value != "2"))
            self.assertEqual((out / "endnote_citations.csv").exists(), value == "2")

    def test_number_or_metadata_conflict_withholds_temporary_citations(self):
        a, b = self.endnote_files()
        xml = b.read_text("utf8")
        for i, value in enumerate(["", "7", "09", "-2", "1", "901</rec-number><rec-number>91"]):
            new = xml.replace("901</rec-number>", value + "</rec-number>")
            if value == "1":
                new = new.replace("Optical sensor", "Changed text")
            b.write_text(new, "utf8")
            out = self.root / f"check{i}"
            report = compare_files(a, b, out, endnote_citations=True)
            self.assertEqual(report["endnote_citations"]["status"], "blocked")
            self.assertFalse((out / "endnote_citations.csv").exists())

    def test_full_name_guess_or_unsafe_citation_syntax_require_manual_action(self):
        from litsearch.library_actions import check

        a, b = self.endnote_files(authors=["Jones #88}, Sam"])
        partial = check(str(a), str(b), str(self.root), True)
        self.assertTrue(partial.attention)
        self.assertIn("临时引文 1 条，需手动插入 1 条", partial.message)
        result = compare_files(a, b, self.out, endnote_citations=True)
        self.assertEqual(result["endnote_citations"]["manual"], 1)
        self.assertNotIn("#88", (self.out / "endnote_citations.csv").read_text("utf8"))
        from litsearch.endnote_citations import _temporary_citation
        from litsearch.models import Record
        for name in ("Jill Smith", "Corp,, Ltd.", "Test group,", "Olsen; Chan, Bill", "Lee #55, Dawn"):
            self.assertEqual(_temporary_citation(Record("A", authors=[name], year="2024"), "5"), "")

    def test_changed_run_files_and_loose_demo_never_make_citations(self):
        a, b = self.endnote_files()
        for path in (a, a.parent / "review_ready.json", a.parent / "run_manifest.json"):
            old = path.read_bytes()
            path.write_bytes(b"{}" if path.name == "run_manifest.json" else old + b"\n")
            with self.assertRaises(ValueError):
                compare_files(a, b, self.out, endnote_citations=True)
            path.write_bytes(old)
        with self.assertRaises(ValueError):
            compare_files(b, a, self.out, endnote_citations=True)
        self.assertFalse(self.out.exists())

    def test_second_author_list_in_ris_cannot_conceal_a_different_name_or_order(self):
        a, b = self.root / "a.ris", self.root / "b.ris"
        text = ("TY  - JOUR\nTI  - Sensor A\nAU  - Li, Ming\nAU  - Wu, J\n"
                "DO  - 10.1234/optical\nER  -\n")
        a.write_text(text, "utf8")
        for i, authors in enumerate((["Li, Ming", "Xie, B"], ["Wu, J", "Li, Ming"], ["Li, Ming"])):
            b.write_text(text.replace("DO  -", "".join(f"A1  - {s}\n" for s in authors) + "DO  -"), "utf8")
            for j, pair in enumerate(((a, b), (b, a))):
                info = compare_files(*pair, self.root / f"changed-{i}-{j}")
                self.assertEqual((info["status"], info["counts"]["changed"]), ("needs_review", 1))
                self.assertIn("RIS 作者", info["difference_counts"])
        b.write_text(text.replace("DO  -", "A1  - Li, Ming\nA1  - Wu, J\nDO  -"), "utf8")
        self.assertEqual(compare_files(a, b, self.out)["status"], "matched")

    def test_same_count_different_doi_and_author_order_need_review(self):
        a, b = self.files([self.a, self.b], [
            dict(self.b, doi="10.1234/changed"), dict(self.a, authors=self.a["authors"][::-1], pages="E2")])
        result = compare_files(a, b, self.out)
        self.assertEqual(result["status"], "needs_review")
        self.assertEqual(result["counts"]["exact"], 0)
        self.assertEqual(result["counts"]["changed"], 1)
        self.assertEqual(result["counts"]["unresolved"], 1)
        detail = (self.out / "library_check.csv").read_text("utf-8-sig")
        for text in ("10.1234/changed", "10.1234/b", "同题名", "作者", "页码", "E2"):
            self.assertIn(text, detail)
            self.assertIn(text, (self.out / "library_check.html").read_text("utf8"))
        self.assertNotIn("matched", result.values())

    def test_duplicate_and_split_ids_never_pick_an_arbitrary_row(self):
        a, b = self.files([self.a, self.b], [dict(self.a, pmid=""), dict(self.b, pmid="111"), self.b])
        counts = compare_files(a, b, self.out)["counts"]
        self.assertEqual(counts["exact"], 0)
        self.assertEqual(counts["unresolved"], 2)
        self.assertEqual(counts["unpaired_returned"], 3)

    def test_brace_only_count_does_not_hide_another_change_on_the_same_record(self):
        entries = [dict(self.b, title=f"Light {i}", doi=f"10.1234/l{i}") for i in range(5)]
        returned = [dict(row, title="{" + row["title"] + "}") for row in entries[:3]]
        returned[1]["year"] = "2025"
        returned[2]["pages"] = "12-13"
        returned += [entries[3]]
        a, b = self.files(entries, returned, "xml")
        report = compare_files(a, b, self.out)
        self.assertEqual(report["status"], "needs_review")
        self.assertEqual((report["counts"]["changed"], report["counts"]["missing"]), (3, 1))
        self.assertEqual(report["difference_counts"]["题名仅差外层花括号"], 3)
        self.assertEqual(report["brace_only_records"], 1)
        summary = (self.out / "library_check.html").read_text("utf8")
        self.assertIn("1 条仅题名外层花括号不同", summary)
        self.assertIn("2 条有其他差异", summary)
        with (self.out / "library_check.csv").open(encoding="utf-8-sig", newline="") as stream:
            details = list(csv.DictReader(stream))
        self.assertEqual(len(details), 6)
        for row in details:
            rank = {"1": "3", "2": "2", "3": "2", "5": "1"}[row["原文件序号"]]
            self.assertEqual(row["核对顺序"][0], rank)

    def test_repeated_title_formatting_cannot_hide_late_identifier_issues(self):
        original = [dict(self.b, title=f"Optical test {i}", doi=f"10.1234/sample{i}") for i in range(16)]
        returned = [dict(r, title="{" + r["title"] + "}") for r in original[:12]]
        returned += [dict(original[12], title="New title"), dict(original[13], year="2025"),
                     dict(original[14], doi="10.1234/changed")]
        a, b = self.files(original, returned, "xml")
        report = compare_files(a, b, self.out)
        html = (self.out / "library_check.html").read_text("utf8")
        self.assertIn("10.1234/changed", html)
        self.assertIn("Optical test 15", html)
        self.assertLess(html.index("10.1234/changed"), html.index("{Optical test 0}"))
        self.assertIn("New title", html)
        self.assertIn("2025", html)
        self.assertEqual(html.count("{Optical test "), 1)
        self.assertEqual(report["counts"]["changed"], 14)
        issues = report["difference_counts"]
        self.assertEqual(issues["题名仅差外层花括号"], 12)
        self.assertEqual(issues["题名"], 1)
        self.assertEqual(issues["年份"], 1)
        with (self.out / "library_check.csv").open(encoding="utf-8-sig", newline="") as stream:
            details = list(csv.DictReader(stream))
        self.assertEqual(sum(issues.values()), len(details))
        self.assertEqual(sum(r["核对项"] == "题名" for r in details), 13)

    def test_doi_only_retained_in_url_is_reported_even_if_the_id_still_matches(self):
        a, b = self.files([self.b], [self.b])
        b.write_text(b.read_text("utf8").replace("DO  - 10.1234/b\n", ""), "utf8")
        for original, returned in ((a, b), (b, a)):
            out = self.out / original.suffix[1:]
            result = compare_files(original, returned, out)
            self.assertEqual(result["status"], "needs_review")
            self.assertEqual(result["counts"]["changed"], 1)
            detail = (out / "library_check.csv").read_text("utf-8-sig")
            self.assertIn("DOI 字段", detail)
            self.assertIn("仅网址", detail)
            self.assertIn("10.1234/b", detail)

    def test_ris_end_page_without_start_or_contradicting_a_range_is_never_a_clean_match(self):
        original, returned = self.root / "original.ris", self.root / "returned.ris"
        pattern = "TY  - JOUR\nTI  - Light\nDO  - 10.5555/light\n{}ER  -\n"
        for i, (before, after, clean) in enumerate([
            ("", "EP  - 98\n", False),
            ("SP  - 12-20\n", "SP  - 12-20\nEP  - 22\n", False),
            ("SP  - S12-S20\n", "SP  - S12–S20\nEP  - S20\n", True),
            ("SP  - 12-20\n", "SP  - 12\nEP  - 20\n", True),
            ("SP  - 12-20\n", "SP  - 12-20\nEP  - 20\n", True),
            ("SP  - e1-e8, e12\n", "SP  - e1-e8, e12\n", True),
        ]):
            with self.subTest(after=after):
                original.write_text(pattern.format(before), encoding="utf8")
                returned.write_text(pattern.format(after), encoding="utf8")
                dest = self.out / str(i)
                summary = compare_files(original, returned, dest)
                self.assertEqual(summary["counts"]["exact"], int(clean))
                if not clean:
                    self.assertEqual(summary["status"], "needs_review")
                    csv_text = (dest / "library_check.csv").read_text("utf-8-sig")
                    self.assertIn("RIS 页码", csv_text)
                    self.assertNotIn("12-20-22", csv_text)

    def test_electronic_locators_and_serials_are_not_page_numbers_or_matching_keys(self):
        row = dict(self.a, pages="", article_number="012301", publisher="Demo & Test",
                   standard_numbers=["0028-0836", "1476-4687"])
        a, b = self.files([row], [dict(row, standard_numbers=["14764687", "0028-0836"])])
        self.assertEqual(compare_files(a, b, self.out)["status"], "matched")
        body = b.read_text("utf8")
        self.assertIn("C7  - 012301", body)
        self.assertNotIn("SP  - ", body)
        self.assertIn("SN  - 14764687; 0028-0836", body)
        b.write_text(body.replace("C7  - 012301\n", "").replace("14764687; ", ""), "utf8")
        out = self.root / "loss"
        self.assertEqual(compare_files(a, b, out)["counts"]["changed"], 1)
        csv_text = (out / "library_check.csv").read_text("utf-8-sig")
        for text in ("文章编号", "012301", "ISBN 或 ISSN"):
            self.assertIn(text, csv_text)

    def test_unreadable_return_with_same_title_is_a_hint_not_a_lost_or_matched_paper(self):
        original, returned = self.root / "original.ris", self.root / "saved.ris"
        good = "TY  - JOUR\nTI  - Measures\nDO  - 10.5555/known\nER  -\n"
        base = "TY  - JOUR\nTI  - Location data\nDO  - 10.5555/a[123]\nER  -\n"
        conflict = ("TY  - JOUR\nTI  - Location   data\nDO  - 10.5555/a123\n"
                    "UR  - https://doi.org/10.5555/a%5B123%5D?token=PRIVATE\nN1  - PRIVATE\nER  -\n")
        original.write_text(base + good, encoding="utf8")
        returned.write_text(good + conflict, encoding="utf8")
        result = compare_files(original, returned, self.out)
        self.assertEqual(result["status"], "needs_review")
        self.assertEqual(result["counts"], dict(exact=1, changed=0, missing=0, unresolved=1, unpaired_returned=0))
        self.assertEqual(result["returned"]["skipped"], 1)
        for name in ("library_check.csv", "library_check.html"):
            detail = (self.out / name).read_text("utf-8-sig")
            self.assertIn("DOI 字段与 DOI 网址", detail)
            self.assertIn("导回第 2 条", detail)
            self.assertIn("同题名", detail)
            self.assertNotIn("原条目未找到", detail)
            self.assertNotIn("10.5555/a123", detail)
        for path in self.out.iterdir():
            self.assertNotIn(b"PRIVATE", path.read_bytes())

        returned.write_text(good + conflict * 2, encoding="utf8")
        out = self.root / "ambiguous"
        report = compare_files(original, returned, out)
        self.assertEqual((report["counts"]["unresolved"], report["returned"]["skipped"]), (1, 2))
        details = (out / "library_check.csv").read_text("utf-8-sig")
        self.assertNotIn("导回第", details)
        self.assertIn("同题名", details)

    def test_missing_extra_and_skipped_separately_accounted(self):
        a, b = self.files([self.a, self.b], [self.a, dict(self.b, title="Extra", doi="10.1234/extra")])
        with b.open("a", encoding="utf8") as stream:
            stream.write("TY  - JOUR\nAU  - DONOTCOPY\nER  -\n")
        result = compare_files(a, b, self.out)
        self.assertEqual(result["status"], "needs_review")
        counts = result["counts"]
        self.assertEqual((counts["exact"], counts["missing"], counts["unpaired_returned"]), (1, 1, 1))
        self.assertEqual(result["returned"]["skipped"], 1)
        csv_text = (self.out / "library_check.csv").read_text("utf-8-sig")
        self.assertNotIn("DONOTCOPY", csv_text)
        self.assertIn("缺少题名", csv_text)

    def test_escaping_and_no_identifier_does_not_compare_as_known(self):
        row = dict(self.b, title="=1+1<script>test</script>", doi="", pmid="", record_key="local")
        a, b = self.files([row], [row])
        with patch("builtins.print"):
            self.assertEqual(main(["--original", str(a), "--returned", str(b), "--out-dir", str(self.out)]), 1)
        html = (self.out / "library_check.html").read_text("utf-8")
        self.assertNotRegex(html, r"(?i)<script|<img|<iframe|\bsrc=")
        self.assertNotIn(str(self.root), html)
        self.assertIn("library_check.csv", html)
        with (self.out / "library_check.csv").open(encoding="utf-8-sig", newline="") as stream:
            values = [v for r in csv.reader(stream) for v in r]
            self.assertFalse(any(v.startswith("=") for v in values))
            self.assertTrue(any(v.startswith("'=1+1") for v in values))


if __name__ == "__main__":
    unittest.main()
