"""Reading previews must point into the original, unfiltered list of leads."""
import csv
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from litsearch.synthesis import prepare
from litsearch.synthesis_report import _reading
from litsearch.synthesis_sources import Catalog
from tests.synthesis_fixture import outline, save
from tests.test_synthesis_reading import pointer


class LeadPositionTests(unittest.TestCase):
    def preview(self, leads):
        with tempfile.TemporaryDirectory() as tmp, patch("socket.socket.connect", side_effect=AssertionError):
            root = Path(tmp)
            out = root / "report"
            with patch("litsearch.synthesis.load_catalog", return_value=Catalog(leads=leads)):
                prepare(out, outline_file=save(root / "outline.json", outline()))
            html = (out / "index.html").read_text(encoding="utf-8")
            with (out / "reading_leads.csv").open(encoding="utf-8-sig", newline="") as src:
                return html.split('id="reading">')[1].split("</section>")[0], list(csv.DictReader(src))

    def test_preview_keeps_full_table_positions_after_group_truncation(self):
        held = [pointer(i, "metadata_conflict") for i in range(20, 27)]
        held[-1].caution = "额外核实"
        page, rows = self.preview([pointer(20, "review_pdf", run=2), *reversed(held),
                                   pointer(20, "screened_out", run=3)])
        self.assertEqual(len(rows), 9)
        self.assertIn("按原顺序查看 L7", page)
        self.assertEqual(rows[7]["候选序号"], "19")
        self.assertEqual(rows[8]["候选序号"], "")
        self.assertEqual(page.count("<li>"), 7)
        for i, row in enumerate(rows, 1):
            label = f'L{i} · 来源 {row["来源组"]} · 总表第 {row["总表序号"]} 条'
            self.assertEqual(page.count(label), 0 if i in (6, 7) else 1)
        self.assertEqual(page.count("L1 是完整线索表的第一条数据，表头不计"), 1)

    def test_plain_preview_explains_source_order_without_exporting_identifiers(self):
        doi = "10.1234/duplicate"
        page, rows = self.preview([pointer(30, "verify", doi=doi), pointer(31, "verify", doi=doi),
                                   pointer(30, "verify", run=2)])
        self.assertEqual([row["DOI"] for row in rows].count(doi), 2)
        self.assertNotIn(doi, page)
        self.assertIn("L1 是完整线索表的第一条数据，表头不计", page)
        self.assertIn("all_screened_records.json", page)
        self.assertIn("review_queue.csv", page)
        self.assertIn("DOI 或 PMID", page)
        self.assertIn("核对题名", page)
        self.assertIn("缺号、重号", page)
        self.assertIn("L3 · 来源 2 · 总表第 30 条", page)

    def test_no_instructions_or_links_without_leads(self):
        self.assertEqual(_reading([], {}), "")
