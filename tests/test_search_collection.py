"""Do not let independent keyword searches clear each other's holds or trigger new requests."""
from __future__ import annotations

import contextlib
import csv
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from litsearch import access_batch, public_search as search, search_assistant, search_collection as combined
from litsearch.models import Record
from litsearch.net import NetworkError
from scripts.run_synthetic_demo import network_blocked
from tests.test_discovery import FakeClient, article, crossref_article, crossref_page, page


def read(path):
    return json.loads(path.read_bytes())


class CollectionTests(unittest.TestCase):
    def setUp(self):
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        self.root = Path(home.name)
        self.first = self.search("photonic fiber", [article("101", "Photonic fiber for sensing",
                                doi="10.1234/one"), article("103", "Photonic fibre and light", doi="10.1234/alt")])
        self.other = self.search("photonic fibre", [
            crossref_article("one", "Photonic fiber for sensing"),
            crossref_article("two", "Photonic fibre at sea")], journal=True)

    def search(self, term, rows, journal=False, failed=False):
        query = search.prepare(term, europepmc=not journal or failed, crossref=journal)
        def response(url):
            if "api.crossref.org" in url:
                return crossref_page(rows)
            return NetworkError("lost", category="timeout") if failed else page(rows=rows)
        with network_blocked(), patch.object(search, "HttpClient", return_value=FakeClient(response)), \
                patch.object(search, "MIN_INTERVAL", 0):
            return search.run(query, self.root, online=True).directory

    def join(self, *folders):
        with network_blocked(), patch.object(search, "HttpClient", side_effect=AssertionError("network")), \
                patch("litsearch.cli.HttpClient", side_effect=AssertionError("network")):
            return combined.run(tuple(folders), self.root)

    def test_offline_union_only_real_routes_preserves_lineage_and_reads_original_responses(self):
        path = self.first / "screen/literature_records.json"
        path.write_text('[{"doi":"10.1234/forged","review_status":"approved"}]', encoding="utf8")
        before = path.read_bytes()
        result = self.join(self.first / "capture", self.other / "screen")
        self.assertEqual(path.read_bytes(), before)
        self.assertEqual((result.network, result.retained), (0, 3))
        screen = result.report.parent
        data = read(screen / "run_manifest.json")
        self.assertEqual(data["counts"]["review_ready"], 0)
        self.assertEqual(data["metadata_cache"]["network"], 0)
        self.assertEqual(data["batch_changes"]["new_after_screening"], 1)
        self.assertEqual(data["batch_changes"]["distinct"], 3)
        self.assertEqual(data["batch_changes"]["added"], 2)
        self.assertIn("合并后新增", result.report.read_text(encoding="utf8"))
        self.assertEqual({(r["provider"], r["term"]) for r in data["query_coverage"]["routes"]},
                         {("europepmc", "photonic fiber"), ("crossref", "photonic fibre")})
        with (screen / "batch_changes.csv").open(encoding="utf-8-sig", newline="") as f:
            positions = {r["DOI"]: r for r in csv.DictReader(f)}
        self.assertEqual(positions["10.1234/one"]["原始批次"], "1 / 2")
        self.assertEqual(positions["10.1234/alt"]["变化"], "合并后新命中")
        self.assertEqual({x.doi for x in access_batch.catalog(result.directory).choices},
                         {"10.1234/one", "10.1234/two", "10.1234/alt"})
        self.assertTrue(all(r["review_status"] == "pending" for r in read(screen / "literature_records.json")))
        with self.assertRaises(ValueError):
            search.from_folder(result.directory)

    def test_conflicting_title_blocks_the_whole_doi_including_apparently_good_records(self):
        issue = self.search("photonic fibre", [crossref_article("one", "Unrelated photonic fibre")], journal=True)
        result = self.join(self.first, issue)
        root = result.report.parent
        self.assertEqual(read(root / "run_manifest.json")["batch_changes"]["removed"], 1)
        self.assertIn("10.1234/one", (root / "import_issues.csv").read_text(encoding="utf8"))
        self.assertNotIn("10.1234/one", {c.doi for c in access_batch.catalog(root).choices})
        other = self.join(self.first, issue, self.other)
        records = read(other.report.parent / "literature_records.json")
        self.assertNotIn("10.1234/one", [r["doi"] for r in records])

    def test_removed_doi_has_replayed_title_reason_and_exact_source_of_details(self):
        issue = self.search("photonic fibre", [crossref_article("one", "Unrelated photonic fibre")], journal=True)
        (self.first / "screen/literature_records.json").write_text("[]", encoding="utf8")
        result = self.join(self.first, issue)
        screen = result.report.parent
        with (screen / "batch_changes.csv").open(encoding="utf-8-sig", newline="") as f:
            rows = list(csv.DictReader(f))
        removed, = (r for r in rows if r["变化"] == "合并后未入选")
        self.assertEqual((removed["DOI"], removed["合并序号"]), ("10.1234/one", ""))
        self.assertEqual(removed["题名"], "Photonic fiber for sensing")
        self.assertIn("题名", removed["核对原因"])
        self.assertEqual(removed["核对文件"], "import_issues.csv")
        self.assertTrue((screen / removed["核对文件"]).is_file())
        self.assertTrue(all(not r["核对原因"] and not r["核对文件"] for r in rows if r["合并序号"]))
        self.assertEqual(read(screen / "run_manifest.json")["batch_changes"]["withheld"], 1)
        self.assertIn("核对原因", result.report.read_text(encoding="utf8"))
        self.assertEqual(result.network, 0)

    def test_known_check_routes_merged_holds_without_guessing_which_dois_are_affected(self):
        from litsearch import known_papers, screening_benchmark

        issue = self.search("photonic fibre", [crossref_article("one", "Unrelated photonic fibre")], journal=True)
        screen = self.join(self.first, issue).report.parent
        known = self.root / "known.csv"
        known.write_text("DOI\n10.1234/one\n10.1234/unseen\n", encoding="utf8")
        out = self.root / "audit"
        out.mkdir()
        with network_blocked(), contextlib.redirect_stdout(io.StringIO()) as log:
            self.assertEqual(screening_benchmark.main([
                "--run", str(screen), "--known-dois", str(known), "--output", str(out / "cli.json")]), 0)
            report = read(out / "cli.json")
            page, _ = known_papers.write_coverage(out, report)
        run, = report["runs"]
        self.assertEqual(run["not_in_input"], ["10.1234/one", "10.1234/unseen"])
        self.assertEqual(run["input_check_files"], ["batch_changes.csv", "import_issues.csv"])
        html = page.read_text(encoding="utf8")
        for text in (log.getvalue(), html):
            self.assertIn("batch_changes.csv", text)
            self.assertIn("合并后未入选", text)
            self.assertIn("import_issues.csv", text)
            self.assertIn("不一定涉及", text)
            self.assertNotIn("仅第一轮", text)
        self.assertNotIn("在原数据库用 DOI 查找", html)

    def test_hidden_title_space_is_locatable_without_unlocking_the_doi(self):
        extra = self.search("photonic fibre", [crossref_article("one", "Photonic\u00a0fiber for sensing")],
                            journal=True)
        result = self.join(self.first, extra)
        root = result.report.parent
        with (root / "import_issues.csv").open(encoding="utf-8-sig", newline="") as f:
            rows = [r for r in csv.DictReader(f) if r["DOI"] == "10.1234/one"]
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["题名"], rows[1]["题名"])
        self.assertTrue(all("第 9 位" in r["下一步"] for r in rows))
        self.assertTrue(any("不换行空格" in r["下一步"] for r in rows))
        self.assertNotIn("10.1234/one", {item.doi for item in access_batch.catalog(root).choices})
        self.assertEqual(result.network, 0)

    def test_earlier_hold_keeps_the_fields_to_check_when_combined(self):
        issue = self.search("photonic fibre", [
            article("593", "Photonic fiber for sensing", doi="10.1234/one"),
            article("594", "Unrelated photonic fibre", doi="10.1234/one"),
            article("450", "Photonic fibre at sea", doi="10.1234/three")])
        counts = read(issue / "screen/run_manifest.json")["input"]["counts"]
        self.assertEqual(counts["withheld_conflicting_candidates"], 1)
        screen = self.join(self.first, issue).report.parent
        with (screen / "batch_changes.csv").open(encoding="utf-8-sig", newline="") as f:
            row, = (r for r in csv.DictReader(f) if r["DOI"] == "10.1234/one")
        self.assertEqual((row["变化"], row["原始批次"]), ("合并后未入选", "1"))
        self.assertIn("原批", row["核对原因"])
        self.assertIn("PMID", row["核对原因"])
        self.assertIn("题名", row["核对原因"])
        self.assertEqual(row["核对文件"], "import_issues.csv")
        self.assertEqual(read(screen / "run_manifest.json")["batch_changes"]["withheld"], 1)
        self.assertNotIn("10.1234/one", {item.doi for item in access_batch.catalog(screen).choices})

    def test_prior_hold_keeps_notice_priority_and_uses_only_known_labels(self):
        entry = {"candidate_id": "id", "identifiers": ["doi:10.1234/one"], "withheld": True,
                 "previously_withheld": True, "conflicts": {"other": []}, "computed_conflicts": {}}
        info = {"candidates": [entry], "observations": []}
        self.assertEqual(combined._held_reasons(info)["10.1234/one"], "原批次已有未解决的冲突")
        entry["computed_conflicts"] = {"pages": [], "title": [], "author_count": []}
        entry["conflicts"]["title"] = []
        label = combined._held_reasons(info)["10.1234/one"]
        self.assertIn("题名、页码、作者条目数", label)
        self.assertEqual(label.count("题名"), 1)
        self.assertNotIn("other", label)
        entry["withheld_unresolved_id_or_notice"] = True
        self.assertEqual(combined._held_reasons(info)["10.1234/one"], "标识符或更新通知待核对")
        info["observations"].append({"candidate_id": "id", "observation": {"payload": {"doaj_hold": "notice"}}})
        self.assertIn("撤稿或更正", combined._held_reasons(info)["10.1234/one"])

    def test_batch_report_counts_distinct_dois_without_dropping_or_reordering_rows(self):
        with network_blocked():
            collection = combined.load([str(self.first), str(self.other)])
        candidates = [Record(title="First", doi="10.1234/ONE"),
                      Record(title="No identifier"),
                      Record(title="Same DOI", doi="https://doi.org/10.1234/one")]
        report = collection.report(self.root, candidates)
        with (self.root / report["file"]).open(encoding="utf-8-sig", newline="") as f:
            rows = list(csv.DictReader(f))
        self.assertEqual(report["distinct"], 1)
        self.assertEqual([r["题名"] for r in rows[:3]], ["First", "No identifier", "Same DOI"])
        self.assertEqual([r["变化"] for r in rows[:3]], ["首批已入选", "无 DOI", "首批已入选"])
        self.assertEqual([r["DOI"] for r in rows[:3]], ["10.1234/one", "", "10.1234/one"])
        self.assertEqual(len(rows[3:]), report["removed"])
        self.assertTrue(rows[3:])
        self.assertTrue(all(r["核对文件"] == "screening_decisions.csv" for r in rows[3:]))

        # A late failure must not publish just the retained rows.
        previous = (self.root / report["file"]).read_bytes()
        collection.first_seen.clear()
        with self.assertRaises(KeyError):
            collection.report(self.root, candidates)
        self.assertEqual((self.root / report["file"]).read_bytes(), previous)
        self.assertFalse(list(self.root.glob("*.part")))

    def test_batch_checks_show_notice_before_display_differences(self):
        case = {"candidate_id": "doi:10.1234/one", "identifiers": ["doi:10.1234/one"],
                "withheld": True, "conflicts": {"title": []}, "computed_conflicts": {"journal": []}}
        obs = {"candidate_id": case["candidate_id"], "observation": {"payload": {"dblp_hold": "notice"}}}
        held = combined._held_reasons({"candidates": [case], "observations": [obs]})
        self.assertIn("撤稿或更正", held["10.1234/one"])
        case["withheld"] = False
        self.assertEqual(combined._held_reasons({"candidates": [case], "observations": [obs]}), {})

    def test_malformed_or_changed_snapshot_cannot_silently_expand_the_list(self):
        capture = self.other / "capture"
        snapshot = capture / read(capture / "responses.json")[0]["file"]
        snapshot.write_bytes(snapshot.read_bytes() + b" ")
        with self.assertRaises(ValueError):
            self.join(self.first, self.other)
        self.assertFalse(list(self.root.glob("combined-*")))

    def test_missing_provider_is_not_reported_complete(self):
        incomplete = self.search("photonic fibre", [crossref_article("two", "photonic fibre")],
                                 journal=True, failed=True)
        result = self.join(self.first, incomplete)
        self.assertEqual((result.checked, result.total, result.network), (1, 2, 0))
        self.assertIn("缺口", result.message)
        data = read(result.report.parent / "run_manifest.json")
        self.assertEqual(data["input"]["status"], "partial")
        self.assertGreater(data["input"]["batches"][1]["errors"], 0)

    def test_duplicate_inputs_out_of_bounds_and_nested_output_are_rejected(self):
        for folders in ((self.first,), (self.first, self.first / "capture"), (self.first, self.other) * 4):
            with self.assertRaises(ValueError):
                self.join(*folders)
        with network_blocked(), self.assertRaises(ValueError):
            combined.run((self.first, self.other), self.first / "screen")
        self.assertFalse(list(self.first.rglob("combined-*")))

    def test_cli_is_headless_and_requires_a_save_parent(self):
        with network_blocked(), contextlib.redirect_stdout(io.StringIO()) as text:
            self.assertEqual(search_assistant.main(["--combine", str(self.first), str(self.other),
                                                    "--out-dir", str(self.root)]), 0)
            self.assertIn("本机合并", text.getvalue())
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            search_assistant.main(["--combine", str(self.first), str(self.other)])
