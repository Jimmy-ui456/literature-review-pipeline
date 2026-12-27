"""Reversible cross-run navigation never changes the approval queue or the outline."""
from __future__ import annotations

import csv
import hashlib
import tempfile
import unittest
from dataclasses import replace
from itertools import permutations
from pathlib import Path
from unittest.mock import patch

from litsearch.library_actions import screen
from litsearch.models import IDENTIFIER_CONFLICT, Record
from litsearch.synthesis import prepare
from litsearch.synthesis_plan import LEAD_GROUPS, assign, find_leads, normalize_outline
from litsearch.synthesis_repeats import _groups, write_check_index
from litsearch.synthesis_report import _reading
from litsearch.synthesis_sources import Catalog, Claim, Lead, _copy_key, load_catalog
from tests.synthesis_fixture import outline, read, save

DOI = "10.1234/synthetic-checks"
BOOK = Record(title="Machine learning", doi=DOI, pmid="1234567", authors=["Lee"])


def pointer(run: int, book: Record = BOOK, *, n=2, signature=b"a" * 32, step="verify") -> Lead:
    return Lead(run, n, n - 1, book.title, book.abstract, book.doi, book.pmid, step, False,
                copy_key=_copy_key(book, signature))


def example(*rows: Lead, target=True):
    topic = {"topic_hash": "1" * 64}
    catalog = Catalog(leads=list(rows), runs=[topic.copy() for _ in range(max(r.run for r in rows))])
    spec = outline()
    if target:
        spec["points"][1]["dois"] = [DOI]
    return catalog, find_leads(assign(normalize_outline(spec), catalog), catalog)


def table(path: Path):
    with path.open(encoding="utf-8-sig", newline="") as stream:
        return list(csv.DictReader(stream))


def reading(catalog, leads, **summary):
    counts = {key: sum(row["复核分组"] == label for row in leads) for key, label in LEAD_GROUPS.items()}
    info = {"lead_groups": counts, "lead_matches": sum(len(r["涉及问题"].split()) for r in leads), **summary}
    return _reading(leads, info, catalog)


