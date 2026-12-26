"""Question hit counts, reading priorities and holds from independent result folders."""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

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
