"""Offline regressions for draft inheritance and question-level evidence locks."""
import csv
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from litsearch import synthesis
from litsearch.synthesis_draft import read_previous
from litsearch.synthesis_sources import digest, load_catalog
from tests.synthesis_fixture import fixture, outline, read, save


class RevisionTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        offline = patch("socket.socket.connect", side_effect=AssertionError("unexpected network"))
        offline.start()
        self.addCleanup(offline.stop)
        self.run_dir = fixture(self.root / "source")
        self.ids = list(load_catalog([self.run_dir]).claims)
        self.plan = outline(*self.ids)

    def build(self, name, previous=None, **kwargs):
        target = self.root / name
        synthesis.prepare(target, runs=(self.run_dir,), previous=previous,
                          outline_file=save(self.root / "plan.json", self.plan), **kwargs)
        return target

    def test_title_only_revision_needs_no_draft_line_counts(self):
        first = self.build("first")
        self.plan["title"] += "（续）"
        with patch("litsearch.synthesis_draft.Counter", side_effect=AssertionError("unchanged lines")):
            second = self.build("second", first)
        with (second / "changes.csv").open(encoding="utf-8-sig", newline="") as handle:
            rows = list(csv.DictReader(handle))
        self.assertEqual([r["核对事项"] for r in rows], ["综述题目"] * 2)
        for row in rows:
            self.assertEqual((row["增加的论点"], row["移除的论点"]), ("", ""))
            self.assertEqual((row["新增或改写行"], row["移除或替换行"]), ("0", "0"))

    def test_large_link_edits_keep_both_orders_and_repeated_lines(self):
        point = self.plan["points"][0]
        ids = [f"{n:024x}" for n in range(510)]
        old = [*ids[:499][::-1], self.ids[0]]
        new = [*ids[9:501], *ids[503:510][::-1], self.ids[0]]
        self.assertEqual((len(old), len(new)), (500, 500))
        point["claims"] = old
        first = self.build("first")
        line, = read_previous(first).lines["design"]
        copy = self.root / "copy.txt"
        raw = (first / "draft.txt").read_text(encoding="utf-8")
        copy.write_text(raw.replace(line, line + "\n" + line), encoding="utf-8")
        duplicate = self.build("duplicate", first, draft=copy)
        point["claims"] = new
        copy.write_text(raw, encoding="utf-8")
        last = self.build("last", duplicate, draft=copy)
        with (last / "changes.csv").open(encoding="utf-8-sig", newline="") as handle:
            row, = csv.DictReader(handle)
        self.assertEqual(row["增加的论点"].split(), [*ids[499:501], *ids[503:510][::-1]])
        self.assertEqual(row["移除的论点"].split(), ids[:9][::-1])
        self.assertEqual((row["新增或改写行"], row["移除或替换行"]), ("0", "1"))
        self.assertNotIn(line, str(row))

    def test_automatic_lines_follow_selection_and_order(self):
        point = self.plan["points"][0]
        point["claims"] = self.ids.copy()
        first = self.build("first")
        a, b = read_previous(first).lines["design"]
        point["claims"].reverse()
        second = self.build("second", first)
        self.assertEqual(read_previous(second).lines["design"], [b, a])
        point["claims"].pop()
        third = self.build("third", second)
        self.assertEqual(read_previous(third).lines["design"], [b])
        self.assertEqual(read_previous(third).automatic["design"], {self.ids[1]: 0})

    def test_keep_manual_line_and_blank_question_when_links_change(self):
        design, results = self.plan["points"]
        design["claims"] = self.ids.copy()
        first = self.build("first")
        a, b = read_previous(first).lines["design"]
        manual = "作者补充说明。" + a
        text = (first / "draft.txt").read_text(encoding="utf-8")
        edit = self.root / "edit.txt"
        edit.write_text(text.replace(a, manual).removesuffix(b + "\n"), encoding="utf-8")
        second = self.build("second", first, draft=edit)
        self.assertEqual(read_previous(second).automatic, {"design": {self.ids[1]: 1}, "results": None})
        design["claims"] = results["claims"] = []
        third = self.build("third", second)
        self.assertEqual(read_previous(third).lines, {"design": [manual], "results": []})
        results["claims"] = self.ids[1:]
        fourth = self.build("fourth", third)
        self.assertEqual(read_previous(fourth).lines, {"design": [manual], "results": []})

    def test_locked_question_survives_unrelated_edit_but_not_retitle(self):
        locked = self.build("locked", self.build("first"), lock=("results",))
        self.plan["points"][0]["question"] = "验证集来自哪里？"
        updated = self.build("updated", locked)
        self.assertEqual(read_previous(updated).locked, {"results"})
        self.plan["title"] = "另一项综述"
        with self.assertRaisesRegex(ValueError, "results"):
            self.build("retitled", updated)
        self.assertFalse((self.root / "retitled").exists())

    def test_change_list_keeps_removals_and_omits_unchanged_survivors(self):
        first = self.build("first")
        self.assertFalse((first / "changes.csv").exists())
        self.plan["points"].pop(0)
        self.plan["points"].append({"id": "extra", "section": "局限", "question": "哪些仍需核实？"})
        second = self.build("second", first)
        with (second / "changes.csv").open(encoding="utf-8-sig", newline="") as handle:
            rows = list(csv.DictReader(handle))
        self.assertEqual([(r["问题编号"], r["状态"]) for r in rows], [("extra", "新增"), ("design", "移除")])
        self.assertEqual(rows[1]["移除的论点"], self.ids[0])
        self.assertEqual(rows[1]["移除或替换行"], "1")
        self.assertNotIn("合成测试使用了", str(rows))
        third = self.build("third", second, lock=("results",))
        with (third / "changes.csv").open(encoding="utf-8-sig", newline="") as handle:
            locked, = csv.DictReader(handle)
        self.assertEqual((locked["问题编号"], locked["核对事项"]), ("results", "已锁定"))
        repeated = self.build("repeat", third)
        self.assertEqual(read(repeated / "synthesis_manifest.json")["summary"]["changed_points"], 0)

    def test_planning_only_revisions_distinguish_changed_questions_and_replaced_ids(self):
        first, second, third = (self.root / name for name in ("plan-a", "plan-b", "plan-c"))
        synthesis.prepare(first, title="模型验证", terms=["domain shift"])
        plan = read(first / "outline.json")
        plan["points"][0]["question"] = "训练集和验证集是否独立？"
        for n, point in enumerate(plan["points"][1:], 1):
            point["id"] = f"replacement-{n}"
        summary = synthesis.prepare(second, previous=first, outline_file=save(self.root / "next.json", plan))
        self.assertEqual((summary["added_points"], summary["changed_points"], summary["removed_points"]),
                         (3, 1, 3))
        self.assertEqual(summary["change_rows"], 7)
        self.assertIn("新增 3 · 修改 1 · 移除 3", (second / "index.html").read_text(encoding="utf-8"))
        repeated = synthesis.prepare(third, previous=second)
        for key in ("change_rows", "added_points", "changed_points", "removed_points", "runs",
                    "claims", "exported_points", "network_requests"):
            self.assertEqual(repeated[key], 0, key)
        self.assertEqual(read(third / "outline.json"), plan)

    def test_reorder_and_field_changes_can_be_reviewed_independently(self):
        first = self.build("first")
        self.plan["points"].reverse()
        self.plan["points"][0]["min_papers"] = 2
        next_version = self.build("reordered", first)
        with (next_version / "changes.csv").open(encoding="utf-8-sig", newline="") as handle:
            rows = list(csv.DictReader(handle))
        self.assertEqual([row["核对事项"] for row in rows], ["问题顺序、篇数", "问题顺序"])
        self.assertEqual([row["新增或改写行"] for row in rows], ["0", "0"])

    def test_same_text_and_id_cannot_hide_source_or_condition_changes(self):
        first = self.build("first")
        locked = self.build("locked", first, lock=("results",))
        # Isolate the draft guard from any upstream regeneration of claim IDs.
        for change in ("reference", "context"):
            catalog = load_catalog([self.run_dir])
            row = catalog.claims[self.ids[1]]
            if change == "reference":
                row.paper["reference_sha256"] = digest("different bibliography")
            else:
                row.data["context"]["time"] = "day 7"
            with self.subTest(change=change), patch.object(synthesis, "load_catalog", return_value=catalog):
                with self.assertRaisesRegex(ValueError, "results"):
                    self.build("carry", locked)
                with self.assertRaisesRegex(ValueError, "results"):
                    self.build("new", first, lock=("results",))

    def test_legacy_requires_unlocked_review_and_preserves_unattributed_text(self):
        locked = self.build("locked", self.build("first"), lock=("results",))
        original = read_previous(locked).lines
        path = locked / "synthesis_manifest.json"
        manifest = read(path)
        manifest["schema_version"] = 1
        for key in ("bindings", "automatic"):
            del manifest["state"][key]
        manifest["version"] = digest(manifest["state"])
        save(path, manifest)
        with self.assertRaisesRegex(ValueError, "results"):
            self.build("carry", locked)
        with self.assertRaisesRegex(ValueError, "design"):
            self.build("new", locked, unlock=("results",), lock=("design",))
        reviewed = self.build("reviewed", locked, unlock=("results",))
        self.assertEqual(read_previous(reviewed).lines, original)
        self.assertEqual(read_previous(reviewed).locked, set())
        self.plan["points"][0]["claims"] = []
        current = self.build("current", reviewed, lock=("results",))
        self.assertEqual(read_previous(current).lines, original)
        self.assertEqual(read_previous(current).locked, {"results"})
