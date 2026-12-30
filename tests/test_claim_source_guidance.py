"""A lead can point to a review queue, never supply evidence for a claim."""
import contextlib
import csv
import io
import json
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from litsearch import claim_links
from litsearch.engineering import digest
from litsearch.library_actions import screen
from litsearch.synthesis_sources import load_catalog
from tests.synthesis_fixture import Record, fixture, read, save
from tests.test_claim_links import CLAIM, DOI


class SourceGuidanceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        temp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(temp.cleanup)
        cls.root = Path(temp.name)
        cls.held = fixture(cls.root / "held", misstate_value=True)
        cls.excluded = fixture(cls.root / "excluded", approved=False)
        cls.approved = fixture(cls.root / "approved")
        cls.other = fixture(cls.root / "other", doi="10.1234/other", title="Other machine learning test")

        def both(**fields):
            if fields["doi"] == DOI:
                fields["pmid"] = "12345678"
            return Record(**fields)

        with patch("tests.synthesis_fixture.Record", side_effect=both):
            cls.pair = fixture(cls.root / "both", misstate_value=True)

    def run_check(self, runs, text):
        with tempfile.TemporaryDirectory() as tmp:
            doc, out = Path(tmp) / "draft.md", Path(tmp) / "report"
            doc.write_text(text, encoding="utf8")
            args = ["--document", str(doc), "--out-dir", str(out)]
            for folder in runs:
                args += ["--run", str(folder)]
            stdout, stderr = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
                code = claim_links.main(args)
            report = read(out / "result.json")
            self.assertEqual(code, 2)
            self.assertEqual(json.loads(stdout.getvalue()), {
                **report["counts"], "status": "needs_review", "scientific_approval": False,
                "report": str((out / "claim_links.csv").resolve())})
            with (out / "claim_links.csv").open(encoding="utf-8-sig", newline="") as handle:
                rows = list(csv.DictReader(handle))
            return report, rows, stderr.getvalue()

    def test_no_approved_papers_explains_the_input_without_creating_a_candidate(self):
        draft = CLAIM + " [1]\nReferences\n[1] " + DOI
        for run, held in ((self.held, True), (self.excluded, False)):
            with self.subTest(held=held):
                result, (row,), notice = self.run_check([run], draft)
                self.assertIn("没有通过审核的文献", notice)
                self.assertIn("review_ready.json", notice)
                self.assertIn("review_queue.csv", notice)
                self.assertEqual(result["sentences"][0]["issues"], ["unapproved_source"])
                self.assertFalse(result["claim_index"])
                self.assertFalse(any(row[k] for k in ("claim_id", "候选编号", "审核批次", "原句")))
                self.assertEqual("review_claim_checks.csv" in row["核对提示"], held)
                self.assertEqual("第 1 批" in row["核对提示"], held)
                self.assertEqual("未在当前" in row["核对提示"], not held)

    def test_truncated_candidates_count_claims_and_preserve_source_warnings(self):
        sources = [self.approved, self.other]
        for i in range(4):
            sources.append(fixture(self.root / f"more-{i}", title=f"Machine learning sample {i}",
                                   doi=f"10.1234/extra-{i}"))
        catalog = load_catalog(sources)
        ids = sorted(uid for uid, c in catalog.claims.items() if c.data["kind"] == "quantitative")
        self.assertEqual(len(ids), 6)
        paper = catalog.claims[ids[0]].paper
        hold = fixture(self.root / "held-first", doi=paper["doi"], title=paper["title"], misstate_value=True)
        draft = f"{CLAIM} [10.1234/unknown]"
        with patch("socket.socket.connect", side_effect=AssertionError):
            report, rows, _ = self.run_check([*sources, hold], draft)
            _, complete, _ = self.run_check(sources[:5], draft)
        sentence, = report["sentences"]
        self.assertEqual(sentence["candidate_count"], 6)
        self.assertEqual(sentence["candidate_ids"], ids[:5])
        self.assertFalse(sentence["claim_ids"])
        self.assertEqual([row["候选编号"] for row in rows], ids[:5])
        for row in rows:
            self.assertFalse(row["claim_id"])
            self.assertIn("6 条候选结论，仅列出 5 个候选编号", row["核对提示"])
            self.assertIn("顺序不代表匹配程度", row["核对提示"])
            self.assertIn("review_ready.json", row["核对提示"])
            self.assertIn("审核批次来自候选文献", row["核对提示"])
            self.assertIn("未在当前", row["核对提示"])
        caution = rows[0]["核对提示"]
        self.assertIn("第 7 批", caution)
        self.assertIn("review_claim_checks.csv", caution)
        self.assertLess(caution.index("第 7 批"), caution.index("6 条候选结论"))
        self.assertEqual(len(complete), 5)
        self.assertFalse(any("仅列出" in row["核对提示"] for row in complete))

    def test_only_the_cited_paper_gets_the_hold_when_another_has_the_same_wording(self):
        text = f"{CLAIM} [1]\n{CLAIM} [2]\nReferences\n[1] {DOI}\n[2] 10.1234/other"
        for runs, label in (([self.held, self.other], "第 1 批"), ([self.other, self.held], "第 2 批")):
            report, (unknown, matched), notice = self.run_check(runs, text)
            self.assertEqual(notice, "")
            self.assertIn(label, unknown["核对提示"])
            self.assertIn("review_claim_checks.csv", unknown["核对提示"])
            self.assertIn("审核批次来自候选文献", unknown["核对提示"])
            self.assertFalse(unknown["claim_id"])
            self.assertEqual(unknown["候选编号"], matched["claim_id"])
            self.assertEqual(unknown["doi"], "10.1234/other")
            self.assertEqual(matched["核对提示"], "")
            self.assertEqual(list(report["claim_index"]), [matched["claim_id"]])

    def test_caution_on_a_text_candidate_does_not_explain_the_missing_source(self):
        draft = f"{CLAIM} [1]\nReferences\n[1] 10.1234/unknown"
        report, (row,), _ = self.run_check([self.approved, self.held], draft)
        self.assertIn("候选文献", row["核对提示"])
        self.assertNotIn("所引编号", row["核对提示"])
        self.assertIn("第 2 批", row["核对提示"])
        self.assertFalse(report["claim_index"])

    def test_a_second_identifier_must_be_present_on_the_same_held_record(self):
        catalog = load_catalog([self.pair])
        doc = self.root / "source.md"
        for entry, held in ((DOI, True), ("PMID: 12345678", True), (DOI + " PMID: 12345678", True),
                            (DOI + " PMID: 87654321", False), ("10.1234/different PMID: 12345678", False),
                            (DOI + " PMID: 12345678X", False), (DOI + " 10.1234/different", False)):
            with self.subTest(entry=entry):
                doc.write_text(f"{CLAIM} [1]\nReferences\n[1] {entry}", encoding="utf8")
                result = claim_links.audit(doc, catalog)
                row, = claim_links._rows(result, catalog)
                self.assertEqual("review_claim_checks.csv" in row["核对提示"], held)
                self.assertFalse(result["claim_index"])

    def test_the_same_doi_in_other_batches_does_not_supply_a_missing_pmid(self):
        draft = f"{CLAIM} [1]\nReferences\n[1] {DOI} PMID: 12345678"
        runs = [self.held, self.pair, self.excluded]
        report, (row,), _ = self.run_check(runs, draft)
        self.assertIn("第 2 批", row["核对提示"])
        self.assertFalse(report["claim_index"])
        _, (row,), _ = self.run_check(runs, draft.replace(" PMID: 12345678", ""))
        self.assertIn("第 1、2 批", row["核对提示"])
        self.assertNotIn("第 3 批", row["核对提示"])

    def test_held_pmid_points_to_the_key_used_by_the_checks_not_the_text_candidate(self):
        with (self.pair / "review_claim_checks.csv").open(encoding="utf-8-sig", newline="") as handle:
            checks = list(csv.DictReader(handle))
        key = "doi:" + DOI
        self.assertEqual({entry["record_key"] for entry in checks}, {key})
        self.assertGreater(len(checks), 1)
        self.assertFalse(any("12345678" in entry.values() for entry in checks))
        draft = f"{CLAIM} [8]\nReferences\n[8] PMID: 12345678"
        for runs in ([self.pair], [self.other, self.pair], [self.pair, self.other]):
            report, (row,), _ = self.run_check(runs, draft)
            hint = row["核对提示"]
            self.assertIn(f"第 {runs.index(self.pair) + 1} 批", hint)
            self.assertIn("PMID「12345678」", hint)
            self.assertIn(f"record_key 列查找「{key}」", hint)
            self.assertIn("整格匹配", hint)
            self.assertIn("逐条核对", hint)
            self.assertNotIn("10.1234/other", hint)
            self.assertEqual(row["doi"], "10.1234/other" if self.other in runs else "")
            self.assertFalse(row["claim_id"] or report["claim_index"])

    def test_a_pmid_can_have_several_check_keys_or_no_doi(self):
        catalog = load_catalog([self.pair])
        held = next(lead for lead in catalog.leads if lead.step == "recheck_quantity")
        doc = self.root / "lookup.md"
        doc.write_text(f"{CLAIM} [8]\nReferences\n[8] PMID: 12345678", encoding="utf8")

        def hint(*leads):
            catalog.leads = list(leads)
            result = claim_links.audit(doc, catalog)
            row, = claim_links._rows(result, catalog)
            self.assertFalse(result["claim_index"] or row.get("claim_id"))
            return row["核对提示"]

        pmid = replace(held, run=2, doi="")
        self.assertIn("record_key 列查找「pmid:12345678」", hint(pmid))
        self.assertIn(f"record_key 列查找「doi:{DOI}」", hint(held, replace(held, run=2)))
        for other in (pmid, replace(held, run=2, doi="10.1234/different")):
            first = hint(held, other, replace(held, run=3))
            self.assertEqual(first, hint(other, held, replace(held, run=3)))
            self.assertIn("第 1、2、3 批", first)
            self.assertIn("多个 record_key", first)
            self.assertNotIn("列查找「", first)
            self.assertNotIn(DOI, first)
        for value in ("a" * 1000, "not\u202etext", "unsafe」label"):
            message = hint(replace(held, doi="10.1234/" + value))
            self.assertNotIn("10.1234/", message)
            self.assertIn("复核清单", message)
            self.assertIn("review_claim_checks.csv", message)

    def test_no_approved_papers_is_visible_even_without_a_report_row(self):
        report, rows, notice = self.run_check([self.excluded], "An overview of model selection.")
        self.assertEqual(rows, [])
        self.assertIn("review_ready.json", notice)
        self.assertEqual(report["counts"], {"matched": 0, "needs_review": 0, "unassessed": 1})

    def test_offline_verification_hint_points_to_the_citation_not_the_candidate(self):
        source = self.root / "pending.ris"
        source.write_text(f"TY  - JOUR\nTI  - Machine learning validation\nDO  - {DOI}\nER  - \n", encoding="utf8")
        with patch("socket.socket.connect", side_effect=AssertionError):
            pending = screen((str(source),), "machine learning", str(self.root), keyword_hints=True).report.parent
        draft = f"{CLAIM} [1]\nReferences\n[1] {DOI}"
        for runs in ([self.other, pending], [pending, self.other]):
            result, (row,), _ = self.run_check(runs, draft)
            self.assertFalse(result["claim_index"])
            self.assertFalse(row["claim_id"])
            self.assertTrue(row["候选编号"])
            self.assertEqual(row["审核批次"], str(runs.index(self.other) + 1))
            self.assertIn(f"第 {runs.index(pending) + 1} 批", row["核对提示"])
            self.assertIn("review_queue.csv", row["核对提示"])
            self.assertIn("审核批次来自候选文献", row["核对提示"])
        result, (row,), _ = self.run_check([pending], draft)
        self.assertEqual(result["sentences"][0]["issues"], ["unapproved_source"])
        self.assertIn("待核验", row["核对提示"])
        self.assertFalse(any(row[k] for k in ("审核批次", "候选编号", "原句")))
        _, (row,), _ = self.run_check([pending, self.held], draft)
        self.assertIn("第 2 批", row["核对提示"])
        self.assertIn("review_claim_checks.csv", row["核对提示"])
        self.assertNotIn("review_queue.csv", row["核对提示"])

    def _pending_run(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        source = Path(temp.name) / "pending.ris"
        source.write_text(f"TY  - JOUR\nTI  - Machine learning validation\nDO  - {DOI}\n"
                          "AB  - A synthetic abstract for a pending record.\nER  - \n", encoding="utf8")
        with patch("socket.socket.connect", side_effect=AssertionError):
            return screen((str(source),), "machine learning", temp.name, keyword_hints=True).report.parent

    def test_draft_keeps_queue_locations_without_carrying_over_reading_material(self):
        first, second = self._pending_run(), self._pending_run()
        draft = f"{CLAIM} [1]\n{CLAIM} [2]\nReferences\n[1] {DOI}\n[2] 10.1234/other"
        for runs in ([first], [first, second, self.other], [first, self.held, second, self.other]):
            with self.subTest(batches=len(runs)):
                full = load_catalog(runs)
                self.assertTrue(full.leads[0].title and full.leads[0].abstract)
                if second in runs:
                    self.assertIsNotNone(full.leads[0].copy_key)
                with patch.object(claim_links, "audit", wraps=claim_links.audit) as audit:
                    report, (pending, other), _ = self.run_check(runs, draft)
                actual = audit.call_args.args[1]
                full.leads = [replace(lead, title="", abstract="", copy_key=None) for lead in full.leads]
                self.assertEqual(actual, full)
                self.assertFalse(pending["claim_id"])
                self.assertEqual(bool(other["claim_id"]), self.other in runs)
                self.assertFalse(report["scientific_approval"])
                if self.held in runs:
                    self.assertIn("review_claim_checks.csv", pending["核对提示"])
                    self.assertNotIn("review_queue.csv", pending["核对提示"])
                elif second in runs:
                    self.assertIn("第 1、2 批", pending["核对提示"])

    def test_draft_preserves_rejection_of_malformed_matched_registry_fields(self):
        pending = self._pending_run()
        manifest = read(pending / "run_manifest.json")
        for name in ("literature_records.json", "all_screened_records.json"):
            records = read(pending / name)
            records[0]["identity_checks"] = [{"source": "crossref", "status": "matched", "remote_volume": True}]
            manifest["record_files_sha256"][name] = digest(save(pending / name, records))
        save(pending / "run_manifest.json", manifest)
        runs = [self.other, pending]
        doc = self.root / "invalid-volume.md"
        doc.write_text(f"{CLAIM} [1]\nReferences\n[1] {DOI}", encoding="utf8")
        out = self.root / "unexpected"
        with self.assertRaisesRegex(ValueError, "第 2 组审核数据格式异常"):
            load_catalog(runs)
        with self.assertRaisesRegex(ValueError, "第 2 组审核数据格式异常"):
            claim_links.run(doc, runs, out)
        self.assertFalse(out.exists())

    def _conflict_run(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        source = Path(temp.name) / "conflict.ris"
        source.write_text("\n".join(
            f"TY  - JOUR\nTI  - Machine learning {title}\nAU  - {author}\nPY  - {year}\nDO  - {DOI}\nER  - \n"
            for title, author, year in (("validation", "Smith, John", 2023),
                                        ("image classification", "Jones, R.", 2025))), encoding="utf8")
        with patch("socket.socket.connect", side_effect=AssertionError):
            return screen((str(source),), "machine learning", temp.name, keyword_hints=True).report.parent

    def test_conflict_points_to_the_actual_batch_not_the_pending_or_text_candidate(self):
        pending, conflict = self._pending_run(), self._conflict_run()
        with (conflict / "identity_audit.csv").open(encoding="utf-8-sig", newline="") as handle:
            self.assertEqual([(r["doi"], r["identity_status"]) for r in csv.DictReader(handle)],
                             [(DOI, "metadata_conflict")] * 2)
        draft = f"{CLAIM} [1]\nReferences\n[1] {DOI}"
        for runs in ([pending, conflict, self.other], [self.other, pending, conflict]):
            report, (row,), _ = self.run_check(runs, draft)
            self.assertFalse(report["claim_index"] or row["claim_id"] or report["scientific_approval"])
            self.assertTrue(row["候选编号"])
            self.assertEqual(row["doi"], "10.1234/other")
            self.assertEqual(row["审核批次"], str(runs.index(self.other) + 1))
            hint = row["核对提示"]
            self.assertIn(f"第 {runs.index(conflict) + 1} 批", hint)
            self.assertIn(f"DOI「{DOI}」", hint)
            self.assertIn("书目冲突", hint)
            self.assertIn("核清前请勿引用", hint)
            self.assertIn("identity_audit.csv", hint)
            self.assertIn("逐条", hint)
            self.assertIn("书目冲突提示针对正文所引编号", hint)
            self.assertIn("审核批次来自候选文献", hint)
            self.assertNotIn("review_queue.csv", hint)

    def test_conflict_preserves_the_quantity_hold_and_does_not_follow_an_unrelated_citation(self):
        conflict = self._conflict_run()
        draft = f"{CLAIM} [1]\nReferences\n[1] {DOI}"
        _, (row,), _ = self.run_check([conflict, self.held], draft)
        hint = row["核对提示"]
        self.assertIn("第 2 批", hint)
        self.assertIn("第 1 批", hint)
        self.assertLess(hint.index("review_claim_checks.csv"), hint.index("identity_audit.csv"))
        for runs in ([self.approved, conflict], [self.approved, conflict, self.held]):
            report, (row,), _ = self.run_check(runs, draft)
            self.assertEqual(report["sentences"][0]["issues"], ["withheld_source"])
            self.assertFalse(report["claim_index"] or row["claim_id"])
            self.assertEqual(row["审核批次"], "1")
            hint = row["核对提示"]
            self.assertIn("第 2 批", hint)
            self.assertIn("identity_audit.csv", hint)
            self.assertNotIn("审核批次来自候选文献", hint)
            self.assertNotIn("review_queue.csv", hint)
            if self.held in runs:
                self.assertIn("第 3 批", hint)
                self.assertEqual(hint.count("review_claim_checks.csv"), 1)
                self.assertLess(hint.index("review_claim_checks.csv"), hint.index("identity_audit.csv"))
        _, (row,), _ = self.run_check([self.approved, conflict], draft.replace(DOI, "10.1234/unrelated"))
        self.assertNotIn("identity_audit.csv", row["核对提示"])

    def test_conflict_requires_the_whole_unambiguous_reference_on_one_record(self):
        catalog = load_catalog([self.pair])
        held = next(item for item in catalog.leads if item.step == "recheck_quantity")
        pair = replace(held, step="metadata_conflict", caution="")
        doc = self.root / "conflict.md"

        def hint(entry, marker="[1]"):
            doc.write_text(f"{CLAIM} {marker}\nReferences\n[1] {entry}", encoding="utf8")
            result = claim_links.audit(doc, catalog)
            row, = claim_links._rows(result, catalog)
            self.assertFalse(result["claim_index"])
            return row["核对提示"]

        both = DOI + " PMID: 12345678"
        catalog.leads = [replace(pair, pmid=""), replace(pair, doi="", run=2)]
        self.assertNotIn("identity_audit.csv", hint(both))
        self.assertIn("第 2 批", hint("PMID: 12345678"))
        catalog.leads.extend([replace(pair, run=10), pair, pair])
        self.assertIn("第 1、10 批", hint(both))
        self.assertIn(f"DOI「{DOI}」和 PMID「12345678」", hint(both))
        self.assertIn("同一行", hint(both))
        self.assertNotIn("identity_audit.csv", hint(both + "X"))
        self.assertNotIn("identity_audit.csv", hint(both + "\n[2] 10.1234/other", "[1,2]"))
        self.assertNotIn("identity_audit.csv", hint(both + "\n[1] " + both))

    def test_longer_identifier_in_another_batch_is_not_a_queue_match(self):
        catalog = load_catalog([self.pair])
        held = next(item for item in catalog.leads if item.step == "recheck_quantity")
        doc = self.root / "prefix.md"
        for lead in (held, replace(held, step="verify", caution=""),
                     replace(held, step="metadata_conflict", caution="")):
            longer = replace(lead, doi=DOI + "3", pmid="123456789")
            catalog.leads = [longer, replace(lead, run=2)]
            for entry in (DOI, "PMID: 12345678"):
                with self.subTest(step=lead.step, entry=entry):
                    doc.write_text(f"{CLAIM} [1]\nReferences\n[1] {entry}", encoding="utf8")
                    result = claim_links.audit(doc, catalog)
                    row, = claim_links._rows(result, catalog)
                    hint = row["核对提示"]
                    self.assertIn("第 2 批", hint)
                    self.assertNotIn(longer.doi, hint)
                    self.assertNotIn(longer.pmid, hint)
                    self.assertIn("整格匹配", hint)
                    self.assertFalse(result["sentences"][0]["claim_ids"])
                    self.assertFalse(result["claim_index"])

    def test_unapproved_abstract_points_to_the_queue_without_assigning_a_claim(self):
        doi = "10.1234/synthetic-pending"
        with (self.approved / "review_queue.csv").open(encoding="utf-8-sig", newline="") as source:
            entry, = [r for r in csv.DictReader(source) if r["DOI"] == doi]
        self.assertEqual(entry["建议操作"], "核对摘要")
        cards = read(self.approved / "evidence_cards.json")
        item, = [r for r in cards if r["record_hash"] == entry["record_hash"]]
        self.assertEqual(item["record_key"], entry["record_key"])
        self.assertTrue(any(card["eligible"] for card in item["cards"]))
        for text in ("A different sentence", CLAIM):
            draft = f"{text} [1]\nReferences\n[1] {doi}"
            result, (row,), _ = self.run_check([self.approved], draft)
            self.assertIn("unapproved_source", result["sentences"][0]["issues"])
            self.assertFalse(result["scientific_approval"] or result["claim_index"] or row["claim_id"])
            hint = row["核对提示"]
            for expected in ("第 1 批建议核对摘要，未核全文", f"正文所引 DOI「{doi}」", "review_queue.csv",
                             "待人工审核", "不能据此引用", "record_hash", "record_key", "evidence_cards.json"):
                self.assertIn(expected, hint)
            if text == CLAIM:
                self.assertEqual(row["doi"], DOI)
                self.assertIn("审核批次来自候选文献", hint)
            else:
                self.assertFalse(any(row[k] for k in ("候选编号", "审核批次", "原句")))

    def test_card_locations_do_not_combine_records_or_override_cautions(self):
        catalog = load_catalog([self.pair], reading_details=False)
        held = next(row for row in catalog.leads if row.step == "recheck_quantity")
        paper = replace(held, step="review_pdf", caution="")
        abstract = replace(paper, step="review_abstract", background=True, run=2)
        doc = self.root / "cards.md"
        doc.write_text(f"{CLAIM} [1]\nReferences\n[1] {DOI} PMID: 12345678", encoding="utf8")

        def hint(*leads):
            catalog.leads = list(leads)
            result = claim_links.audit(doc, catalog)
            row, = claim_links._rows(result, catalog)
            self.assertFalse(result["claim_index"] or row.get("claim_id"))
            return row["核对提示"]

        waiting = replace(paper, step="verify", run=3)
        message = hint(replace(paper, run=10), abstract, paper, paper, waiting)
        self.assertIn("第 1、10 批建议核对正文", message)
        self.assertIn("第 2 批建议核对摘要，未核全文", message)
        self.assertIn("第 3 批有与所引编号相同的待核验记录", message)
        self.assertIn("同一行整格匹配", message)
        self.assertIn("同号只供查找", message)
        self.assertEqual(message.count("review_queue.csv"), 1)
        self.assertNotIn("建议核对摘要", hint(paper))
        self.assertNotIn("建议核对正文", hint(abstract))
        self.assertNotIn("evidence_cards.json", hint(replace(paper, pmid=""), replace(abstract, doi="")))
        self.assertNotIn("evidence_cards.json", hint(replace(paper, candidate=None), replace(abstract, caution="已排除")))
        for step in ("recheck_quantity", "metadata_conflict", "publication_update", "document_type"):
            with self.subTest(step=step):
                self.assertNotIn("evidence_cards.json", hint(paper, abstract, replace(held, step=step)))

    def test_verification_batches_require_a_whole_reference_on_one_record(self):
        catalog = load_catalog([self.pair])
        lead = next(item for item in catalog.leads if item.step == "recheck_quantity")
        pair = replace(lead, step="verify", caution="")
        catalog.leads = [replace(pair, pmid=""), replace(pair, doi="", run=2)]
        doc = self.root / "pending.txt"

        def hint(entry, marker="[1]"):
            doc.write_text(f"{CLAIM} {marker}\nReferences\n[1] {entry}", encoding="utf8")
            result = claim_links.audit(doc, catalog)
            row, = claim_links._rows(result, catalog)
            self.assertFalse(result["claim_index"])
            return row["核对提示"]

        both = DOI + " PMID: 12345678"
        self.assertNotIn("review_queue.csv", hint(both))
        self.assertIn("第 2 批", hint("PMID: 12345678"))
        catalog.leads.extend([replace(pair, run=10), pair, pair])
        self.assertIn("第 1、10 批", hint(both))
        self.assertIn(f"DOI「{DOI}」和 PMID「12345678」", hint(both))
        self.assertIn("同一行", hint(both))
        self.assertIn("PMID「12345678」", hint("PMID: 12345678"))
        self.assertNotIn(DOI, hint("PMID: 12345678"))
        self.assertIn(f"DOI「{DOI}」", hint(DOI))
        self.assertNotIn("review_queue.csv", hint(both, "[1,2]"))
        self.assertNotIn("review_queue.csv", hint(both + "X"))
        catalog.leads = [replace(pair, caution="另有风险")]
        self.assertNotIn("review_queue.csv", hint(both))

    def test_ambiguous_and_multiple_references_do_not_name_a_single_suspect(self):
        catalog = load_catalog([self.held])
        doc = self.root / "mixed.md"
        for refs, marker in ((DOI + "\n[2] " + DOI, "[1]"), (DOI + "\n[2] 10.1234/other", "[1,2]"),
                             (DOI, "[1,3]"), (DOI, "[1] [PMID: 12345678]")):
            doc.write_text(f"{CLAIM} {marker}\nReferences\n[1] {refs}", encoding="utf8")
            result = claim_links.audit(doc, catalog)
            row, = claim_links._rows(result, catalog)
            self.assertNotIn("review_claim_checks.csv", row["核对提示"])
            self.assertFalse(result["claim_index"])