class RepeatTests(unittest.TestCase):
    def test_two_real_offline_screenings_keep_every_row_and_every_gap(self):
        with tempfile.TemporaryDirectory() as tmp, patch("socket.socket.connect", side_effect=AssertionError):
            root = Path(tmp)
            source = root / "library.ris"
            source.write_text("TY  - JOUR\nTI  - Machine learning validation\n"
                              f"DO  - {DOI}\nAU  - Lee\nPY  - 2024\nER  - \n", encoding="utf-8")
            runs = tuple(screen((str(source),), "machine learning", str(root), keyword_hints=True).report.parent
                         for _ in range(2))
            inputs = {p: hashlib.sha256(p.read_bytes()).digest() for run in runs for p in run.iterdir() if p.is_file()}
            first, multi, later = root / "one", root / "both", root / "next"
            prepare(first, runs=runs[:1], outline_file=save(root / "plan.json", outline()))
            self.assertFalse((first / "reading_checks.csv").exists())
            self.assertNotIn("reading_checks.csv", (first / "index.html").read_text(encoding="utf-8"))
            result = prepare(multi, runs=runs, previous=first)
            self.assertEqual((result["lead_rows"], result["lead_matches"], result["check_rows"]), (2, 4, 1))
            self.assertEqual((result["repeat_groups"], result["repeat_rows"]), (1, 1))
            self.assertEqual((result["gaps"], result["claims"], result["exported_points"]), (2, 0, 0))
            self.assertEqual(result["network_requests"], 0)
            self.assertEqual(read(multi / "synthesis_manifest.json")["summary"], result)
            full = table(multi / "reading_leads.csv")
            self.assertEqual([row["来源组"] for row in full], ["1", "2"])
            check, = table(multi / "reading_checks.csv")
            self.assertEqual(check["线索表记录序号"], "L1 L2")
            self.assertEqual(check["来源位置"], "组 1，总表 1，候选 1 / 组 2，总表 1，候选 1")
            self.assertEqual(check["涉及问题"], "design results")
            self.assertIn('href="reading_checks.csv"', (multi / "index.html").read_text(encoding="utf-8"))
            prepare(later, runs=runs[:1], previous=multi)
            self.assertFalse((later / "reading_checks.csv").exists())
            for path, expected in inputs.items():
                self.assertEqual(hashlib.sha256(path.read_bytes()).digest(), expected)
            (runs[1] / "all_screened_records.json").write_bytes(b"[]")
            with self.assertRaises(ValueError):
                load_catalog(list(runs))

    def test_nonadjacent_rows_and_extra_reading_columns_are_reversible(self):
        single = replace(BOOK, doi="10.1234/other", pmid="", title="=Machine learning, other")
        catalog, leads = example(pointer(1), pointer(1, single, n=3, signature=b"b" * 32), pointer(2, n=5),
                                 target=False)
        for row in leads:
            row["本地阅读"] = "未读取"
        before = [row.copy() for row in leads]
        with tempfile.TemporaryDirectory() as tmp:
            result = write_check_index(Path(tmp), catalog, leads)
            self.assertEqual(result, {"check_rows": 2, "repeat_groups": 1, "repeat_rows": 1})
            first, second = table(Path(tmp) / "reading_checks.csv")
        self.assertEqual(leads, before)
        self.assertEqual([first["线索表记录序号"], second["线索表记录序号"]], ["L1 L3", "L2"])
        self.assertEqual(first["来源位置"], "组 1，总表 2，候选 1 / 组 2，总表 5，候选 4")
        self.assertEqual(first["本地阅读"], "未读取")
        self.assertEqual(second["题名"], "'=Machine learning, other")

    def test_same_identifier_is_insufficient(self):
        catalog, leads = example(pointer(1), pointer(2))
        self.assertEqual(_groups(catalog, leads), {0: [0, 1]})
        for name in ("涉及问题", "指定 DOI 的问题", "原复核清单操作", "按问题核对", "本地阅读", "复核分组"):
            with self.subTest(name=name):
                self.assertFalse(_groups(catalog, [leads[0], {**leads[1], name: "另查"}]))
        catalog.runs[1]["topic_hash"] = "2" * 64
        self.assertFalse(_groups(catalog, leads))
        for other in (pointer(1, n=3), pointer(2, signature=b"b" * 32), replace(pointer(2), copy_key=None)):
            self.assertFalse(_groups(*example(pointer(1), other)))
        too_many = [pointer(i) for i in range(1, 202)]
        self.assertFalse(_groups(*example(*too_many)))
        self.assertFalse(_groups(*example(pointer(1), pointer(1, n=3), pointer(2))))

    def test_third_record_can_veto_even_when_it_does_not_match_a_question(self):
        for step in ("excluded", "retracted", "publication_update", "review_pdf", "screened_out", "missing_id"):
            with self.subTest(step=step):
                other = replace(pointer(3, step=step), title="Other", doi="")
                catalog, leads = example(pointer(1), pointer(2), other)
                self.assertEqual(len(leads), 2)
                self.assertFalse(_groups(catalog, leads))
        catalog, leads = example(pointer(1), pointer(2))
        catalog.claims["id"] = Claim("id", {"doi": DOI, "pmid": ""}, {}, [3])
        self.assertFalse(_groups(catalog, leads))
        self.assertFalse(_groups(*example(pointer(1), pointer(2), replace(pointer(3), caution="警告"))))

    def test_ambiguous_doi_pmid_chains_in_all_input_orders(self):
        bridge = replace(BOOK, pmid="9999999")
        last = replace(bridge, doi="10.1234/different")
        for books in permutations([BOOK, bridge, last]):
            rows = [pointer(2 * i + j, book, signature=bytes([i]) * 32)
                    for i, book in enumerate(books) for j in (1, 2)]
            self.assertFalse(_groups(*example(*rows)))

    def test_third_copy_with_changed_metadata_even_under_same_canonical_record(self):
        same = replace(BOOK, identity_checks=[{"status": "matched", "source": "crossref",
                                               "remote_authors": ["Lee"], "remote_journal": "Science"}])
        for attr, value in (("authors", ["Smith"]), ("abstract", "Other"), ("journal", "Other"),
                            ("title", "Changed"), ("verified_abstract", "Changed"), ("year", "2020")):
            with self.subTest(attr=attr):
                third = pointer(3, replace(same, **{attr: value}), signature=b"b" * 32)
                self.assertFalse(_groups(*example(pointer(1, same), pointer(2, same), third)))

    def test_report_locates_same_looking_rows_with_different_saved_references(self):
        different = replace(BOOK, doi="10.1234/else", pmid="")
        for field, value in (("authors", ["Other"]), ("abstract", "Private changes"),
                             ("verified_abstract", "Private changes"), ("pmcid", "PMC1234567")):
            with self.subTest(field=field):
                last = pointer(3, replace(BOOK, **{field: value}), n=25, signature=b"c" * 32)
                catalog, leads = example(pointer(2), last, pointer(1, different, n=7), pointer(1), target=False)
                self.assertEqual(len(leads), 4)
                original = [row.copy() for row in leads]
                self.assertFalse(_groups(catalog, leads))
                page = reading(catalog, leads)
                self.assertIn("跨批对照 · 1 组", page)
                self.assertIn("L1 与 L4", page)
                self.assertIn("同组另见 L3", page)
                self.assertIn('href="reading_leads.csv"', page)
                self.assertNotIn("reading_checks.csv", page)
                self.assertNotIn("Private changes", page)
                self.assertNotIn("PMC1234567", page)
                self.assertEqual(original, leads)

    def test_report_does_not_infer_differences_from_a_doi_or_a_changed_log(self):
        other = pointer(2, replace(BOOK, authors=["Other"]), signature=b"b" * 32)
        for row in (pointer(2, signature=b"d" * 32), replace(other, title="Changed"),
                    replace(other, pmid="7654321"), replace(other, doi="10.1234/other"),
                    replace(other, run=1, number=7),
                    replace(other, step="review_pdf"), replace(other, candidate=None),
                    replace(other, copy_key=None), replace(other, caution="警告")):
            self.assertNotIn("跨批对照", reading(*example(pointer(1), row)))
        catalog, leads = example(pointer(1), other)
        for field in ("涉及问题", "指定 DOI 的问题", "原复核清单操作", "按问题核对", "本地阅读"):
            self.assertNotIn("跨批对照", reading(catalog, [leads[0], {**leads[1], field: "另查"}]))
        catalog.runs[1]["topic_hash"] = "2" * 64
        self.assertNotIn("跨批对照", reading(catalog, leads))

    def test_report_respects_other_batches_even_outside_the_reading_list(self):
        other = pointer(2, replace(BOOK, year="2023"), signature=b"b" * 32)
        for warning in ("excluded", "retracted", "publication_update", "metadata_conflict"):
            hold = replace(pointer(3, step=warning), title="Unrelated", doi="")
            for rows in permutations([pointer(1), other, hold]):
                catalog, leads = example(*rows)
                self.assertEqual(len(leads), 2)
                self.assertNotIn("跨批对照", reading(catalog, leads))
        catalog, leads = example(pointer(1), other)
        catalog.claims["id"] = Claim("id", {"doi": DOI, "pmid": ""}, {}, [3])
        self.assertNotIn("跨批对照", reading(catalog, leads))

    def test_report_keeps_the_differing_pair_in_a_bounded_preview(self):
        many = [pointer(i) for i in range(1, 31)]
        last = pointer(31, replace(BOOK, journal="Other"), signature=b"b" * 32)
        page = reading(*example(*many, last))
        self.assertIn("L1 与 L31", page)
        self.assertIn("L15，还有 15 条未列出", page)
        self.assertNotIn("L16", page)
        self.assertEqual(page.count("表头不计"), 1)

    def test_many_comparisons_preserve_the_exact_index_and_label_the_preview(self):
        batch = []
        for i in range(34):
            book = replace(BOOK, doi=f"10.1234/study-{i}", pmid="")
            changed = replace(book, year="2025") if i < 33 else book
            batch.extend([pointer(1, book, n=i+2), pointer(2, changed, n=i+2)])
        catalog, leads = example(*batch, target=False)
        with tempfile.TemporaryDirectory() as directory:
            stats = write_check_index(Path(directory), catalog, leads)
            checks = table(Path(directory) / "reading_checks.csv")
        self.assertEqual(stats, {"check_rows": 67, "repeat_groups": 1, "repeat_rows": 1})
        self.assertEqual(checks[33]["线索表记录序号"], "L34 L68")
        page = reading(catalog, leads, **stats)
        self.assertIn("跨批对照 · 33 组", page)
        self.assertIn("这里只列出前 32 组", page)
        self.assertIn("L32 与 L66", page)
        self.assertNotIn("L33 与 L67", page)
        self.assertEqual(page.count("表头不计"), 1)

    def test_flagged_or_unidentified_rows_are_never_copies(self):
        for values in (dict(doi="", pmid=""), dict(doi="invalid"), dict(pmid="0"), dict(source_notices=[{}]),
                       dict(processing_warnings=[IDENTIFIER_CONFLICT]), dict(processing_warnings=["warning"]),
                       dict(review_status="approved"), dict(identity_status="verified")):
            with self.subTest(fields=values):
                self.assertIsNone(_copy_key(replace(BOOK, **values), b"a" * 32))
