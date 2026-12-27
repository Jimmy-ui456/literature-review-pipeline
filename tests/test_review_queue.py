from __future__ import annotations

import copy
import csv
import json
import tempfile
import unittest
from pathlib import Path

from litsearch.core import key_for, record_fingerprint
from litsearch.evidence import write_review_bundle
from litsearch.library_check import LibraryGroup
from litsearch.models import Record
from litsearch.pdf_identity import PDF_ISSUES
from litsearch.review_overview import write_overview
from litsearch.review_queue import SnapshotRanges, preprint_links, write_import_issues, write_review_queue
from litsearch.topics import keyword_topic
from litsearch.verification import verify_record


class ReviewQueueTests(unittest.TestCase):
    def test_patent_number_is_for_lookup_only_and_mixed_types_still_require_review(self):
        rows = [Record("Sensor", source_ids=["EuropePMC:PAT:XX12", "other:private"]),
                Record("Sensor", publication_types=["Patent"]),
                Record("Sensor", source_ids=["EuropePMC:PAT:XX34"], publication_types=["Journal Article"])]
        _, queue = self.queue(rows, rows)
        self.assertEqual([r["资料分组"] for r in queue], ["专利", "专利", "多类标记待核"])
        self.assertIn("XX12", queue[0]["下一步"])
        self.assertNotIn("private", str(queue))
        self.assertTrue(all(r["PMID"] == r["DOI"] == "" and r["人工审核"] == "pending" for r in queue))

    def test_manager_types_reach_the_same_groups_as_provider_types(self):
        cases = [("Book Section", "图书或条目"), ("Electronic Book", "图书或条目"),
                 ("Conference Paper", "会议论文"), ("Conference Proceedings", "会议论文集"),
                 ("Technical Report", "报告"), ("Electronic Article", "期刊文章"),
                 ("Thesis", "学位论文"), ("PhD Thesis", "学位论文"), ("Master's Thesis", "学位论文"),
                 ("Generic", "其他或未标明")]
        records = [Record(str(i), publication_types=[name]) for i, (name, _) in enumerate(cases)]
        _, rows = self.queue(records, records)
        self.assertEqual([(r["文献类型"], r["资料分组"]) for r in rows], cases)
        self.assertTrue(all(r["人工审核"] == "pending" for r in rows))

    def queue(self, records, candidates, **options):
        before = copy.deepcopy(records)
        with tempfile.TemporaryDirectory() as folder:
            summary = write_review_queue(Path(folder), records, candidates, **options)
            with (Path(folder) / summary["file"]).open(encoding="utf-8-sig", newline="") as handle:
                rows = list(csv.DictReader(handle))
        self.assertEqual(records, before)
        self.assertEqual(summary["rows"], len(records))
        self.assertEqual(len(rows), len(records))
        self.assertEqual(sum(summary["by_action"].values()), len(rows))
        self.assertEqual(sum(summary["retained_by_group"].values()), len(candidates))
        self.assertEqual([int(row["顺序"]) for row in rows], list(range(1, len(rows) + 1)))
        self.assertCountEqual([(r["record_key"], r["record_hash"]) for r in rows],
                              [(key_for(r), record_fingerprint(r)) for r in records])
        return summary["by_action"], rows

    def test_safety_first_no_stale_card_counts_or_implicit_approval(self):
        cards = [{"eligible": True, "source_kind": "verified_abstract"},
                 {"eligible": True, "source_kind": "pdf_results"},
                 {"eligible": False, "source_kind": "pdf_results"}]
        records = [Record(title="=Pending", identity_status="verified", evidence=cards),
                   Record(title="Needs updates", identity_status="verified_updates_unknown", evidence=cards),
                   Record(title="Withdrawn", identity_status="retracted", evidence=cards),
                   Record(title="Metadata", identity_status="metadata_conflict"),
                   Record(title="Changed", identity_status="publication_update"),
                   Record(title="Abstract", identity_status="verified", evidence=cards[:1])]
        counts, rows = self.queue(records, records)
        self.assertEqual(list(counts), ["retracted", "publication_update", "metadata_conflict",
                                       "updates_unknown", "review_pdf", "review_abstract"])
        self.assertEqual(rows[0]["题名"], "Withdrawn")
        self.assertEqual(rows[3]["建议操作"], "补查撤稿和更正")
        self.assertTrue(all(row["可核对正文卡"] == row["可核对摘要卡"] == "0" for row in rows[:4]))
        self.assertEqual(rows[4]["题名"], "'=Pending")
        self.assertEqual((rows[4]["可核对正文卡"], rows[4]["可核对摘要卡"]), ("1", "1"))
        self.assertTrue(all(row["人工审核"] == "pending" for row in rows))
        for row in rows[4:]:
            self.assertIn("record_hash", row["下一步"])
            self.assertIn("record_key", row["下一步"])
        self.assertIn("页码", rows[4]["下一步"])
        self.assertIn("摘要", rows[5]["下一步"])

    def test_queue_order_is_not_a_card_or_decision_index(self):
        article = Record("Sensor", doi="10.5555/a", identity_status="verified",
                         evidence=[{"id": "card-a", "source_kind": "verified_abstract", "eligible": True}])
        alert = Record("Sensor", doi="10.5555/b", identity_status="retracted")
        duplicate = Record("Same identifier", doi="10.5555/c", review_status="blocked_ambiguous_identity")
        records = [article, alert, duplicate, copy.deepcopy(duplicate)]
        _, queue = self.queue(records, records)
        with tempfile.TemporaryDirectory() as directory:
            out = Path(directory)
            templates = write_review_bundle(out, records, keyword_topic(["sensor"]), [])
            cards = json.loads((out / "evidence_cards.json").read_bytes())
            decisions = json.loads((out / templates[0]["file"]).read_bytes())["decisions"]
        self.assertEqual(len(decisions), 3)
        self.assertIn("review_warning", decisions[-1])
        self.assertNotIn("reference_sha256", decisions[-1])
        self.assertNotEqual(queue[0]["record_hash"], cards[0]["record_hash"])
        item = next(row for row in queue if row["DOI"] == article.doi)
        for group in (cards, decisions):
            matches = [r for r in group if r["record_hash"] == item["record_hash"]
                       and r["record_key"] == item["record_key"]]
            self.assertEqual(matches, group[:1])
        self.assertEqual(cards[0]["cards"][0]["id"], "card-a")
        self.assertIn("record_hash", item["下一步"])

    def test_diagnostics_name_the_check_without_echoing_exception_text_or_user_paths(self):
        checks = [{"source": "crossref", "status": "unavailable", "failure_category": "cache_miss"},
                  {"source": "crossref_updates", "status": "unavailable", "failure_category": "http",
                   "http_status": 429, "reason": "private address"},
                  {"source": "europepmc", "status": "unavailable", "failure_category": "dns"},
                  {"source": "europepmc", "status": "unavailable", "failure_category": "dns"},
                  {"source": "private address", "status": "unavailable", "failure_category": "private address"}]
        record = Record("Sensor resolution", doi="10.1234/sensor", identity_checks=checks)
        _, (row,) = self.queue([record], [record])
        self.assertEqual(row["核验待查项"], "Crossref 书目（没有可用的本地快照） / "
                         "Crossref 撤稿和更正（请求过于频繁 (HTTP 429)） / Europe PMC 书目和更新（域名解析失败）")
        self.assertNotIn("private address", str(row))

    def test_overview_uses_queue_guidance_and_keeps_the_full_audit_link(self):
        manifest = {"started_at_utc": "2026-01-01", "status": "completed", "review_templates": [],
                    "counts": {"raw": 1, "deduplicated": 1, "retained": 1, "identity_verified": 0, "review_ready": 0},
                    "review_queue": {"by_action": {"verify": 1}}}
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder)
            html = (path / write_overview(path, "Sensor", manifest)).read_text(encoding="utf-8")
        self.assertIn("核验待查项", html)
        self.assertIn("按复核清单的“下一步”逐条处理", html)
        self.assertIn('href="identity_audit.csv"', html)
        self.assertNotIn("查看 identity_audit.csv", html)

    def test_snapshot_ranges_follow_queue_order_and_stop_at_other_diagnostics(self):
        missing = dict(source="europepmc", status="unavailable", failure_category="cache_miss")
        records = [Record(f"Sensor {n}", pmid=str(1000 + n), identity_checks=[missing]) for n in range(21)]
        records[2].publication_types = ["Preprint"]
        records[4].identity_checks = [missing, missing]
        records[6].identity_checks = [missing, dict(missing, reason="所选批次不含该查询，身份待核实")]
        records[9].processing_warnings = ["PRIVATE_ADDRESS"]
        records[12].identity_checks = [dict(missing, http_status=429)]
        records[15].source_ids = ["ris:1", "ris:2"]
        records[19].identity_status = "retracted"
        groups = {}
        for i, rec in enumerate(records):
            if not rec.source_ids:
                rec.source_ids = [f"ris:{100 + i}"]
            groups[id(rec)] = LibraryGroup(i + 1, "sparse", 1 if i == 15 else 0)
        ranges = SnapshotRanges()
        original = self.queue(records, records[:-1], library_groups=groups)
        guided = self.queue(records, records[:-1], library_groups=groups, snapshot_ranges=ranges)
        self.assertEqual(original, guided)
        self.assertEqual(guided[1][0]["建议操作"], "暂停引用")
        self.assertEqual(ranges.total, 2)
        self.assertEqual([(r.first, r.last) for r in ranges.shown], [(5, 7), (18, 20)])
        self.queue([], [], snapshot_ranges=ranges)
        self.assertEqual((ranges.total, ranges.shown), (0, []))

    def test_overview_limits_range_examples_and_preserves_per_record_review(self):
        records = []
        for i in range(40):
            source = "crossref" if (i // 4) % 2 else "europepmc"
            check = dict(source=source, status="unavailable", failure_category="cache_miss", reason="PRIVATE")
            records.append(Record(f"PRIVATE {i}", pmid=str(1000 + i), identity_checks=[check]))
        ranges = SnapshotRanges()
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder)
            queue = write_review_queue(path, records, records, snapshot_ranges=ranges)
            manifest = {"started_at_utc": "2026-01-01", "status": "completed", "review_templates": [],
                        "counts": {"raw": 40, "deduplicated": 40, "retained": 40,
                                   "identity_verified": 0, "review_ready": 0}, "review_queue": queue}
            original = copy.deepcopy(manifest)
            html = (path / write_overview(path, "Sensor", manifest, snapshot_ranges=ranges)).read_text("utf8")
            self.assertEqual(original, manifest)
        self.assertEqual(len(ranges.shown), 8)
        self.assertIn("缺快照的连续记录（共 10 段）", html)
        self.assertIn("仅展示前 8 段", html)
        self.assertIn("顺序 1–4</strong><small>Europe PMC 书目和更新", html)
        self.assertIn("顺序 29–32</strong><small>Crossref 书目", html)
        self.assertNotIn("顺序 33–36", html)
        self.assertIn("仍需逐条核验", html)
        self.assertNotIn("PRIVATE", html)

    def test_only_unselected_rows_with_no_diagnostics_can_skip_an_empty_audit(self):
        picked = Record("Same paper", doi="10.5555/same")
        rows = [picked, copy.deepcopy(picked), Record("Version", pmid="123", publication_types=["Preprint"]),
                Record("Warning", pmid="234", processing_warnings=["Review the input"]),
                Record("Patent", pmid="345", source_ids=["EuropePMC:PAT:XX34"]),
                Record("Stopped", pmid="456", identity_checks=[
                    {"source": "europepmc", "status": "unavailable", "failure_category": "cancelled"}])]
        summary, ordinary = self.queue(rows, rows)
        self.assertEqual(self.queue(rows, rows, check_selection=[]), (summary, ordinary))
        selected, actual = self.queue(rows, rows, check_selection=[picked])
        self.assertEqual(summary, selected)
        self.assertTrue(all("identity_audit.csv" in r["下一步"] for r in ordinary))
        self.assertIn("未选入本次核验", actual[1]["下一步"])
        self.assertIn("版本提示", actual[2]["下一步"])
        self.assertIn("预印本", actual[2]["版本提示"])
        for i in (1, 2):
            self.assertNotIn("identity_audit.csv", actual[i]["下一步"])
            ordinary[i]["下一步"] = actual[i]["下一步"]
        self.assertEqual(actual, ordinary)
        with self.assertRaisesRegex(ValueError, "当前批次"):
            self.queue(rows, rows, check_selection=[picked, copy.deepcopy(rows[1])])

    def test_malformed_warning_list_cannot_be_treated_as_no_warnings(self):
        picked, invalid = Record("Chosen", pmid="123"), Record("Invalid", pmid="456")
        invalid.processing_warnings = None
        with self.assertRaises(TypeError):
            self.queue([picked, invalid], [picked, invalid], check_selection=[picked])

    def test_only_missing_snapshots_give_the_next_step_without_a_second_lookup(self):
        checks = [{"source": source, "status": "unavailable", "failure_category": "cache_miss",
                   "reason": "private address"}
                  for source in ("crossref", "crossref_updates", "europepmc", "europepmc")]
        record = Record("Sensor", doi="10.1234/sensor", identity_checks=checks)
        _, (row,) = self.queue([record], [record])
        self.assertEqual(row["建议操作"], "补做身份核验")
        self.assertEqual(row["下一步"], "缺可用快照。核对本地缓存，或获准后联网查编号。")
        self.assertEqual(row["核验待查项"], "Crossref 书目（没有可用的本地快照） / "
                         "Crossref 撤稿和更正（没有可用的本地快照） / Europe PMC 书目和更新（没有可用的本地快照）")
        self.assertNotIn("private address", str(row))
        _, (filtered,) = self.queue([record], [])
        self.assertEqual(filtered["建议操作"], "抽查未保留记录")
        self.assertNotEqual(filtered["下一步"], row["下一步"])

    def test_missing_snapshots_do_not_shortcut_review_of_library_merges(self):
        miss = {"source": "crossref", "status": "unavailable", "failure_category": "cache_miss"}
        record = Record("Sensor", doi="10.1234/sensor", identity_checks=[miss], source_ids=["ris:1", "ris:2"])
        groups = {id(record): LibraryGroup(3, "sparse", 1, "作者名单、写法或顺序不同")}
        _, (row,) = self.queue([record], [record], library_groups=groups)
        self.assertIn("优先核对合并（第 3 组有 1 条原始题录缺少 DOI 和 PMID）", row["核验待查项"])
        self.assertIn("identity_audit.csv", row["下一步"])

    def test_snapshot_scope_and_missing_files_keep_distinct_source_hints(self):
        outside = dict(source="crossref", status="unavailable", failure_category="cache_miss",
                       reason="所选批次不含该查询，身份待核实")
        missing = dict(outside, source="europepmc", reason=outside["reason"] + " PRIVATE_ADDRESS")
        record = Record("Sensor", doi="10.1234/sensor", identity_checks=[outside, missing, outside])
        _, (row,) = self.queue([record], [record])
        self.assertEqual(row["核验待查项"], "Crossref 书目（查询不在所选批次内） / "
                         "Europe PMC 书目和更新（没有可用的本地快照）")
        self.assertIn("核验批次", row["下一步"])
        self.assertIn("缓存", row["下一步"])
        self.assertNotIn("PRIVATE_ADDRESS", str(row))
        self.assertNotIn("联网", row["下一步"])
        _, (filtered,) = self.queue([record], [])
        self.assertEqual(filtered["建议操作"], "抽查未保留记录")
        self.assertNotIn("核验批次", filtered["下一步"])

    def test_snapshot_scope_preserves_other_warnings_and_merge_review(self):
        outside = dict(source="europepmc", status="unavailable", failure_category="cache_miss",
                       reason="所选批次不含该查询，身份待核实")
        for detail in ({"http_status": 429}, {"identifier_issue": True}, {"source": "other"},
                       {"failure_category": "outside_selection"}):
            with self.subTest(detail=detail):
                record = Record("Sensor", pmid="123456", identity_checks=[dict(outside, **detail)])
                _, (row,) = self.queue([record], [record])
                self.assertIn("identity_audit.csv", row["下一步"])
                self.assertNotIn("查询不在所选批次内", row["核验待查项"])
        record = Record("Sensor", pmid="123456", identity_checks=[outside], source_ids=["ris:1", "ris:2"])
        groups = {id(record): LibraryGroup(3, "sparse", 1, "作者名单、写法或顺序不同")}
        _, (row,) = self.queue([record], [record], library_groups=groups)
        self.assertIn("查询不在所选批次内", row["核验待查项"])
        self.assertIn("优先核对合并", row["核验待查项"])
        self.assertIn("identity_audit.csv", row["下一步"])

    def test_other_failures_and_incomplete_checks_keep_the_audit_path(self):
        miss = {"source": "europepmc", "status": "unavailable", "failure_category": "cache_miss"}
        for checks in ([], [miss, dict(miss, source="other")], [miss, dict(miss, status="matched")],
                       [miss, dict(miss, failure_category="provider_paused")], [dict(miss, http_status=429)],
                       [dict(miss, identifier_issue=True)], [dict(miss, source="crossref_updates",
                                                                  unconfirmed_notice_pairs=[{}])]):
            with self.subTest(checks=checks):
                record = Record("Sensor", pmid="123456", identity_checks=checks)
                _, (row,) = self.queue([record], [record])
                self.assertIn("identity_audit.csv", row["下一步"])
        for details in ({"processing_warnings": ["private address"]}, {"pdf_identity_status": "mismatch_or_unconfirmed"},
                        {"source_ids": ["EuropePMC:PAT:XX12"]}):
            with self.subTest(details=details):
                record = Record("Sensor", pmid="123456", identity_checks=[miss], **details)
                _, (row,) = self.queue([record], [record])
                self.assertIn("identity_audit.csv", row["下一步"])
                self.assertNotIn("private address", str(row))

    def test_filtered_records_and_missing_materials_have_distinct_actions(self):
        records = [Record(title="Not selected"), Record(title="No identifier"),
                   Record(title="Cache miss", doi="10.0000/cache"),
                   Record(title="Bad PDF", identity_status="verified", pdf_identity_status="mismatch_or_unconfirmed"),
                   Record(title="No quote", identity_status="verified"),
                   Record(title="Invalid claim", identity_status="verified", review_status="blocked_evidence"),
                   Record(title="Excluded", review_status="excluded_by_reviewer"),
                   Record(title="Ambiguous", review_status="blocked_ambiguous_identity"),
                   Record(title="Other", review_status="approved", identity_status="verified")]
        counts, rows = self.queue(records, records[1:])
        self.assertEqual(list(counts), ["ambiguous", "recheck_claim", "pdf_mismatch", "no_evidence",
                                       "missing_id", "verify", "screened_out", "excluded", "approved"])
        self.assertEqual([row["题名"] for row in rows if row["保留为候选"] == "否"], ["Not selected"])
        self.assertEqual(self.queue([], []), ({}, []))

    def test_rejected_file_reason_stays_visible_with_available_abstract_but_no_untrusted_text(self):
        record = Record("Optical filter", identity_status="verified", pdf_identity_status="mismatch_or_unconfirmed",
                        processing_warnings=["=SENSITIVE_TEXT", PDF_ISSUES["notice"], PDF_ISSUES["overlay"]],
                        evidence=[{"eligible": True, "source_kind": "verified_abstract"}])
        counts, rows = self.queue([record], [record])
        self.assertEqual(counts, {"review_abstract": 1})
        self.assertIn("核对水印", rows[0]["核验待查项"])
        self.assertIn("核对文件版本", rows[0]["核验待查项"])
        self.assertNotIn("SENSITIVE_TEXT", str(rows))
        record.pdf_identity_status = "matched"
        self.assertEqual(self.queue([record], [record])[1][0]["核验待查项"], "")

    def test_queue_separates_input_checked_and_notice_dois(self):
        rec = Record(title="PMID only", pmid="321", identity_status="publication_update",
                     identity_checks=[
                         {"source": "crossref", "status": "matched", "notice_dois": ["10.1234/notice"],
                          "notice_types": ["correction"]},
                         {"source": "crossref_updates", "status": "checked", "checked_doi": "10.1234/original",
                          "notice_dois": ["10.1234/notice", "10.1234/second"], "notice_types": ["correction"]},
                     ])
        none = Record(title="Missing updates", doi="10.1234/missing", identity_status="verified_updates_unknown",
                      identity_checks=[{"source": "crossref_updates", "status": "unavailable",
                                        "checked_doi": "10.1234/missing"}])
        first, second = self.queue([rec, none], [rec, none])[1]
        self.assertEqual((first["DOI"], first["PMID"], first["核查DOI"]), ("", "321", "10.1234/original"))
        self.assertEqual(first["更新通知DOI"], "10.1234/notice | 10.1234/second")
        self.assertEqual(first["更新类型"], "correction")
        self.assertEqual((second["核查DOI"], second["更新通知DOI"], second["更新类型"]),
                         ("10.1234/missing", "", ""))

    def test_topical_notices_are_visible_even_if_they_were_filtered_out(self):
        rows = [Record(title="Irrelevant notice", relevance_status="excluded_document"),
                Record(title="Technical correction", relevance_status="document_type_check", relevance_score=5),
                Record(title="Retraction notice", relevance_status="excluded_document", relevance_score=5)]
        counts, output = self.queue(rows, [rows[1]])
        self.assertEqual(counts, {"document_type": 2, "screened_out": 1})
        self.assertEqual([r["保留为候选"] for r in output], ["是", "否", "否"])

    def test_notice_shows_the_updated_work_separately_from_incoming_notices(self):
        rec = Record(title="Publisher notice", doi="10.1234/notice")
        links = [{"type": "correction", "DOI": doi} for doi in
                 ("10.1234/Original", rec.doi, "10.1234/original", "missing")]

        class Store:
            def get(self, url):
                if "works/" in url:
                    return {"message": {"DOI": rec.doi, "title": [rec.title], "update-to": links}}, {}
                if "works?" in url:
                    return {"message": {"total-results": 0, "items": []}}, {}
                return {"hitCount": 0, "resultList": {"result": []}}, {}

        verify_record(rec, Store())
        _, rows = self.queue([rec], [rec])
        self.assertEqual(rec.identity_status, "publication_update")
        self.assertEqual(rows[0]["版本提示"], "Crossref 所列更新对象 DOI 10.1234/original。")
        self.assertEqual(rows[0]["更新通知DOI"], "")
        rec.identity_checks[0]["publication_links"] = [None, {"doi": "invalid"}]
        self.assertEqual(self.queue([rec], [rec])[1][0]["版本提示"], "")

    def test_invalid_reverse_responses_keep_only_typed_hints_outside_checked_columns(self):
        target = "10.1234/item%23a"
        exact = {"type": "retraction", "DOI": "https://doi.org/10.1234/item%2523A"}
        notice = {"DOI": "10.1234/Notice", "update-to": [
            exact, exact, {"DOI": "10.1234/item#a", "type": "correction"}]}
        extra = [{"DOI": target, "update-to": [exact]}, {"DOI": "bad", "update-to": [exact]},
                 {"DOI": "10.1234/other", "update-to": [{"type": "private label", "DOI": target}]}, None]

        class Store:
            def get(self, url):
                if "works/" in url:
                    return {"message": {"DOI": target, "title": ["Demo article"]}}, {}
                if "works?" in url:
                    return payload, {"sha256": "a" * 64}
                return {"hitCount": 0, "resultList": {"result": []}}, {}

        for payload in (
            {"message": {"total-results": "?", "items": [notice, *extra]}},
            {"status": "error", "message": {"total-results": 1, "items": [notice]}},
            {"message": {"total-results": 1, "items": [dict(notice, errors=["internal"])]}},
            {"message": {"total-results": 1, "items": [
                {**notice, "update-to": [dict(exact, status="error")]}]}},
        ):
            with self.subTest(payload=payload):
                rec = Record(title="Demo article", doi=target)
                verify_record(rec, Store())
                self.assertEqual(rec.identity_status, "verified_updates_unknown")
                check, = [c for c in rec.identity_checks if c["source"] == "crossref_updates"]
                self.assertEqual(check["status"], "unavailable")
                self.assertNotIn("notice_count", check)
                self.assertEqual(check["unconfirmed_notice_pairs"], [{"type": "retraction", "doi": "10.1234/notice"}])
                actions, rows = self.queue([rec], [rec])
                self.assertEqual(actions, {"updates_unknown": 1})
                row, = rows
                self.assertEqual((row["更新通知DOI"], row["更新类型"]), ("", ""))
                self.assertIn("待核实", row["核验待查项"])
                self.assertEqual(row["版本提示"].count("待核实撤稿通知 DOI 10.1234/notice"), 1)
                self.assertNotRegex(str(row), "private label|internal|10.1234/other|更正通知")

    def test_crossref_pair_hints_do_not_zip_two_independently_sorted_lists(self):
        links = [{"doi": "10.9999/z", "type": "correction"},
                 {"doi": "10.9999/a", "type": "retraction"},
                 {"doi": "", "type": "expression_of_concern"}]
        rec = Record(title="Optical detector", identity_status="retracted",
                     identity_checks=[{"source": name, "notice_pairs": copy.deepcopy(links)}
                                      for name in ("crossref", "crossref_updates")])
        _, rows = self.queue([rec], [rec])
        note = rows[0]["版本提示"]
        self.assertEqual(note.count("更正通知 DOI 10.9999/z"), 1)
        self.assertEqual(note.count("撤稿通知 DOI 10.9999/a"), 1)
        self.assertIn("关注声明待查", note)

    def test_preprint_label_is_visible_but_does_not_replace_notice_action(self):
        items = [Record(title="Notice", publication_types=["Preprint", "posted-content"], identity_status="retracted"),
                 Record(title="Posting", publication_types=["posted-content"]),
                 Record(title="Article", publication_types=["journal-article"])]
        _, rows = self.queue(items, items)
        self.assertEqual(rows[0]["建议操作"], "暂停引用")
        self.assertIn("预印本", rows[0]["版本提示"])
        self.assertIn("posted-content", rows[1]["文献类型"])
        self.assertIn("核对", rows[1]["版本提示"])
        self.assertEqual(rows[2]["版本提示"], "")

    def test_screening_displays_a_preprint_target_without_adding_a_notice(self):
        from litsearch import cli, discovery
        from litsearch.topics import keyword_topic
        from tests.test_discovery import FakeClient, article, page

        ref = {"source": "PPR", "id": "PPR81", "type": "Preprint in"}
        item = article("123", "Optical sensor", commentCorrectionList={"commentCorrection": [ref]})
        plan = discovery.build_plan(keyword_topic(["sensor"]), [], [], discovery.Budgets(depth=0))
        with tempfile.TemporaryDirectory() as directory:
            capture, out = Path(directory) / "capture", Path(directory) / "out"
            discovery.execute(plan, capture, online=True, client=FakeClient(lambda _: page(rows=[item])))
            self.assertEqual(cli.main(["--from-discovery", str(capture), "--out-dir", str(out),
                                      "--skip-download", "--skip-pdf-extraction", "--cache-dir", str(out / "cache"),
                                      "--pdf-dir", str(out / "empty")]), 0)
            with (out / "review_queue.csv").open(encoding="utf-8-sig", newline="") as f:
                row, = csv.DictReader(f)
            self.assertIn("PPR81", row["版本提示"])
            self.assertEqual((row["PMID"], row["资料分组"], row["人工审核"]), ("123", "其他或未标明", "pending"))

    def test_version_targets_follow_only_imported_europe_pmc_observations(self):
        to_med = {"source": "MED", "id": "123", "type": "Preprint of"}
        to_post = {"source": "PPR", "id": "PPR81", "type": "Preprint in"}

        def link(key, source, identifier, *entries, provider="europepmc", index=0):
            data = {"source": source, "id": identifier, "commentCorrectionList": {"commentCorrection": list(entries)}}
            return {"source_id": key, "record_index": index,
                    "observation": {"payload": data, "route": {"provider": provider}}}

        links = [link("first", "ppr", "PPR81", to_med, to_med),
                 link("second", "MED", "123", to_post),
                 link("held", "MED", "123", to_post, index=None),
                 link("unrelated", "MED", "123", to_post, provider="crossref"),
                 link("wrong", "PPR", "PPR81", to_post, None, {**to_med, "id": "0"},
                      {**to_med, "error": "unknown"}, {**to_med, "type": "Retraction of"}),
                 link("bad", "MED", "123", {**to_post, "id": "PPR81 extra"}, {**to_post, "source": "PMC"})]
        versions = preprint_links({"observations": links})
        self.assertEqual(set(versions), {"first", "second"})
        records = [Record("Posted", source_ids=["first"], publication_types=["Preprint"]),
                   Record("Article", source_ids=["second"], pmid="123", identity_status="retracted"),
                   Record("Other", source_ids=["held", "unrelated", "wrong", "bad"])]
        summary, rows = self.queue(records, records)
        actual, updated = self.queue(records, records, versions=versions)
        self.assertEqual(actual, summary)
        for original, row in zip(rows, updated, strict=True):
            old, new = original.pop("版本提示"), row.pop("版本提示")
            self.assertEqual(original, row)
            self.assertIn(old, new)
            if row["题名"] == "Other":
                self.assertEqual(new, "")
            else:
                self.assertEqual(new.count("PPR81"), 1)
                self.assertEqual(new.count("PMID 123"), 1)

    def test_source_group_never_infers_journal_status_from_a_title_or_peer_review(self):
        records = [
            Record(title="Multiple labels", publication_types=["Journal Article", "journal-article", "Review"]),
            Record(title="Source label", source_ids=["EuropePMC:PPR:1"]),
            Record(title="Conflicting versions", publication_types=["posted-content", "Journal Article"]),
            Record(title="Component", publication_types=["dataset"]),
            Record(title="Chapter", publication_types=["book-chapter"]),
            Record(title="Standard", publication_types=["standard"]),
            Record(title="Journal Article", publication_types=["research-article"]),
            Record(title="Unknown", publication_types=[]),
            Record(title="Not kept", publication_types=["proceedings-article"]),
        ]
        _, rows = self.queue(records, records[:-1])
        self.assertEqual([row["资料分组"] for row in rows], [
            "期刊文章", "预印本或发布稿", "多类标记待核", "数据或组件", "图书或条目", "标准",
            "其他或未标明", "其他或未标明", "会议论文",
        ])
        self.assertEqual(rows[0]["文献类型"], "Journal Article | journal-article | Review")
        self.assertEqual(rows[-1]["保留为候选"], "否")
        self.assertTrue(all(row["人工审核"] == "pending" for row in rows))

    def test_which_work_is_retracted_is_visible_without_replacing_the_input_pmid(self):
        def linked(pmid, kind, other, status):
            check = {"source": "europepmc", "publication_links": [{"type": kind, "pmid": other}]}
            return Record(title="Optical detector", pmid=pmid, identity_status=status,
                          identity_checks=[check, copy.deepcopy(check)])

        items = [linked("123", "Retraction in", "450", "retracted"),
                 linked("450", "Retraction of", "123", "publication_update"),
                 linked("991", "Update in", "992", "publication_update"),
                 linked("992", "Update of", "991", "publication_update")]
        items[-1].publication_types = ["Preprint"]
        _, rows = self.queue(items, items)
        self.assertEqual([r["PMID"] for r in rows], ["123", "450", "991", "992"])
        for row, hint in zip(rows, ["撤稿通知 PMID 450", "被撤稿原文 PMID 123",
                                    "更新版 PMID 992", "原版本 PMID 991"]):
            self.assertEqual(row["版本提示"].count(hint), 1)
            self.assertEqual(row["更新通知DOI"], "")
        self.assertIn("预印本", rows[-1]["版本提示"])
        self.assertEqual([r["建议操作"] for r in rows], ["暂停引用"] + ["查阅更新通知"] * 3)

    def test_reference_fields_are_lookup_hints_only_for_their_own_backward_route(self):
        route = {"provider": "crossref", "kind": "references", "direction": "backward"}
        article = {"article-title": "=Title", "year": "2021", "journal-title": "Journal"}
        index = dict(route, provider="europepmc")
        med = {"source": "MED", "pubYear": 2022, "journalAbbreviation": "J Abbr"}
        blank = ("", "", "")
        official = {"title": ["Official"], "issued": {"date-parts": [[2025]]}, "container-title": ["Full"]}
        cases = [
            (route, article, ("'=Title", "2021", "Journal"), True),
            (index, med, ("", "2022", "J Abbr"), True),
            (dict(route, kind="search"), article, blank, False),
            (dict(index, direction="forward"), med, blank, False),
            (index, article, blank, False), (route, med, blank, False),
            (route, article | {"year": "0000", "article-title": {}}, ("", "", "Journal"), True),
            (index, dict(med, pubYear=True, journalAbbreviation=[]), blank, False),
            (route, {"openalex_work": "other", "article-title": "Wrong", "journal-title": "Wrong"}, blank, False),
            (route, {"article-title": ["Wrong"], "journal-title": {}, "year": "２０２０"}, blank, False),
            (route, article | official, ("Official", "2025", "Full"), False),
        ]
        data = {"candidates": [], "observations": [], "original_unresolved_references": [
            {"payload": payload, "route": source} for source, payload, *_ in cases]}
        original = copy.deepcopy(data)
        with tempfile.TemporaryDirectory() as folder:
            report = write_import_issues(Path(folder), data)
            with (Path(folder) / report["file"]).open(encoding="utf-8-sig", newline="") as stream:
                rows = list(csv.DictReader(stream))
        self.assertEqual(data, original)
        self.assertEqual(report["by_issue"], {"未能导入": len(cases)})
        for row, (_, payload, expected, hinted) in zip(rows, cases, strict=True):
            with self.subTest(payload=payload):
                self.assertEqual((row["题名"], row["年份"], row["刊名"]), expected)
                self.assertEqual("引文信息尚未核实" in row["下一步"], hinted)

    def test_import_citation_hints_handle_malformed_data_and_escape_spreadsheet_values(self):
        payloads = [
            {"source": "MED", "journalInfo": {"journal": {"title": "=2+3", "issn": "+123"}, "volume": 8},
             "pageInfo": "@cell", "authorList": {"author": "unparseable"}},
            {"source": "PPR", "journalInfo": [], "authorList": None},
            {"source": {}, "container-title": [None, "=bad"], "author": {}, "article-number": "=123", "ISSN": 4},
        ]
        provenance = {"candidates": [], "observations": [],
                      "original_unresolved_references": [{"payload": p} for p in payloads]}
        with tempfile.TemporaryDirectory() as folder:
            report = write_import_issues(Path(folder), provenance)
            with (Path(folder) / report["file"]).open(encoding="utf-8-sig", newline="") as stream:
                a, b, c = csv.DictReader(stream)
        self.assertEqual((a["刊名"], a["页码"], a["ISSN"]), ("'=2+3", "'@cell", "'+123"))
        self.assertEqual((a["卷"], a["作者条目数"], b["刊名"], c["ISSN"]), ("", "", "", ""))
        self.assertEqual((c["刊名"], c["文章编号"]), ("'=bad", "'=123"))

    def test_open_indexes_show_their_own_citation_fields_without_guessing_which_is_right(self):
        payload = {"title": "Report", "doi": "10.1234/one", "pmcid": "PMC123", "pmid": "456",
                   "volume": "9", "issue": "4", "journal": "=Example", "standard_numbers": ["0123-4567"],
                   "authors": ["Ana Fox", "David Kim"], "year": "2022", "pages": "54-57",
                   "openalex_work": "https://openalex.org/W17"}
        other = dict(payload, year="2023", pages="45", openaire_product="@invalid")
        del other["openalex_work"]
        provenance = {"candidates": [{"candidate_id": "b", "conflicts": {"title": ["a", "b"]},
                                      "computed_conflicts": {"year": ["2022", "2023"]}}],
                      "original_unresolved_references": [], "observations": [
                          {"candidate_id": "b", "record_index": None, "unresolved_reason": "withheld_conflicting_candidate",
                           "observation": {"payload": item, "route": {"provider": key}}}
                          for key, item in (("openalex", payload), ("openaire", other))]}
        with tempfile.TemporaryDirectory() as folder:
            summary = write_import_issues(Path(folder), provenance)
            with (Path(folder) / summary["file"]).open(encoding="utf-8-sig", newline="") as stream:
                a, b = csv.DictReader(stream)
        self.assertEqual((a["年份"], b["年份"], a["页码"], b["页码"]), ("2022", "2023", "54-57", "45"))
        self.assertEqual((a["刊名"], b["卷"], b["期"], a["ISSN"]), ("'=Example", "9", "4", "0123-4567"))
        self.assertEqual((a["作者条目数"], a["PMCID"], b["PMID"]), ("2", "PMC123", "456"))
        self.assertEqual((a["平台编号"], b["平台编号"]), ("https://openalex.org/W17", "'@invalid"))
        self.assertIn("年份", a["下一步"])
        self.assertIn("题名", b["下一步"])

    def title_issues(self, *titles, notice=False):
        data = {"candidates": [{"candidate_id": "entry", "conflicts": {"title": ["ignore", "declared"]},
                                "computed_conflicts": {}}],
                "original_unresolved_references": [], "observations": []}
        for title in titles:
            payload = {"title": title}
            if notice:
                payload["dblp_hold"] = "notice"
            data["observations"].append({"record_index": None, "candidate_id": "entry",
                                         "unresolved_reason": "withheld_conflicting_candidate",
                                         "observation": {"payload": payload}})
        before = copy.deepcopy(data)
        with tempfile.TemporaryDirectory() as folder:
            report = write_import_issues(Path(folder), data)
            with (Path(folder) / report["file"]).open(encoding="utf-8-sig", newline="") as f:
                rows = list(csv.DictReader(f))
        self.assertEqual(before, data)
        self.assertEqual(len(rows), len(titles))
        return [row["下一步"] for row in rows]

    def test_raw_title_position_uses_all_observed_variants_and_preserves_signs(self):
        hints = self.title_issues("A-B", "A-Bx", ["A−B"], "A-B")
        self.assertTrue(all("第 2 位" in hint for hint in hints))
        self.assertIn("连字符", hints[0])
        self.assertIn("数学减号", hints[2])
        self.assertEqual(hints[0], hints[3])

    def test_raw_title_position_distinguishes_end_case_and_hidden_characters(self):
        cases = [("Study", "Study.", 6, "题名结束", "句点"),
                 ("Ox", "OX", 2, "“x”", "“X”"),
                 ("Q\u200bR", "Q\u202eR", 2, "零宽空格", "U+202E")]
        for a, b, pos, first, second in cases:
            with self.subTest(a=a, b=b):
                left, right = self.title_issues(a, [b])
                self.assertIn(f"第 {pos} 位", left)
                self.assertIn(first, left)
                self.assertIn(second, right)
                self.assertNotIn("\u202e", right)

    def test_no_guessed_difference_for_malformed_or_equal_titles_and_notice_wins(self):
        for third in (None, " ", ["A", "B"], [None], {"title": "C"}):
            hints = self.title_issues("A", "B", third)
            self.assertTrue(all("第 " not in hint for hint in hints))
        self.assertTrue(all("第 " not in hint for hint in self.title_issues("A", ["A"])))
        self.assertTrue(all("暂停引用" in hint and "第 " not in hint
                            for hint in self.title_issues("A", "B", notice=True)))

    def test_import_issues_show_each_withheld_observation_and_unresolved_reference(self):
        provenance = {
            "candidates": [{"candidate_id": "a", "conflicts": {"source": ["MED", "Crossref"]},
                            "computed_conflicts": {"year": ["2024", "2025"]}}],
            "observations": [
                {"candidate_id": "a", "record_index": None, "unresolved_reason": "withheld_conflicting_candidate",
                 "observation": {"payload": {"title": "=Example", "source": "MED", "id": "123", "pubYear": "2025"}}},
                {"candidate_id": "a", "record_index": None, "unresolved_reason": "withheld_conflicting_candidate",
                 "observation": {"payload": {"title": ["Example"], "source": "Crossref", "DOI": "10.1000/a",
                                             "issued": {"date-parts": [[2024]]}}}},
                {"candidate_id": "b", "record_index": 0, "observation": {"payload": {"title": "Imported"}}},
            ],
            "original_unresolved_references": [
                {"reason": "crossref_component_without_title", "payload": {"DOI": "10.1000/fig1"}},
                {"payload": {"title": [None], "issued": {"date-parts": [[None]]}}}, None,
            ],
        }
        before = copy.deepcopy(provenance)
        with tempfile.TemporaryDirectory() as folder:
            summary = write_import_issues(Path(folder), provenance)
            self.assertEqual(summary["rows"], 5)
            with (Path(folder) / summary["file"]).open(encoding="utf-8-sig", newline="") as stream:
                rows = list(csv.DictReader(stream))
            self.assertEqual(len(rows), 5)
            self.assertEqual(rows[0]["题名"], "'=Example")
            self.assertEqual((rows[0]["年份"], rows[1]["年份"]), ("2025", "2024"))
            self.assertEqual(rows[0]["PMID"], "123")
            self.assertIn("year", rows[1]["冲突字段"])
            self.assertEqual(rows[1]["原始位置"], "observations[1]")
            self.assertEqual(rows[2]["原始位置"], "original_unresolved_references[0]")
            self.assertIn("组件", rows[2]["问题"])
            self.assertEqual(rows[3]["年份"], "")
            self.assertFalse(any(row["题名"] == "Imported" for row in rows))
        self.assertEqual(provenance, before)
