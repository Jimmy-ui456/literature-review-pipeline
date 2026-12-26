"""Synthetic, offline PubMed text exports and paired library checks."""
from __future__ import annotations

import csv
import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from litsearch.library_actions import check, screen
from litsearch.library_check import compare_files
from litsearch.library_import import LibraryKeywordHints, read_library, read_libraries
from litsearch.review_queue import _version_note


SAMPLE = """PMID- 123
OWN - NLM
IS  - 1234-567X (Electronic)
IS  - 1234-567X (Linking)
IS  - 2345-6789 (Print)
VI  - 7
IP  - 2
DP  - 2025 Mar 3
TI  - Example of a fiber
      optic measurement.
PG  - e123
LID - 10.0000/Example+1 [doi]
AB  - The instrument uses a
      calibrated β-sensor.
FAU - Smith, John
AU  - Smith J
AD  - PRIVATE_ADDRESS
      PRIVATE_LINE
AU  - Doe F
CN  - Example Group
PT  - Journal Article
JT  - Sample Journal
TA  - Samp J
PMC - PMC456
OT  - signal processing
OT  - field test
MH  - PRIVATE_SUBJECT
COIS- PRIVATE_DISCLOSURE
DEP - 20240102
AID - S123 [pii]
AID - 10.0000/example+1 [doi]
SO  - Sample Journal. PRIVATE_CITATION
"""


class PubmedTextTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name)

    def save(self, name, content):
        path = self.folder / name
        path.write_bytes(content.encode("utf-8"))
        return path

    def test_column_roles_order_wrapping_and_opt_in_keywords(self):
        file = self.save("test.NBIB", "\ufeff\n" + SAMPLE.replace("\n", "\r\n"))
        other = self.save("同一格式.txt", SAMPLE)
        terms = LibraryKeywordHints(("signal processing", "processing field", "private_subject"))
        rows, info, issues = read_libraries([file, other], keyword_hints=terms)
        self.assertFalse(issues)
        self.assertEqual(info["imported"], 2)
        self.assertEqual(terms.checked, 2)
        self.assertEqual(terms.by_entry, {(1, 1): ("signal processing",), (2, 1): ("signal processing",)})
        for n, row in enumerate(rows, 1):
            self.assertEqual(row.source_ids, [f"pubmed_nbib:{n}:1"])
            self.assertEqual((row.doi, row.pmid, row.pmcid), ("10.0000/example+1", "123", "PMC456"))
            self.assertEqual(row.title, "Example of a fiber optic measurement.")
            self.assertEqual(row.abstract, "The instrument uses a calibrated β-sensor.")
            self.assertEqual(row.authors, ["Smith, John", "Doe F", "Example Group"])
            self.assertEqual((row.year, row.journal, row.volume, row.issue, row.pages),
                             ("2025", "Sample Journal", "7", "2", "e123"))
            self.assertEqual(row.standard_numbers, ["1234-567X", "2345-6789"])
            self.assertEqual(row.publication_types, ["Journal Article"])
            self.assertFalse(row.pdf_urls)
            self.assertNotRegex(str(row.to_dict()), "PRIVATE|signal processing|field test")

    def test_invalid_or_conflicting_identifiers_are_not_assigned_to_another_title(self):
        failures = [SAMPLE.replace("PMID- 123", "PMID- 0"), SAMPLE.replace("PMC456", "PRIVATE"),
                    SAMPLE + "PMC - PMC444\n", SAMPLE + "AID - 10.0000/other [doi]\n",
                    SAMPLE + "LID - PRIVATE [doi]\n", SAMPLE + "LID - [doi]\n",
                    SAMPLE + "AID - 10.0000/example [doi] PRIVATE\n", SAMPLE + "TI  - Other title\n"]
        text = "\n".join(failures + ["PMID- 456\nTI  - Valid\nAID - 10.0000/ignored [pii]\n"])
        records, info, issues = read_library(self.save("conflicts.nbib", text))
        self.assertEqual([r["文件内序号"] for r in issues], list(range(1, len(failures) + 1)))
        self.assertEqual((info["imported"], records[0].pmid, records[0].doi), (1, "456", ""))
        self.assertNotIn("PRIVATE", str(issues))

    def test_missing_separator_and_mixed_formats_are_rejected_without_printing_content(self):
        for i, content in enumerate(("TI  - Missing header\n", SAMPLE + "PMID- 456\nTI  - PRIVATE\n",
                                     SAMPLE + "\nAB  - PRIVATE\n", SAMPLE + "TY  - JOUR\n",
                                     SAMPLE + "  AD  - PRIVATE\n", SAMPLE + "\n      PRIVATE\n",
                                     "PMID- 123\nTI  - Valid\nAB  - Example\n      AD  - PRIVATE\n",
                                     "PMID- 123\nTI  - Title\n      %Z PRIVATE\n")):
            with self.subTest(i=i):
                with self.assertRaises(ValueError) as error:
                    read_library(self.save(str(i) + ".nbib", content))
                self.assertNotIn("PRIVATE", str(error.exception))
        with self.assertRaises(ValueError):
            read_library(self.save("combined.ris", "TY  - JOUR\nTI  - Example\nAB  - Text\n" + SAMPLE + "ER  -\n"))

    def test_multiple_links_keep_their_direction_and_distinct_ids(self):
        markers = ("EFR - Example. PMID: 789\nEIN - Example. PMID: 321\nEIN - Example. PMID: 654\n"
                   "EIN - Duplicate. PMID: 321\nRIN - No ID provided\nECF - Self. PMID: 123\n"
                   "UIN - Multiple. PMID: 11 and PMID: 22\nCIN - Comment. PMID: 888\n")
        rows, _, _ = read_library(self.save("notice.nbib", SAMPLE + markers))
        row, = rows
        self.assertEqual((row.pmid, len(row.source_notices)), ("123", 6))
        note = _version_note(row)
        for part in ("被更正原文 PMID 789", "更正通知 PMID 321", "更正通知 PMID 654",
                     "撤稿通知待查", "声明涉及的原文待查", "更新版待查"):
            self.assertEqual(note.count(part), 1)
        self.assertNotRegex(note, "888|123|11|22")

    def test_migration_checks_distinguish_loss_of_identifiers_links_and_abstract(self):
        original = self.save("original.nbib", SAMPLE + "ROF - Related. PMID: 348\n")
        other = self.save("returned.txt", SAMPLE.replace("PMC - PMC456\n", "").replace(
            "AB  - The instrument uses a\n      calibrated β-sensor.\n", "").replace("OT  - field test\n", ""))
        result = compare_files(original, other, self.folder / "out", check_search_fields=True)
        self.assertEqual(result["counts"]["changed"], 1)
        self.assertEqual(result["difference_counts"], {"PMCID": 1, "PubMed 关联通知": 1, "摘要": 1, "书目关键词": 1})
        with (self.folder / "out" / "library_check.csv").open(encoding="utf-8-sig", newline="") as stream:
            changes = list(csv.DictReader(stream))
        self.assertEqual({x["核对顺序"] for x in changes}, {"1 读取或编号"})
        self.assertIn("被撤稿原文 PMID 348", str(changes))
        self.assertNotRegex(str(changes), "PRIVATE|calibrated|field test")
        exact = compare_files(original, self.save("copy.nbib", original.read_text("utf8")),
                              self.folder / "same", check_search_fields=True)
        self.assertEqual(exact["status"], "matched")

    def test_uncertain_notice_id_is_never_truncated_to_a_plausible_target(self):
        ids = ("456/789", "456.7", "456-789", "456 (uncertain)", "456 or 789", "456a",
               "bad PMID: 456", "456; PMID: invalid", "456\u200b", "0456")
        for target in ids:
            with self.subTest(target=target):
                rows, _, _ = read_library(self.save("notice.nbib", SAMPLE + f"RIN - Notice. PMID: {target}\n"))
                self.assertEqual(rows[0].source_notices, [{"source": "pubmed", "type": "retraction in"}])
                self.assertIn("撤稿通知待查", _version_note(rows[0]))
        rows, _, _ = read_library(self.save("wrap.nbib", SAMPLE + "RIN - Notice. PMID:\n      456.\n"))
        self.assertEqual(rows[0].source_notices[0]["pmid"], "456")

    def test_notice_and_publication_type_changes_prioritize_a_pair_only_once(self):
        before = self.save("before.nbib", SAMPLE + "EIN - Notice. PMID: 789\nPT  - Published Erratum\n")
        after = self.save("after.nbib", SAMPLE)
        changed = self.save("wrong.nbib", SAMPLE + "EFR - Correction. PMID: 789\nPT  - Preprint\n")
        for left, right, mark, label in (
                (before, after, "only_original", "仅原文件有"), (after, before, "only_returned", "仅导回有"),
                (before, changed, "changed", "两边标记不同")):
            with self.subTest(direction=mark):
                result = check(str(left), str(right), str(self.folder))
                self.assertIn("先核对 1 条记录的通知或版本标记", result.message)
                data = json.loads((result.report.parent / "library_check.json").read_bytes())
                self.assertEqual(data["version_checks"], {"records": 1, mark: 2})
                self.assertEqual(data["counts"]["changed"], 1)
                self.assertIn(f"{label} 2 处", result.report.read_text("utf-8"))
                with (result.report.parent / "library_check.csv").open(encoding="utf-8-sig", newline="") as stream:
                    rows = list(csv.DictReader(stream))
                self.assertEqual({r["核对项"] for r in rows}, {"文献类型", "PubMed 关联通知"})
                self.assertEqual({r["版本核对"] for r in rows}, {label})
                self.assertEqual({r["核对顺序"] for r in rows}, {"1 读取或编号"})
        ordinary = self.save("ordinary.nbib", SAMPLE + "PT  - Multicenter Study\n")
        self.assertNotIn("version_checks", compare_files(after, ordinary, self.folder / "usual"))
        self.assertNotIn("version_checks", compare_files(before, self.save("copy.nbib",
                         before.read_text(encoding="utf8")), self.folder / "equal"))

    def test_acronyms_are_prose_but_misplaced_private_or_foreign_fields_are_not(self):
        start = "PMID- 123\nTI  - Subject\nAB  - Measurements on\n      "
        for phrase in ("DNA - damage.", "N1-methyl", "IC50 - reported", "MRI - results", "B1 - data", "is - 2"):
            rows, _, _ = read_library(self.save("phrase.nbib", start + phrase))
            self.assertEqual(rows[0].abstract, "Measurements on " + phrase)
        for prefix in ("N1  -", "L1  - ", "AD  -", "U5  - ", "COIS- ", "%Z", "%>", "<record>"):
            with self.subTest(prefix=prefix), self.assertRaises(ValueError) as error:
                read_library(self.save("mixed.nbib", start + prefix + "PRIVATE"))
            self.assertNotIn("PRIVATE", str(error.exception))

    def test_two_distinct_abstracts_skip_only_the_conflicted_record_even_in_a_comparison(self):
        data = ("PMID- 1\nTI  - One\nAB  - First\nAB  - PRIVATE\n\n"
                "PMID- 2\nTI  - Two\nAB  - Same\nAB  - Same\n")
        original = self.save("mixed.nbib", data)
        rows, _, issues = read_library(original)
        self.assertEqual([row.pmid for row in rows], ["2"])
        self.assertIn("摘要", issues[0]["未导入原因"])
        self.assertNotIn("PRIVATE", str(issues))
        report = compare_files(original, self.save("copy.nbib", data), self.folder / "compared")
        self.assertEqual(report["status"], "needs_review")

    def test_screen_suggests_observed_spelling_only_and_keeps_original_results(self):
        sample = ("PMID- 7\nTI  - Observation of beta-arbutin.\n\n"
                  "PMID- 8\nTI  - Observation of alpha-arbutin.\n\n"
                  "PMID- 9\nTI  - Arbutin without a qualifier.\n\n"
                  "PMID- 10\nTI  - Beta-arbutin data.\nRIN - Notice. PMID: 456\n")
        path = self.save("mixed.nbib", sample)
        with patch("litsearch.cli.HttpClient", side_effect=AssertionError):
            first = screen((str(path),), "β-arbutin", str(self.folder))
            self.assertEqual(first.suggestions, ("beta-arbutin",))
            self.assertIn("1 条写法线索", first.message)
            self.assertIn("1 条来源通知", first.message)
            self.assertIn("初筛保留 0 条", first.message)
            before = hashlib.sha256(first.report.read_bytes()).hexdigest()
            other = screen((str(path),), "β-arbutin\nbeta-arbutin", str(self.folder))
        self.assertFalse(other.suggestions)
        self.assertNotEqual(other.report.parent, first.report.parent)
        self.assertEqual(before, hashlib.sha256(first.report.read_bytes()).hexdigest())
        for result in (first, other):
            self.assertEqual(json.loads((result.report.parent / "review_ready.json").read_bytes()), [])
            self.assertIn("PubMed 所列撤稿通知 PMID 456",
                          (result.report.parent / "review_queue.csv").read_text("utf-8-sig"))

    def test_pmcid_can_reveal_a_conflict_but_never_pair_libraries_by_itself(self):
        def paper(extra, pmc="PMC321"):
            return "@article{x,title={Example},pmcid={" + pmc + "}" + extra + "}"

        doi = ",doi={10.0000/x}"
        pmid = ",pmid={123}"
        cases = [("", "", "PMC321"), (doi, "", "PMC321"), (doi, pmid, "PMC321"),
                 (pmid, doi, "PMC321"), (doi, doi, "PMC654"), (pmid, pmid, "PMC654")]
        for i, (left, right, pmc) in enumerate(cases):
            with self.subTest(i=i):
                folder = self.folder / str(i)
                result = compare_files(self.save("a.bib", paper(left)), self.save("b.bib", paper(right, pmc)),
                                       folder, check_search_fields=True)
                self.assertEqual(result["status"], "needs_review")
                self.assertEqual(result["search_fields"]["compared_pairs"], 0)
                self.assertEqual(result["counts"]["unresolved"], 1)
                self.assertEqual(result["counts"]["unpaired_returned"], 1)
                if pmc == "PMC321":
                    self.assertIn("PMCID", (folder / "library_check.csv").read_text("utf-8-sig"))
        for i, key in enumerate((doi, pmid)):
            result = compare_files(self.save("a.bib", paper(key)), self.save("b.bib", paper(key)),
                                   self.folder / f"ok-{i}", check_search_fields=True)
            self.assertEqual(result["status"], "matched")
            self.assertEqual(result["search_fields"]["compared_pairs"], 1)

    def test_migrated_jabref_issue_and_serial_fields_do_not_hide_conflicts(self):
        base = ("@article{x,title={Example},doi={10.0000/x},issue={4},"
                "Electronic-ISSN={1234-567X},Linking-ISSN={1234-567X},Print-ISSN={2345-6789},pmcid={PMC321}")
        bib = self.save("jabref.bib", base + "}")
        rows, _, _ = read_library(bib)
        self.assertEqual((rows[0].issue, rows[0].pmcid), ("4", "PMC321"))
        self.assertEqual(rows[0].standard_numbers, ["1234-567X", "2345-6789"])
        self.assertEqual(compare_files(bib, self.save("agree.bib", base + ",number={4}}"),
                                      self.folder / "agree")["status"], "matched")
        conflict = compare_files(bib, self.save("conflict.bib", base + ",number={3}}"), self.folder / "conflict")
        self.assertEqual(conflict["difference_counts"], {"期": 1, "BibTeX 期号": 1})
        with self.assertRaisesRegex(ValueError, "PMCID"):
            read_library(self.save("invalid.bib", base.replace("PMC321", "PRIVATE") + "}"))
