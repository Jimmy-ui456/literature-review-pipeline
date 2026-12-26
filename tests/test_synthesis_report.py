"""Offline preview and editor behavior on synthetic report data."""
import csv
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from litsearch.synthesis import prepare
from litsearch.synthesis_sources import Catalog
from tests.synthesis_fixture import outline, save
from tests.test_synthesis_reading import pointer


class ReportTests(unittest.TestCase):
    def test_shared_doi_warning_names_only_the_question_without_a_matching_search(self):
        value = outline()
        for point in value["points"]:
            point["dois"] = ["10.1234/shared"]
        value["points"][1]["terms"] = []
        with tempfile.TemporaryDirectory() as tmp, patch("socket.socket.connect", side_effect=AssertionError):
            root = Path(tmp)
            out = root / "report"
            result = prepare(out, outline_file=save(root / "plan.json", value))
            self.assertEqual((result["planned_dois"], result["deferred_dois"], result["network_requests"]), (1, 0, 0))
            html = (out / "index.html").read_text(encoding="utf-8")
            self.assertIn("results 未填写检索词", html)
            self.assertNotIn("design 未填写检索词", html)
            self.assertNotIn("results 的检索词在其他批次", html)

    def test_missing_terms_leave_a_visible_pending_doi_without_a_fake_query(self):
        value = outline()
        for point in value["points"]:
            point.update(terms=[], dois=["10.1234/synthetic"])
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            out = root / "report"
            summary = prepare(out, outline_file=save(root / "plan.json", value))
            self.assertEqual((summary["plans"], summary["planned_dois"], summary["deferred_dois"]), (0, 0, 1))
            self.assertIn("未列入补查计划的 DOI", (out / "index.html").read_text(encoding="utf8"))
            self.assertFalse((out / "search").exists())

    def test_preview_is_bounded_and_preserves_raw_links_without_leaking_abstracts(self):
        self.spec = outline()
        leads = [pointer(i, "verify", title=f"Machine learning {i}", abstract="Private sample")
                 for i in range(2, 22)]
        leads.append(pointer(22, "review_abstract", title="Machine learning <script>alert(1)</script>"))
        with tempfile.TemporaryDirectory() as tmp, patch("socket.socket.connect", side_effect=AssertionError):
            root = Path(tmp)
            out = root / "report"
            with patch("litsearch.synthesis.load_catalog", return_value=Catalog(leads=leads)):
                summary = prepare(out, outline_file=save(root / "spec.json", self.spec))
            self.assertEqual(summary["lead_groups"], {"hold": 0, "read": 1, "verify": 20, "supply": 0, "outside": 0})
            self.assertEqual((summary["lead_rows"], summary["lead_matches"]), (21, 42))
            self.assertFalse((out / "manuscript.md").exists())
            html = (out / "index.html").read_text(encoding="utf-8")
            self.assertIn("总表第 22 条", html)
            self.assertNotIn("总表第 21 条", html)
            self.assertNotIn("<script>alert", html)
            self.assertIn("&lt;script&gt;", html)
            self.assertNotIn("Private sample", html)
            with (out / "reading_leads.csv").open(encoding="utf-8-sig", newline="") as handle:
                rows = list(csv.DictReader(handle))
            self.assertEqual(len(rows), 21)
            self.assertEqual(rows[0]["总表序号"], "22")
            self.assertNotIn("Private sample", str(rows))
