"""Publication notices guide review of the cited record. They cannot approve a sentence."""
from __future__ import annotations

import csv
import io
import tempfile
import unittest
from contextlib import redirect_stdout
from dataclasses import replace
from pathlib import Path

from litsearch import claim_links, cli
from litsearch.models import Record
from litsearch.source_notices import crossref_links
from litsearch.synthesis_sources import Catalog, Lead, load_catalog
from scripts.run_synthetic_demo import network_blocked
from tests.synthesis_fixture import fixture, save
from tests.test_claim_links import CLAIM, DOI

NOTICE = "10.1234/synthetic-notice"


class PublicationHintTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)

    def hint(self, catalog, entry=DOI, marker="[1]"):
        draft = self.root / "draft.txt"
        draft.write_text(f"{CLAIM} {marker}\nReferences\n[1] {entry}", encoding="utf8")
        report = claim_links.audit(draft, catalog)
        self.assertFalse(report["scientific_approval"] or report["claim_index"])
        self.assertEqual(report["status"], "needs_review")
        row, = claim_links._rows(report, catalog)
        self.assertFalse(row.get("claim_id"))
        return row["核对提示"]

    def screen(self, name, records):
        source = save(self.root / (name + ".json"), [r.to_dict() for r in records])
        out = self.root / name
        with network_blocked(), redirect_stdout(io.StringIO()):
            self.assertEqual(cli.main(["--keyword", "machine learning", "--from-json", str(source),
                                       "--skip-pdf-extraction", "--pdf-dir", str(self.root / "pdfs"),
                                       "--cache-dir", str(self.root / "cache"), "--out-dir", str(out)]), 0)
        return out

    def test_notice_identifier_and_article_identifier_have_separate_locations(self):
        article = Record("Machine learning validation example", doi=DOI, pmid="120")
        notice = Record("Machine learning editorial note", doi=NOTICE, pmid="122", source_notices=crossref_links({
            "DOI": NOTICE, "update-to": [{"DOI": DOI, "type": "retraction"}]}))
        single = self.screen("notice", [notice])
        pair = self.screen("pair", [article, notice])
        catalog = load_catalog([single, pair], reading_details=False)
        original = self.hint(catalog)
        self.assertIn("第 2 批有撤回相关标记", original)
        self.assertNotIn("第 1", original)
        self.assertNotIn(NOTICE, original)
        self.assertIn("核清前请勿引用", original)
        sender = self.hint(catalog, NOTICE)
        self.assertIn("第 1、2 批有出版更新线索", sender)
        self.assertNotIn("撤回相关标记", sender)
        self.assertNotIn(DOI, sender)
        self.assertNotIn("标为撤稿", original + sender)
        self.assertNotIn("review_queue.csv", self.hint(catalog, DOI + " PMID: 122"))
        self.assertNotIn("review_queue.csv", self.hint(load_catalog([single])))

    def test_low_relevance_label_can_be_found_even_when_the_record_was_not_retained(self):
        run = self.screen("low", [Record("WITHDRAWN: Synthetic signal", doi=DOI)])
        with (run / "review_queue.csv").open(encoding="utf-8-sig", newline="") as source:
            row, = csv.DictReader(source)
        self.assertEqual((row["DOI"], row["保留为候选"]), (DOI, "否"))
        hint = self.hint(load_catalog([run]))
        self.assertIn("第 1 批有撤回相关标记", hint)
        self.assertIn("review_queue.csv", hint)
        self.assertIn("整格匹配", hint)
        self.assertNotIn("已撤稿", hint)

    def test_each_status_uses_its_own_batches_and_requires_an_intact_reference(self):
        lead = Lead(1, 1, 1, "", "", DOI, "120", "publication_update", False)
        catalog = Catalog()
        catalog.leads = [lead, replace(lead, run=3, step="retracted"), replace(lead, run=2, step="retraction_label"),
                         replace(lead, run=10), lead, replace(lead, doi=DOI + "x", run=4),
                         replace(lead, pmid="1200", run=5), replace(lead, run=6, step="updates_unknown")]
        both = DOI + " PMID: 120"
        hint = self.hint(catalog, both)
        self.assertIn("第 1、10 批有出版更新线索", hint)
        self.assertIn("第 2 批有撤回相关标记", hint)
        self.assertIn("第 3 批的身份核验结果标为撤稿", hint)
        self.assertIn("同一行", hint)
        self.assertEqual(hint.count("review_queue.csv"), 1)
        self.assertNotIn("待核验记录", hint)
        self.assertIn("第 1、4、10 批", self.hint(catalog, "PMID: 120"))
        self.assertIn("第 1、5、10 批", self.hint(catalog))
        for entry, marker in ((both + "X", "[1]"), (both + "\n[2] " + NOTICE, "[1,2]"),
                              (both + "\n[1] " + both, "[1]"), (both, "[1] [PMID: 120]")):
            self.assertNotIn("review_queue.csv", self.hint(catalog, entry, marker))
        catalog.leads = [replace(lead, doi=""), replace(lead, pmid=""), replace(lead, step="updates_unknown")]
        self.assertNotIn("review_queue.csv", self.hint(catalog, both))

    def test_reminders_do_not_displace_existing_holds_or_follow_an_unrelated_citation(self):
        good = fixture(self.root / "good")
        hold = fixture(self.root / "hold", misstate_value=True)
        other = fixture(self.root / "other", doi="10.1234/other")
        signal = self.screen("label", [Record("WITHDRAWN: Machine learning experiment", doi=DOI)])
        for runs in ([hold, signal, good], [hold, signal, other]):
            hint = self.hint(load_catalog(runs, reading_details=False))
            self.assertIn("第 1 批", hint)
            self.assertIn("第 2 批有撤回相关标记", hint)
            self.assertLess(hint.index("review_claim_checks.csv"), hint.index("review_queue.csv"))
            self.assertEqual("审核批次来自候选文献" in hint, other in runs)
            self.assertIn(f"按正文所引 DOI「{DOI}」", hint)
            self.assertNotIn("10.1234/other", hint)
        unrelated = self.hint(load_catalog([good, signal]), "10.1234/uncited")
        self.assertNotIn("撤回相关标记", unrelated)
        self.assertNotIn("review_queue.csv", unrelated)
