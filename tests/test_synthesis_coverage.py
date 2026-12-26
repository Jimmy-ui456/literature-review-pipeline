"""One publication can answer several questions and supply several reviewed claims."""
import csv
import tempfile
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path
from unittest.mock import patch

from litsearch.synthesis import prepare
from litsearch.synthesis_sources import load_catalog
from tests.synthesis_fixture import fixture, outline, read, save


class CoverageTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        network = patch("socket.socket.connect", side_effect=AssertionError("unexpected network"))
        network.start()
        self.addCleanup(network.stop)

    def report(self, plan, *runs):
        out = self.root / "report"
        prepare(out, runs=runs, outline_file=save(self.root / "plan.json", plan))
        with (out / "paper_usage.csv").open(encoding="utf-8-sig", newline="") as handle:
            papers = list(csv.DictReader(handle))
        svg = ET.parse(out / "coverage.svg").getroot()
        return out, papers, svg

    def test_one_paper_with_two_claims_and_two_sources_counts_once_per_question(self):
        first = fixture(self.root / "first")
        repeat = fixture(self.root / "repeat", reverse=True)
        second = fixture(self.root / "second", doi="10.1234/synthetic-two", title="Machine learning replication")
        ids = list(load_catalog([first]).claims)
        other = next(iter(load_catalog([second]).claims))
        plan = outline(*ids)
        plan["points"][0].update(claims=[*ids, other], min_papers=3)
        out, papers, svg = self.report(plan, first, repeat, second)
        self.assertEqual(len(papers), 2)
        self.assertEqual([row["涉及问题"] for row in papers], ["design results", "design"])
        self.assertEqual([row["不同论点数"] for row in papers], ["2", "1"])
        self.assertEqual([row["来源组"] for row in papers], ["1 2", "3"])
        self.assertEqual([row["问题数"] for row in papers], ["2", "1"])
        text = "".join(svg.itertext())
        self.assertIn("共 2 篇关联文献", text)
        self.assertIn("已有 2 篇，最少 3 篇，其中共用 1 篇", text)
        self.assertIn("已有 1 篇，最少 1 篇，其中共用 1 篇", text)
        self.assertEqual([p["papers"] for p in read(out / "synthesis_manifest.json")["points"]], [2, 1])
        html = (out / "index.html").read_text(encoding="utf8")
        self.assertIn('href="paper_usage.csv"', html)
        self.assertIn('<a href="#q-design">design</a>', html)
        self.assertIn('<a href="#q-results">results</a>', html)

    def test_exclusions_and_suggestions_never_become_associations(self):
        first = fixture(self.root / "first")
        exclusion = fixture(self.root / "excluded", approved=False)
        other = fixture(self.root / "unused", doi="10.1234/synthetic-other")
        plan = outline(*load_catalog([first]).claims)
        out, papers, svg = self.report(plan, first, exclusion, other)
        self.assertEqual(papers, [])
        self.assertIn("共 0 篇关联文献", "".join(svg.itertext()))
        summary = read(out / "synthesis_manifest.json")["summary"]
        self.assertEqual((summary["blocked_links"], summary["unused"], summary["exported_points"]), (2, 2, 0))
        self.assertNotIn("synthetic-other", (out / "coverage.svg").read_text(encoding="utf8"))

    def test_enough_papers_cannot_mask_an_unmet_doi_or_a_missing_claim(self):
        source = fixture(self.root / "first")
        plan = outline(*load_catalog([source]).claims)
        plan["points"][0].update(dois=["10.5555/still-missing"])
        plan["points"][1]["claims"].append("e" * 24)
        out, papers, svg = self.report(plan, source)
        self.assertEqual(len(papers), 1)
        self.assertEqual("".join(svg.itertext()).count("待补或修正"), 2)
        self.assertFalse((out / "manuscript.md").exists())

    def test_page_scale_reuse_and_safe_text_survive_a_page_boundary(self):
        source = fixture(self.root / "first")
        uid = next(iter(load_catalog([source]).claims))
        dangerous = '</title><script>alert(1)</script> & "引号"'
        plan = outline()
        plan.update(title=dangerous, points=[
            {"id": f"point{i}", "question": dangerous + "甲" * 400 + str(i), "section": "ML <A> & B",
             "claims": [uid] if i in (0, 12) else [], "min_papers": 20 if i == 12 else 1}
            for i in range(13)
        ])
        out, papers, _ = self.report(plan, source)
        self.assertEqual(papers[0]["涉及问题"], "point0 point12")
        self.assertEqual(len(list(out.glob("coverage*.svg"))), 2)
        for i, name in enumerate(("coverage.svg", "coverage-02.svg"), 1):
            svg = ET.parse(out / name).getroot()
            self.assertFalse(svg.findall(".//{*}script"))
            self.assertFalse(any("href" in key for node in svg.iter() for key in node.attrib))
            text = "".join(svg.itertext())
            self.assertIn(f"第 {i} / 2 页", text)
            self.assertIn("0 – 20 篇", text)
            self.assertIn("其中共用 1 篇", text)
            self.assertIn(dangerous, text)
            self.assertIn("…", text)
        html = (out / "index.html").read_text(encoding="utf8")
        self.assertNotIn("<script>alert(1)", html)
        self.assertIn('href="coverage-02.svg"', html)

    def test_wide_text_is_shortened_only_on_the_figure(self):
        plan = outline()
        plan["points"][0]["question"] = "m" * 100
        plan["points"][1]["question"] = "@" * 100
        out, _, svg = self.report(plan)
        visible = [node.text for node in svg.iter() if node.tag.endswith("}text")]
        self.assertIn("m" * 18 + "…", visible)
        self.assertIn("@" * 12 + "…", visible)
        self.assertIn("m" * 100, "".join(svg.itertext()))
        html = (out / "index.html").read_text(encoding="utf8")
        self.assertIn('href="#coverage-view"', html)
        self.assertIn('id="coverage-view"', html)
        self.assertIn('href="#q-design">' + "m" * 100, html)

    def test_planning_does_not_require_approval_and_does_not_create_a_manuscript(self):
        out, papers, svg = self.report(outline())
        self.assertEqual(papers, [])
        self.assertEqual("".join(svg.itertext()).count("0 / 1"), 2)
        self.assertFalse(list(out.glob("manuscript.*")))
