"""Desktop actions run without Tk, a personal cache, or a network connection."""
from __future__ import annotations

import contextlib
import csv
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from litsearch import cli, library_assistant
from litsearch.document_parse import ParseError
from litsearch.library_actions import check, coverage, practice, review_table, screen
from litsearch.reference_export import write_references
from tests.test_library_import import SAMPLE


class LocalLibraryActions(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="书目 & ")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.results = self.root / "结果"
        self.results.mkdir()
        self.parent = str(self.results)
        self.ris = self.root / "A 组.RIS"
        self.ris.write_text("TY  - JOUR\nTI  - Optical sensor\nDO  - 10.1234/one\nER  -\n", encoding="utf8")
        self.enw = self.root / "B.enw"
        self.enw.write_text("%0 Journal Article\n%T Optical sensor\n%R 10.1234/one\n\n"
                            "%0 Journal Article\n%T Mountains\n%R 10.1234/two\n", encoding="utf8")

    def test_missing_files_keywords_or_folder_never_start_an_online_run(self):
        paths = (str(self.ris),)
        with patch("litsearch.cli.run") as run:
            for files, words, parent in (
                ((), "sensor", self.parent), (paths, " \n ", self.parent), (paths, "x\n" * 101, self.parent),
                ((str(self.root / "missing.ris"),), "sensor", self.parent), (paths, "sensor", ""),
                (paths, "sensor", str(self.ris)), (paths, "sensor*", self.parent), (paths * 2, "sensor", self.parent),
                ((str(self.root / "private.enl"),), "sensor", self.parent),
            ):
                with self.subTest(files=files, words=words, parent=parent), self.assertRaises(ValueError):
                    screen(files, words, parent)
            run.assert_not_called()
        self.assertEqual(list(self.results.iterdir()), [])

    def test_coverage_compares_saved_runs_without_copying_reference_fields(self):
        with patch("litsearch.cli.HttpClient", side_effect=AssertionError("offline")):
            first = screen((str(self.enw),), "sensor", self.parent).report.parent
            second = screen((str(self.enw),), "mountains", self.parent).report.parent
            # Select a public-search wrapper with its results inside screen/.
            wrapper = self.root / "search"
            (wrapper / "screen").mkdir(parents=True)
            for path in second.glob("*.json"):
                (wrapper / "screen" / path.name).write_bytes(path.read_bytes())
            reference = self.root / "private.enw"
            reference.write_text(self.enw.read_text(encoding="utf8") +
                                 "\n%0 Journal Article\n%T Never include this\n%R 10.1234/one\n\n"
                                 "%0 Journal Article\n%T Missing identifier\n\n"
                                 "%0 Journal Article\n%T Rejected item\n%R x\n\n"
                                 "%0 Journal Article\n%T Next\n%R 10.1234/three\n", encoding="utf8")
            before = {p: p.read_bytes() for p in (*first.glob("*.json"), *wrapper.glob("screen/*.json"), reference)}
            outcome = coverage(str(reference), str(first), self.parent, second=str(wrapper))
        self.assertTrue(outcome.attention)
        self.assertIn("3 个不同 DOI", outcome.message)
        self.assertEqual(outcome.report.name, "known_coverage.html")
        content = outcome.report.read_text(encoding="utf8")
        self.assertIn("新增保留 1", content)
        self.assertIn("全部候选", content)
        self.assertIn("清单中保留", content)
        report = json.loads(outcome.report.with_suffix(".json").read_bytes())
        self.assertEqual([run["retained_candidates"] for run in report["runs"]], [1, 1])
        self.assertIn("不再保留 1", content)
        self.assertIn("课题或检索词不同", content)
        self.assertNotIn("两次原始记录文件不同", content)
        self.assertIn("缺 DOI", content)
        with outcome.report.with_suffix(".csv").open(encoding="utf-8-sig", newline="") as stream:
            rows = list(csv.DictReader(stream))
        self.assertEqual(len(rows), 6)
        by_row = {int(row["书目序号"]): row for row in rows}
        self.assertEqual(by_row[1]["第一次"], "已保留")
        self.assertEqual(by_row[1]["第二次"], "筛选后未保留")
        self.assertEqual(by_row[2]["第二次"], "已保留")
        self.assertIn("重复", by_row[3]["书目提示"])
        self.assertEqual(by_row[4]["书目提示"], "缺 DOI")
        self.assertEqual(by_row[5]["书目提示"], "未读入")
        self.assertEqual(by_row[6]["第一次"], "输入未见")
        for file in outcome.report.parent.iterdir():
            text = file.read_text(encoding="utf-8-sig")
            for token in ("Never include this", "Rejected item", "Missing identifier", "private.enw"):
                self.assertNotIn(token, text)
        self.assertTrue(all(p.read_bytes() == content for p, content in before.items()))

    def test_coverage_points_to_existing_issue_tables_only_for_the_affected_run(self):
        folders = [screen((str(self.ris),), "sensor", self.parent).report.parent for _ in range(2)]
        known = self.root / "known.csv"
        known.write_text("DOI\n10.1234/one\n10.1234/not-found\n", encoding="utf8")
        baseline = coverage(str(known), str(folders[0]), self.parent, second=str(folders[1]))
        path = folders[0] / "run_manifest.json"
        manifest = json.loads(path.read_bytes())
        manifest["input"]["counts"] = {"withheld_conflicting_candidates": 2}
        manifest["import_issues"] = {"file": "import_issues.csv", "rows": 4}
        manifest["source_changes"] = {"file": "source_changes.csv", "counts": {"仅第一轮": 1}}
        path.write_text(json.dumps(manifest), encoding="utf8")
        result = coverage(str(known), str(folders[0]), self.parent, second=str(folders[1]))
        html = result.report.read_text(encoding="utf8")
        self.assertIn("第一次", html)
        self.assertEqual(html.count("import_issues.csv"), 1)
        self.assertIn("source_changes.csv", html)
        self.assertNotIn("page_changes.csv", html)
        self.assertNotIn(str(folders[0]), html)
        self.assertEqual(result.attention, baseline.attention)
        self.assertEqual((baseline.report.parent / "known_coverage.csv").read_bytes(),
                         (result.report.parent / "known_coverage.csv").read_bytes())

    def test_coverage_keeps_version_hints_when_a_manager_loses_them(self):
        source = self.root / "original.nbib"
        source.write_text("PMID- 12345678\nTI  - Optical sensor\nAID - 10.1234/one [doi]\n"
                          "PT  - Retracted Publication\n\n", encoding="utf8")
        first = screen((str(source),), "sensor", self.parent).report.parent
        second = screen((str(self.ris),), "sensor", self.parent).report.parent
        known = self.root / "known.csv"
        known.write_text("DOI\n10.1234/one\n", encoding="utf8")
        # A DOI hit counts for coverage even when it needs a separate version check.
        for reference in (known, self.ris, source):
            with self.subTest(reference=reference):
                result = coverage(str(reference), str(first), self.parent, second=str(second))
                self.assertTrue(result.attention)
                text = result.report.read_text(encoding="utf8")
                self.assertIn("两次原始记录文件不同", text)
                self.assertIn("已保留的 1 个 DOI 需先核对版本", text)
                data = json.loads(result.report.with_suffix(".json").read_bytes())
                self.assertEqual(data["runs"][0]["version_check_dois"], ["10.1234/one"])
                self.assertEqual(data["runs"][1]["retained"], ["10.1234/one"])
                with result.report.with_suffix(".csv").open(encoding="utf-8-sig", newline="") as stream:
                    row, = csv.DictReader(stream)
                self.assertIn("第一次", row["版本线索来自"])
                self.assertEqual("书目" in row["版本线索来自"], reference == source)
        self.assertEqual(json.loads((second / "review_ready.json").read_bytes()), [])

    def test_reference_only_warning_covers_repeated_doi_and_keeps_other_ids_private(self):
        source = self.root / "original.nbib"
        source.write_text("PMID- 12345678\nTI  - Private study\nAID - 10.1234/one [doi]\n"
                          "EIN - Other. PMID: 76543210.\n\n"
                          "PMID- 12345679\nTI  - Duplicate\nAID - 10.1234/ONE [doi]\n\n"
                          "PMID- 12345680\nTI  - Correction factor model\n\n", encoding="utf8")
        directory = screen((str(self.ris),), "sensor", self.parent).report.parent
        result = coverage(str(source), str(directory), self.parent)
        data = json.loads(result.report.with_suffix(".json").read_bytes())
        self.assertEqual(data["reference"]["version_check_rows"], [1])
        self.assertEqual((data["known_dois"], data["duplicate_rows"]), (1, 1))
        self.assertIn("已保留的 1 个 DOI 需先核对版本", result.report.read_text(encoding="utf8"))
        with result.report.with_suffix(".csv").open(encoding="utf-8-sig", newline="") as stream:
            rows = list(csv.DictReader(stream))
        self.assertEqual([row["版本线索来自"] for row in rows], ["书目", "书目", ""])
        for path in result.report.parent.iterdir():
            for token in ("12345678", "76543210", "Private study", "Duplicate"):
                self.assertNotIn(token, path.read_text(encoding="utf-8-sig"))

    def test_coverage_reports_one_run_and_never_trusts_a_tampered_screen(self):
        folder = screen((str(self.ris),), "sensor", self.parent).report.parent
        known = self.root / "known.csv"
        known.write_text("DOI\n10.1234/ONE\n10.1234/one\n10.1234/<img>\n", encoding="utf8")
        result = coverage(str(known), str(folder), self.parent)
        text = result.report.read_text(encoding="utf8")
        self.assertIn("10.1234/&lt;img&gt;", text)
        self.assertNotIn("<img>", text)
        self.assertNotIn("第二次", text)
        self.assertIn("重复 1", text)
        manifest = folder / "run_manifest.json"
        info = json.loads(manifest.read_bytes())
        info["input"]["status"] = "partial"
        manifest.write_text(json.dumps(info), encoding="utf8")
        partial = coverage(str(known), str(folder), self.parent)
        self.assertTrue(partial.attention)
        self.assertIn("输入不完整", partial.report.read_text(encoding="utf8"))
        dirs = set(self.results.iterdir())
        for missing, other in (("", ""), (self.root, ""), (folder, folder)):
            with self.assertRaises(ValueError):
                coverage(str(known), str(missing), self.parent, second=str(other))
        (folder / "literature_records.json").write_text("[]", encoding="utf8")
        with self.assertRaisesRegex(ValueError, "不一致"):
            coverage(str(known), str(folder), self.parent)
        self.assertEqual(set(self.results.iterdir()), dirs)

    def test_optional_keyword_hints_use_offline_results_and_do_not_admit_notices(self):
        self.ris.write_text("TY  - JOUR\nTI  - Looking at clouds\nKW  - Optical sensor\nER  -\n"
                            "TY  - JOUR\nTI  - Retraction: Looking at rainfall\nKW  - Optical sensor\nER  -\n",
                            encoding="utf8")
        with patch("litsearch.cli.HttpClient", side_effect=AssertionError("offline")):
            ordinary = screen((str(self.ris),), "sensor", self.parent)
            extra = screen((str(self.ris),), "sensor", self.parent, keyword_hints=True)
        self.assertNotIn("补查", ordinary.message)
        self.assertFalse((ordinary.report.parent / "library_keyword_hints.csv").exists())
        self.assertIn("初筛保留 0 条", extra.message)
        self.assertIn("补查另有 1 组线索", extra.message)
        self.assertTrue(extra.attention)
        hints = (extra.report.parent / "library_keyword_hints.csv").read_text("utf-8-sig")
        self.assertIn("Looking at clouds", hints)
        self.assertNotIn("rainfall", hints)

    def test_isolated_screen_and_repeat_with_spaces_unicode_and_literal_flag(self):
        files = (str(self.ris), str(self.enw))
        before = [Path(f).read_bytes() for f in files]
        with patch("litsearch.cli.HttpClient", side_effect=AssertionError), \
             patch("litsearch.cli.run", wraps=cli.run) as run, \
             patch.dict(os.environ, dict.fromkeys(("OPENALEX_API_KEY", "NCBI_API_KEY", "LIT_SEARCH_EMAIL"), "PRIVATE")):
            first = screen(files, "\n Optical sensor\n光学传感器\n--verify-online\n", self.parent)
            second = screen(files, "Mountains", self.parent)
        self.assertEqual(run.call_count, 2)
        for call in run.call_args_list:
            options = call.args[0]
            self.assertEqual((options.email, options.openalex_api_key, options.ncbi_api_key), ("", "", ""))
        self.assertNotEqual(first.report.parent, second.report.parent)
        self.assertIn("读入 3 条，去重后 2 条，初筛保留 1 条", first.message)
        for result in (first, second):
            self.assertTrue(result.report.is_file())
            folder = result.report.parent
            self.assertEqual(folder.parent, self.results.resolve())
            manifest = (folder / "run_manifest.json").read_text("utf8")
            self.assertNotIn("PRIVATE", manifest)
            data = json.loads(manifest)
            self.assertEqual(data["queries"], {})
            self.assertEqual(data["counts"]["review_ready"], 0)
            self.assertEqual(data["counts"]["retained"], 1)
            args = data["arguments"]
            self.assertFalse(args["verify_online"] or args["download_pdfs"])
            self.assertTrue(args["skip_pdf_extraction"])
            for key in ("cache_dir", "pdf_dir"):
                self.assertEqual(Path(args[key]).parent, folder)
        self.assertEqual([Path(f).read_bytes() for f in files], before)

    def test_id_only_screen_keeps_unnumbered_duplicates_and_does_not_borrow_a_doi(self):
        ris = "TY  - JOUR\nTI  - Optical sensor\nAU  - Lee\nPY  - 2024\n{0}ER  -\n"
        xml = "%0 Journal Article\n%T Optical sensor\n%A Lee\n%D 2024\n"
        self.ris.write_text(ris.format("DO  - 10.5555/s\n"), encoding="utf8")
        self.enw.write_text(xml, encoding="utf8")
        files = (str(self.ris), str(self.enw))
        with patch("litsearch.cli.HttpClient", side_effect=AssertionError):
            strict = screen(files, "sensor", self.parent, identifiers_only=True)
            default = screen(files, "sensor", self.parent)
        self.assertIn("去重后 2 条", strict.message)
        self.assertIn("去重后 1 条", default.message)
        self.assertTrue(strict.attention)
        report = strict.report.read_text("utf8")
        self.assertIn("仅按 DOI 或 PMID 合并", report)
        self.assertIn("单独保留 1 条", report)
        directory = strict.report.parent
        manifest = json.loads((directory / "run_manifest.json").read_bytes())
        self.assertTrue(manifest["arguments"]["merge_by_id_only"])
        self.assertEqual(manifest["id_only_separate"], 1)
        self.assertEqual(manifest["counts"]["review_ready"], 0)
        self.assertFalse((directory / "library_merge_checks.csv").exists())
        for name in ("review_queue.csv", "library_records.csv"):
            self.assertIn("仅按 DOI 或 PMID 合并", (directory / name).read_text("utf-8-sig"))
        records = json.loads((directory / "all_screened_records.json").read_bytes())
        self.assertEqual({r["doi"] for r in records}, {"10.5555/s", ""})
        self.assertTrue(all(len(r["source_ids"]) == 1 for r in records))
        self.assertNotIn("仅按 DOI 或 PMID 合并", default.report.read_text("utf8"))

    def test_tagged_text_goes_through_the_same_import_and_comparison(self):
        path = self.root / "导出.TXT"
        path.write_text(self.ris.read_text("utf8"), encoding="utf-16")
        outcome = screen((str(path),), "optical sensor", self.parent)
        self.assertIn("初筛保留 1 条", outcome.message)
        self.assertFalse(check(str(self.ris), str(path), self.parent).attention)
        path.write_text("普通笔记\n%0 Journal Article\n%T Example\n", encoding="utf8")
        with self.assertRaisesRegex(ValueError, "RIS"):
            screen((str(path),), "sensor", self.parent)

    def test_skipped_rows_are_reported_separately(self):
        with self.ris.open("a", encoding="utf8") as stream:
            stream.write("TY  - JOUR\nPY  - 2024\nER  -\n")
        result = screen((str(self.ris),), "Optical sensor", self.parent)
        self.assertTrue(result.attention)
        self.assertIn("另有 1 条未读入", result.message)
        self.assertTrue((result.report.parent / "library_import_issues.csv").is_file())

    def test_comparison_has_no_citations_by_default_and_marks_a_difference(self):
        a, b = str(self.ris), str(self.enw)
        for inputs in ((a, ""), (a, a)):
            with self.assertRaises(ValueError):
                check(*inputs, self.parent)
        with self.assertRaisesRegex(ValueError, "XML"):
            check(a, b, self.parent, True)
        self.assertEqual(list(self.results.iterdir()), [])
        with patch("litsearch.cli.HttpClient", side_effect=AssertionError):
            result = check(a, b, self.parent)
            self.assertTrue(result.attention)
            self.assertIn("查看差异", result.message)
            for folder in ("first", "second"):
                path = self.root / folder
                path.mkdir()
                write_references(path, [SAMPLE])
            first = str(self.root / "first" / "review_references.xml")
            second = str(self.root / "second" / "review_references.xml")
            result = check(first, second, self.parent)
        self.assertTrue(result.report.is_file())
        self.assertFalse(result.attention)
        self.assertNotIn("临时引文", result.message)
        self.assertFalse((result.report.parent / "endnote_citations.csv").exists())
        with self.assertRaisesRegex(ValueError, "完整运行目录"):
            check(first, second, self.parent, True)

    def test_offline_import_exercise_is_repeatable_without_reading_any_selected_library(self):
        with self.assertRaisesRegex(ValueError, "保存结果"):
            practice("")
        with patch("litsearch.cli.run", side_effect=AssertionError), patch("socket.create_connection",
                                                                         side_effect=AssertionError):
            demo = practice(self.parent)
            repeat = practice(self.parent)
        self.assertNotEqual(demo.report.parent, repeat.report.parent)
        self.assertEqual(demo.report.read_bytes(), repeat.report.read_bytes())
        self.assertFalse(demo.attention)
        path = demo.report.parent
        self.assertEqual(set(p.name for p in path.iterdir()),
                         {"sample.xml", "sample.ris", "sample.bib", "index.html", "comparison", "search-fields"})
        guide = demo.report.read_text(encoding="utf8")
        for word in ("虚构", "EndNote", "导回核对", "sample.xml", "sample.ris", "sample.bib"):
            self.assertIn(word, guide)
        self.assertNotIn("10.1234/one", guide)
        self.assertFalse(check(str(path / "sample.xml"), str(path / "sample.ris"), self.parent).attention)
        report = json.loads((path / "comparison" / "library_check.json").read_text(encoding="utf8"))
        self.assertEqual(report["status"], "needs_review")
        self.assertEqual((report["counts"]["changed"], report["counts"]["unresolved"]), (1, 1))
        self.assertNotIn("endnote_citations", report)

    def test_table_review_rejects_other_files_page_ranges_and_incompatible_modes_before_export(self):
        source = self.root / "扫描.PNG"
        source.write_bytes(b"test")
        with patch("litsearch.library_actions.export_document") as export:
            for name in ("", self.ris, self.root / "missing.pdf", self.root):
                with self.assertRaisesRegex(ValueError, "PDF"):
                    review_table(str(name), "1", self.parent)
            for page in ("", "0", "-3", "1,3", "2-3", "2.5", "2" * 5000):
                with self.assertRaisesRegex(ValueError, "页码"):
                    review_table(str(source), page, self.parent)
            for option in ({"mode": "left"}, {"mode": "right"}, {"mode": "none"}, {"language": "auto"}):
                with self.assertRaises(ValueError):
                    review_table(str(source), "1", self.parent, **option)
            with self.assertRaisesRegex(ValueError, "文件夹"):
                review_table(str(source), "1", "")
            export.assert_not_called()
        self.assertEqual(list(self.results.iterdir()), [])

    def test_rejected_layout_is_not_a_located_table_and_does_not_hide_an_ocr_error(self):
        source = self.root / "columns.pdf"
        source.write_bytes(b"test")
        errors = [{"layer": "table_detection"}]
        report = {"pages": [{"page": 2}], "errors": [{"page": 2, "errors": errors}],
                  "tables": [{"status": "untrusted", "cells": [], "page": 2}]}
        summary = {"review_html": str(self.results / "table_review.html"),
                   "tables_with_cells": 0, "without_cells": 1}
        with patch("litsearch.library_actions.export_document", return_value=(report, summary)):
            result = review_table(str(source), "2", self.parent)
            self.assertTrue(result.attention)
            self.assertIn("未找到可靠的表格", result.message)
            self.assertNotIn("定位到表格", result.message)
            errors.append({"layer": "ocr", "error": "timeout"})
            self.assertIn("OCR 未完成", review_table(str(source), "2", self.parent).message)
            errors.pop()
            summary["located_only_regions"] = 1
            self.assertIn("只定位到表格区域", review_table(str(source), "2", self.parent).message)

    def test_companion_keeps_ocr_failures_visible_with_native_tables(self):
        source = self.results / "source.pdf"
        xml = self.results / "article.xml"
        for file in (source, xml):
            file.touch()
        report = {"errors": [{"layer": "ocr", "error": "Tesseract executable missing"}],
                  "pages": [{}], "tables": [{"cells": [{}]}],
                  "xml_comparison": {"native_tables": 2, "matched_tables": 1, "skipped": [{"page": 1}]}}
        summary = {"tables_with_cells": 2, "review_html": str(self.results / "table_review.html")}
        with patch("litsearch.library_actions.export_document", return_value=(report, summary)):
            result = review_table(str(source), "1", self.parent, compare_jats=str(xml))
        self.assertIn("未找到 Tesseract", result.message)
        self.assertIn("1/2", result.message)
        self.assertTrue(result.attention)

    def test_desktop_recommends_whole_page_on_a_split_table(self):
        source = self.root / "split.pdf"
        source.write_bytes(b"test")
        report = {"pages": [{}], "errors": [{"page": 1, "errors": [{"layer": "ocr_check_split"}]}]}
        with patch("litsearch.library_actions.export_document",
                   return_value=(report, {"review_html": str(self.results / "table_review.html")})):
            result = review_table(str(source), "1", self.parent, mode="left")
            self.assertTrue(result.attention)
            self.assertIn("整页复查", result.message)
            report["errors"][0]["errors"] = [{"layer": "ocr_check_parallel"}]
            result = review_table(str(source), "1", self.parent, mode="right")
            self.assertTrue(result.attention)
            self.assertIn("并排", result.message)

    def test_table_review_requests_only_one_page_and_preserves_second_only_candidates(self):
        report = {"pages": [{"ocr_check": {"unmatched_check_cells": 5}}], "errors": []}
        summary = {"review_html": str(self.results / "table_review.html"), "tables_with_cells": 0}
        with patch("litsearch.library_actions.export_document", return_value=(report, summary)) as export:
            for suffix, mode, dpi, side, layout in (
                (".PDF", "auto", None, None, None), (".pdf", "page", 290, None, None),
                (".pdf", "left", 290, "left", None), (".pdf", "right", 290, "right", None),
                (".pdf", "deskew", 290, None, None), (".png", "deskew", None, None, "column"),
                (".tif", "page", None, None, "column"),
            ):
                source = self.root / ("A" + suffix)
                source.write_bytes(b"test")
                result = review_table(str(source), " 03 ", self.parent, mode=mode, language="chi_sim+eng",
                                      tessdata_dir=str(self.root))
                self.assertTrue(result.attention)
                self.assertIn("仅在复查", result.message)
                self.assertEqual(str(result.report), summary["review_html"])
                path, opts, out = export.call_args.args
                self.assertEqual((path, out.parent, out.exists()), (source, self.results, False))
                self.assertEqual((opts.pages, opts.max_pages, opts.language), ("3", 1, "chi_sim+eng"))
                self.assertEqual(opts.tessdata_dir, str(self.root))
                self.assertEqual(opts.ocr, "auto" if mode == "auto" else "always")
                self.assertEqual((opts.ocr_check_dpi, opts.ocr_check_side, opts.ocr_check_layout), (dpi, side, layout))
                self.assertEqual(opts.ocr_check_deskew, mode == "deskew")
                self.assertEqual(export.call_args.kwargs, {"review_html": True, "review_xlsx": True})
                opts.validate()

    def test_desktop_mentions_retained_values_when_second_reading_has_no_cells(self):
        source = self.root / "scan.png"
        source.write_bytes(b"test")
        check = {"compared_cells": 0, "different_cells": 0, "unmatched_cells": 10, "unmatched_check_cells": 0}
        report = {"pages": [{"ocr_check": check}], "errors": [{"layer": "ocr_comparison"}], "tables": []}
        summary = {"review_html": str(self.results / "table_review.html"), "tables_with_cells": 1, "status": "partial"}
        with patch("litsearch.library_actions.export_document", return_value=(report, summary)):
            result = review_table(str(source), "1", self.parent, mode="page")
            self.assertTrue(result.attention)
            self.assertIn("复查未能拆出表格", result.message)
            self.assertIn("已保留首读", result.message)
            check.update(compared_cells=8, different_cells=3, unmatched_cells=2)
            result = review_table(str(source), "1", self.parent, mode="page")
            self.assertIn("对照 8 格，其中 3 格读数不同", result.message)
            self.assertIn("首读 2 格", result.message)

    def test_desktop_keeps_ocr_failures_visible_even_if_the_pdf_has_cells(self):
        source = self.root / "source.pdf"
        source.write_bytes(b"test")
        summary = {"review_html": str(self.results / "table_review.html"), "tables_with_cells": 1, "status": "partial"}
        issue = {"layer": "ocr_check", "error": "Tesseract executable missing"}
        report = {"pages": [{}], "errors": [{"page": 1, "errors": [issue]}]}
        with patch("litsearch.library_actions.export_document", return_value=(report, summary)):
            for error, message in (("Tesseract executable missing", "未找到 Tesseract"), ("timeout", "OCR 未完成")):
                issue["error"] = error
                result = review_table(str(source), "1", self.parent, mode="page")
                self.assertTrue(result.attention)
                self.assertIn(message, result.message)
            summary["missing_ocr_languages"] = ["chi_sim"]
            result = review_table(str(source), "1", self.parent, language="chi_sim+eng")
            self.assertTrue(result.attention)
            self.assertIn("chi_sim", result.message)
            self.assertIn("语言包目录", result.message)
        with patch("litsearch.library_actions.export_document", side_effect=ParseError("--tessdata-dir")):
            with self.assertRaisesRegex(ValueError, "语言包目录"):
                review_table(str(source), "1", self.parent, tessdata_dir="no-such-folder")
        with patch("litsearch.library_actions.export_document", side_effect=ParseError("Missing pdfplumber")):
            with self.assertRaisesRegex(ValueError, "parsing"):
                review_table(str(source), "1", self.parent)
        self.assertEqual(list(self.results.iterdir()), [])

    def test_no_tk_needed_for_help_or_other_tools(self):
        with patch.dict(sys.modules, {"tkinter": None}):
            with self.assertRaises(SystemExit) as quit_help, contextlib.redirect_stdout(io.StringIO()):
                library_assistant.main(["--help"])
            self.assertEqual(quit_help.exception.code, 0)
            with contextlib.redirect_stderr(io.StringIO()) as error:
                self.assertEqual(library_assistant.main([]), 2)
            self.assertIn("literature-library-check", error.getvalue())

    def test_launch_failure_without_a_display(self):
        class NoDisplay:
            TclError = RuntimeError

            @staticmethod
            def Tk():
                raise RuntimeError("headless")

        with patch.dict(sys.modules, {"tkinter": NoDisplay}), contextlib.redirect_stderr(io.StringIO()) as error:
            self.assertEqual(library_assistant.main([]), 2)
        self.assertIn("图形窗口", error.getvalue())
