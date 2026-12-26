"""Optional search-field comparisons use only paired, invented local entries."""
from __future__ import annotations

import csv
import hashlib
import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

from litsearch.library_actions import check
from litsearch.library_check import compare_files, main


class MigrationChecks(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.out = self.root / "result"

    def write(self, name, body, encoding="utf-8"):
        target = self.root / name
        target.write_text(body, encoding=encoding)
        return target

    @staticmethod
    def ris(index, fields="", doi=None):
        identifier = "" if doi == "" else "DO  - 10.5555/" + (doi or str(index)) + "\n"
        return f"TY  - JOUR\nTI  - Report {index}\n{identifier}{fields}ER  -\n"

    def run_check(self, first, second):
        return compare_files(first, second, self.out, check_search_fields=True)

    def rows(self):
        with (self.out / "library_check.csv").open(encoding="utf-8-sig", newline="") as f:
            return list(csv.DictReader(f))

    def test_comparison_rows_retain_every_checked_field_but_no_abstract_or_review_flags(self):
        from litsearch.library_check import _FIELDS
        from litsearch.library_import import read_for_check, read_library

        text = ("AU  - Doe, A\nJO  - Measurements\nPY  - 2025\nVL  - 7\nIS  - 8\nSP  - 2\nEP  - 12\n"
                "AN  - PMID: 4567\nPB  - Publisher\nSN  - 1234-5678\nC7  - e28\nAB  - PRIVATE\n")
        source = self.write("original.ris", "TY  - JOUR\nER  -\n" + self.ris(1, text))
        normal, info, issues = read_library(source)
        slim, metadata, errors = read_for_check(source)
        self.assertEqual((metadata, errors), (info, issues))
        self.assertEqual(slim[0].position, 2)
        self.assertEqual(normal[0].abstract, "PRIVATE")
        for key in _FIELDS:
            self.assertEqual(getattr(slim[0], key), getattr(normal[0], key))
        for key in ("abstract", "review_status", "identity_checks", "pdf_file", "evidence", "url"):
            self.assertFalse(hasattr(slim[0], key))

    def test_duplicate_title_including_linked_record_cannot_hint_a_unique_location(self):
        a = self.write("a.ris", self.ris(1) + self.ris(2))
        b = self.write("b.ris", self.ris(1, doi="x") + self.ris(1, doi="2") + self.ris(1, doi="y"))
        data = self.run_check(a, b)
        self.assertEqual(data["counts"]["unresolved"], 1)
        self.assertEqual(data["counts"]["changed"], 1)
        self.assertEqual(data["counts"]["unpaired_returned"], 2)
        self.assertEqual(self.rows()[0]["导回序号"], "")
        self.assertEqual(data["search_fields"]["compared_pairs"], 1)

    def test_cli_detects_losses_without_copying_private_fields_or_digests(self):
        original = self.write("first.ris", self.ris(1, "AB  - SECRET_ABSTRACT\nKW  - SECRET_TAG\nN1  - SECRET_NOTE\n")
                              + self.ris(2, "N2  - A wrapped\n      summary\nKW  - a\nKW  - b\n"))
        returned = self.write("after.enw", "%0 Journal Article\n%T Report 2\n%R 10.5555/2\n"
                              "%X A wrapped summary\n%K b; a; a\n\n%0 Journal Article\n"
                              "%T Report 1\n%R 10.5555/1\n%Z SECRET_TAG\n", "utf-16")
        basic = compare_files(original, returned, self.root / "basic")
        self.assertNotIn("search_fields", basic)
        self.assertEqual(basic["status"], "matched")
        log = io.StringIO()
        with redirect_stdout(log):
            status = main(["--original", str(original), "--returned", str(returned),
                           "--out-dir", str(self.out), "--check-search-fields"])
        self.assertEqual(status, 1)
        result = json.loads((self.out / "library_check.json").read_text(encoding="utf-8"))
        self.assertEqual(result["counts"]["exact"], 1)
        self.assertEqual(result["counts"]["changed"], 1)
        stats = result["search_fields"]
        self.assertEqual((stats["compared_pairs"], stats["changed_pairs"]), (2, 1))
        for name in ("abstract", "keywords"):
            self.assertEqual(stats[name]["only_original"], 1)
            self.assertEqual(stats[name]["same"], 1)
        self.assertEqual([(r["原文件序号"], r["导回序号"], r["核对项"], r["导回值"]) for r in self.rows()],
                         [("1", "2", "摘要", "未见"), ("1", "2", "书目关键词", "未见")])
        output = log.getvalue() + "".join(p.read_text(encoding="utf-8-sig") for p in self.out.iterdir())
        self.assertNotIn("SECRET", output)
        for word in ("SECRET_TAG", "SECRET_ABSTRACT"):
            self.assertNotIn(hashlib.sha256(word.encode()).hexdigest(), output)
        self.assertIn("仅原文件有", output)
        self.assertFalse((self.out / "review_ready.json").exists())

    def test_content_changes_with_equal_lengths_or_counts_are_visible(self):
        before = self.write("one.ris", self.ris(1, "AB  - 0.15 mM\nKW  - α-form\n") + self.ris(2))
        after = self.write("two.bib", "@article{x,title={Report 1},doi={10.5555/1},abstract={0.51 mM},"
                           "keywords={β-form}}\n@article{z,title={Report 2},doi={10.5555/2},keywords={PRIVATE}}")
        data = self.run_check(before, after)
        self.assertEqual(data["search_fields"]["changed_pairs"], 2)
        self.assertEqual(data["search_fields"]["keywords"]["only_returned"], 1)
        self.assertEqual(data["search_fields"]["keywords"]["changed"], 1)
        self.assertEqual(data["search_fields"]["abstract"]["empty_both"], 1)
        self.assertEqual(sum("内容有变" in r["导回值"] for r in self.rows()), 2)
        result = check(str(before), str(after), str(self.root), check_search_fields=True)
        self.assertTrue(result.attention)
        self.assertIn("摘要或关键词待查 2 条", result.message)

    def test_conflicting_abstracts_and_unreadable_tags_do_not_count_as_absent(self):
        before = self.write("first.ris", self.ris(1, "AB  - same\nN2  - conflicting\n"))
        returned = self.write("second.xml", '<xml><records><record><ref-type name="Journal Article">17</ref-type>'
                              '<titles><title>Report 1</title></titles><electronic-resource-num>10.5555/1'
                              '</electronic-resource-num><abstract>same<note>SECRET</note></abstract>'
                              '<keywords><keyword><note>SECRET</note></keyword></keywords></record></records></xml>')
        data = self.run_check(before, returned)
        self.assertEqual(data["search_fields"]["abstract"]["uncertain"], 1)
        self.assertEqual(data["search_fields"]["keywords"]["uncertain"], 1)
        self.assertEqual(data["difference_counts"], {"摘要": 1, "书目关键词": 1})
        self.assertIn("多份不同摘要", self.rows()[0]["原值"])
        self.assertNotIn("SECRET", str(self.rows()))

    def test_unpaired_entries_never_use_a_matching_abstract_or_keyword_as_an_identifier(self):
        body = self.ris(1, "KW  - same\nAB  - same\n", doi="") + self.ris(2) + self.ris(3, doi="2")
        result = self.run_check(self.write("a.ris", body), self.write("b.ris", body))
        self.assertEqual(result["counts"]["unresolved"], 3)
        self.assertEqual(result["search_fields"]["compared_pairs"], 0)
        self.assertIn("无法比较", (self.out / "library_check.html").read_text(encoding="utf8"))

    def test_skipped_record_does_not_shift_the_following_comparison(self):
        before = self.write("one.ris", "TY  - JOUR\nKW  - Private\nER  -\n" + self.ris(1, "KW  - key\n"))
        after = self.write("two.ris", self.ris(1))
        stats = self.run_check(before, after)["search_fields"]
        self.assertEqual(stats["compared_pairs"], 1)
        row = self.rows()[-1]
        self.assertEqual((row["原文件序号"], row["导回序号"], row["核对项"]), ("2", "1", "书目关键词"))

    def test_explicit_xml_keyword_boundaries_and_commas_are_preserved(self):
        xml = ('<xml><records><record><ref-type name="Journal Article">17</ref-type>'
               '<titles><title>Report 1</title></titles><electronic-resource-num>10.5555/1'
               '</electronic-resource-num><keywords><keyword>a, b</keyword><keyword>c; d</keyword>'
               '</keywords></record></records></xml>')
        before = self.write("first.xml", xml)
        after = self.write("second.ris", self.ris(1, "KW  - a, b\nKW  - c; d\n"))
        data = self.run_check(before, after)
        self.assertEqual(data["search_fields"]["keywords"]["changed"], 1)
        self.assertEqual(self.rows()[0]["原值"], "2 项")
        self.assertIn("3 项", self.rows()[0]["导回值"])

    def test_comma_packed_keywords_are_a_hint_and_never_clear_other_changes(self):
        separate = "KW  - Group A\nKW  - Group B > 5\n"
        before = self.write("a.ris", "".join(self.ris(i, separate) for i in range(1, 5)))
        after = self.write("b.ris", self.ris(1, "KW  - Group B > 5, Group A\n")
                           + self.ris(2, "KW  - Group A, Group B\n")
                           + self.ris(3, "KW  - Group B > 5, Group A\nAB  - Added\n")
                           + self.ris(4, "KW  - Group A, Group B > 5\nPY  - 2024\n"))
        result = self.run_check(before, after)
        self.assertEqual(result["status"], "needs_review")
        self.assertEqual(result["counts"]["changed"], 4)
        self.assertEqual(result["search_fields"]["keywords"]["grouping"], 3)
        self.assertEqual(result["search_fields"]["keywords"]["changed"], 1)
        self.assertEqual(result["keyword_grouping_only_records"], 1)
        for row in self.rows():
            self.assertEqual(row["核对顺序"][0], "3" if row["原文件序号"] == "1" else "2")
        page = (self.out / "library_check.html").read_text(encoding="utf8")
        self.assertIn("1 条只需核对关键词分隔", page)
        self.assertLess(page.index("Report 2"), page.index("Report 1"))
        self.assertNotIn("Group A", page)
        reverse = compare_files(after, before, self.root / "reverse", check_search_fields=True)
        self.assertEqual(reverse["search_fields"]["keywords"], result["search_fields"]["keywords"])

    def test_ambiguous_single_terms_must_not_be_marked_identical(self):
        before = self.write("a.ris", self.ris(1, "KW  - 2,4-isomer\n"))
        after = self.write("b.ris", self.ris(1, "KW  - 2\nKW  - 4-isomer\n"))
        result = self.run_check(before, after)
        self.assertEqual(result["status"], "needs_review")
        self.assertEqual(result["counts"]["exact"], 0)
        self.assertEqual(result["search_fields"]["keywords"]["grouping"], 1)

    def test_unreadable_bibtex_macro_never_looks_like_an_empty_keyword_field(self):
        before = self.write("a.bib", "@article{x,title={Report 1},doi={10.5555/1},keywords=PRIVATE_MACRO}")
        after = self.write("b.ris", self.ris(1))
        result = self.run_check(before, after)
        self.assertEqual(result["search_fields"]["keywords"]["uncertain"], 1)
        self.assertEqual(result["search_fields"]["keywords"]["empty_both"], 0)
        self.assertNotIn("PRIVATE_MACRO", str(self.rows()))

    def test_oversized_keyword_list_cannot_silently_compare_as_equal(self):
        data = self.ris(1, "KW  - " + ";".join(f"Term-{i}" for i in range(4097)) + "\n")
        result = self.run_check(self.write("a.ris", data), self.write("b.ris", data))
        self.assertEqual(result["status"], "needs_review")
        self.assertEqual(result["search_fields"]["keywords"]["uncertain"], 1)
        self.assertIn("手动核对", self.rows()[0]["原值"])
