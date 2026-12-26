"""Question hit counts, reading priorities and holds from independent result folders."""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from litsearch.core import keyword_hits
from litsearch.synthesis_plan import assign, find_leads, normalize_outline
from litsearch.synthesis_sources import Catalog, Lead, load_catalog
from tests.synthesis_fixture import fixture, outline, read


def pointer(n: int, step: str, *, run=1, title="Machine learning", abstract="", doi="", background=False) -> Lead:
    return Lead(run, n, None if step == "screened_out" else n - 1, title, abstract, doi, "", step, background)


class ReadingTests(unittest.TestCase):
    def setUp(self):
        self.spec = outline()
        p, q = self.spec["points"]
        p.update(terms=["machine learning", "validation"])
        q.update(terms=["machine learning"], dois=["10.1234/required"])

    def rows(self, *leads: Lead):
        catalog = Catalog(leads=list(leads))
        points = assign(normalize_outline(self.spec), catalog)
        return points, find_leads(points, catalog)

    def test_one_pointer_per_original_row_and_explicit_targets_first_within_step(self):
        source = [
            pointer(2, "verify"), pointer(3, "review_abstract", abstract="Validation"),
            pointer(4, "review_abstract", doi="10.1234/required"), pointer(5, "retracted"),
            pointer(6, "screened_out"), pointer(3, "review_pdf", run=2), pointer(7, "excluded"),
            pointer(8, "missing_id", title="Machine", abstract="learning"),
        ]
        items, rows = self.rows(*source)
        self.assertEqual([(r["来源组"], r["总表序号"]) for r in rows],
                         [(1, 5), (2, 3), (1, 4), (1, 3), (1, 2), (1, 6), (1, 7)])
        self.assertEqual(rows[0]["原复核清单操作"], "暂停引用")
        self.assertEqual(rows[2]["指定 DOI 的问题"], "results")
        self.assertEqual(rows[3]["涉及问题"], "design results")
        self.assertEqual(rows[3]["命中词"], "machine learning、validation")
        self.assertTrue(all(p.papers == 0 and p.gaps for p in items))
        self.assertEqual(find_leads(items, Catalog(leads=source)), rows)
        self.assertEqual([sum(p.next_steps.values()) for p in items], [7, 7])

    def test_only_gaps_and_distinct_advice_per_question(self):
        self.spec["points"][0]["pdf"] = True
        item = pointer(3, "review_abstract", background=True)
        points, rows = self.rows(item)
        self.assertEqual(rows[0]["复核分组"], "需补材料或换原始研究")
        self.assertIn("需补全文", rows[0]["按问题核对"])
        self.assertIn("综述仅作背景", rows[0]["按问题核对"])
        points[0].gaps.clear()
        rows = find_leads(points, Catalog(leads=[item]))
        self.assertEqual(rows[0]["涉及问题"], "results")
        self.assertFalse(points[0].next_steps)
        points[1].gaps.clear()
        self.assertEqual(find_leads(points, Catalog(leads=[item])), [])

    def test_equal_text_reuses_only_term_hits_inside_one_outline(self):
        source = [
            pointer(2, "verify"), pointer(2, "review_pdf", run=2, doi="10.1234/required"),
            pointer(3, "excluded"), pointer(4, "verify"), pointer(5, "verify", title="Machine", abstract="learning"),
            pointer(6, "verify", abstract="Validation"),
        ]
        source[3].caution = "另一批次有更新通知"
        with patch("litsearch.synthesis_plan.keyword_hits", wraps=keyword_hits) as match:
            points, rows = self.rows(*source)
            self.assertEqual(match.call_count, 3)
            self.assertEqual([sum(item.next_steps.values()) for item in points], [5, 5])
            self.assertEqual([(r["来源组"], r["总表序号"]) for r in rows],
                             [(1, 4), (2, 2), (1, 2), (1, 6), (1, 3)])
            self.assertEqual(rows[0]["复核分组"], "先核对风险")
            self.assertIn("更新通知", rows[0]["按问题核对"])
            self.assertEqual([r["指定 DOI 的问题"] for r in rows], ["", "results", "", "", ""])
            self.assertEqual(rows[3]["命中词"], "machine learning、validation")
            for spec in self.spec["points"]:
                spec.update(terms=["validation"])
            _, revised = self.rows(*source)
            self.assertEqual(match.call_count, 6)
            self.assertEqual([(r["总表序号"], r["命中词"]) for r in revised], [(2, ""), (6, "validation")])

    def test_shared_display_text_preserves_individual_rows_counts_and_advice_order(self):
        source = [pointer(n, "review_abstract", title=f"Machine learning {n}", doi=f"10.1234/{n}")
                  for n in range(2, 1052)]
        source[1].step = "review_pdf"
        source[521].step = "review_pdf"
        items, rows = self.rows(*source)
        self.assertEqual(len(rows), len(source))
        for item in items:
            self.assertEqual(list(item.next_steps.items()), [("核对摘要", 1048), ("核对正文", 2)])
        self.assertEqual([r["总表序号"] for r in rows[:2]], [3, 523])
        for row in rows:
            original = source[row["总表序号"] - 2]
            self.assertEqual((row["题名"], row["DOI"], row["候选序号"]),
                             (original.title, original.doi, original.candidate))
        # The CSV retains every row. The in-memory table only needs a few copies of these long cells.
        for column in ("涉及问题", "按问题核对"):
            self.assertLess(len({id(r[column]) for r in rows}), 20)

    def test_equal_sort_keys_keep_the_original_order_across_batches(self):
        source = [pointer(2, "verify", title=("Machine learning " if n % 2 else "Validation ") + str(n))
                  for n in range(513)]
        items, rows = self.rows(*source)
        self.assertEqual([row["题名"] for row in rows], [lead.title for lead in source])
        self.assertEqual([sum(item.next_steps.values()) for item in items], [513, 256])

    def test_equal_keywords_cannot_hide_distinct_targets_holds_or_reading_requirements(self):
        self.spec["points"][0].update(pdf=True, dois=["10.1234/design"])
        source = [pointer(n, "review_abstract") for n in range(2, 10)]
        source[1].background = True
        source[2].doi = "10.1234/design"
        source[3].doi = "10.1234/required"
        source[4].caution = "版本需核对"
        source[5].caution = "书目信息冲突"
        source[6].step = "review_pdf"
        items, rows = self.rows(*source)
        table = {row["总表序号"]: row for row in rows}
        self.assertEqual([r["总表序号"] for r in rows], [6, 7, 8, 4, 5, 2, 9, 3])
        self.assertEqual([table[n]["指定 DOI 的问题"] for n in (2, 4, 5)], ["", "design", "results"])
        self.assertIn("综述仅作背景", table[3]["按问题核对"])
        self.assertEqual(table[3]["复核分组"], "需补材料或换原始研究")
        self.assertEqual(table[6]["按问题核对"], "design、results · 版本需核对")
        self.assertEqual(table[7]["按问题核对"], "design、results · 书目信息冲突")
        self.assertEqual(items[0].next_steps["需补全文证据"], 5)
        self.assertEqual(items[1].next_steps["核对摘要"], 4)
        source[0].caution = "后续变更"
        refreshed = find_leads(items, Catalog(leads=source))
        self.assertEqual(refreshed[0]["按问题核对"], "design、results · 后续变更")
        self.assertEqual(items[1].next_steps["核对摘要"], 3)

    def test_held_rows_point_to_the_conflicting_screened_row_not_its_candidate_position(self):
        # The original conflict does not match the reading terms or appear in the candidate list.
        conflict = pointer(81, "metadata_conflict", run=3, title="Other", doi="10.1234/alpha")
        conflict.candidate = None
        conflict.pmid = "431"
        same = pointer(8, "verify", doi=conflict.doi)
        same.pmid = conflict.pmid
        other = pointer(9, "verify", doi="10.1234/unrelated")
        same.caution = other.caution = "原核对提示"
        items, rows = self.rows(same, other, conflict)
        self.assertEqual([r["总表序号"] for r in rows], [8, 9])
        original = "design、results · 原核对提示"
        self.assertEqual(rows[0]["按问题核对"], original + "。同 DOI、PMID 的书目冲突可先查来源 3 的总表第 81 条")
        self.assertEqual(rows[1]["按问题核对"], original)
        self.assertTrue(all(r["复核分组"] == "先核对风险" for r in rows))
        self.assertTrue(all(item.next_steps == {"原核对提示": 2} for item in items))
        self.assertEqual(same.caution, "原核对提示")

    def test_separate_conflict_locators_require_direct_identifiers_and_an_existing_hold(self):
        doi = pointer(6, "metadata_conflict", run=2, title="Other", doi="10.1234/alpha")
        pmid = pointer(29, "metadata_conflict", run=3, title="Other")
        pmid.pmid = "123"
        held = pointer(2, "verify", doi=doi.doi)
        held.pmid, held.caution = pmid.pmid, "请先核对"
        invalid = pointer(3, "verify")
        invalid.pmid, invalid.caution = "0123", held.caution
        unflagged = pointer(4, "verify", doi=doi.doi)
        wrong = pointer(12, "metadata_conflict", run=4, title="Other")
        wrong.pmid = invalid.pmid
        later = pointer(15, "metadata_conflict", run=5, title="Other", doi=doi.doi)
        _, rows = self.rows(held, invalid, unflagged, doi, pmid, wrong, later)
        self.assertEqual(len(rows), 3)
        note = rows[0]["按问题核对"]
        self.assertIn("同 DOI 的书目冲突可先查来源 2 的总表第 6 条", note)
        self.assertIn("同 PMID 的书目冲突可先查来源 3 的总表第 29 条", note)
        self.assertNotIn("来源 5", note)
        self.assertEqual(rows[1]["按问题核对"], "design、results · 请先核对")
        self.assertEqual(rows[2]["复核分组"], "需核验书目")
        self.assertNotIn("书目冲突", rows[2]["按问题核对"])

    def test_doi_only_match_and_cross_run_hold(self):
        item = pointer(3, "review_pdf", title="Unknown title", doi="10.1234/required")
        item.caution = "同一编号另有更新通知"
        _, rows = self.rows(item)
        self.assertEqual(rows[0]["复核分组"], "先核对风险")
        self.assertEqual(rows[0]["涉及问题"], "results")
        self.assertEqual(rows[0]["原复核清单操作"], "核对正文")
        self.assertIn("更新通知", rows[0]["按问题核对"])
        self.assertFalse(rows[0]["命中词"])

    def test_same_identifier_in_an_excluded_run_takes_priority_over_a_readable_card(self):
        with tempfile.TemporaryDirectory() as tmp, patch("socket.socket.connect", side_effect=AssertionError):
            root = Path(tmp)
            pending = fixture(root / "a")
            excluded = fixture(root / "b", approved=False, doi="10.1234/synthetic-pending",
                               title="Machine learning explicit exclusion")
            catalog = load_catalog([pending, excluded])
            first = next(lead for lead in catalog.leads if lead.run == 1)
            self.assertEqual(first.step, "review_abstract")
            self.assertTrue(first.caution)
            self.assertTrue(read(pending / "review_ready.json"))
