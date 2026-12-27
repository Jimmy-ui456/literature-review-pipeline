"""A large outline must produce exactly the ordinary literal matches, in input order."""
from __future__ import annotations

import unittest
from unittest.mock import patch

from litsearch import core
from litsearch.synthesis_plan import assign, find_leads, normalize_outline
from litsearch.synthesis_sources import Catalog, Claim, Lead


class LargeOutlineTests(unittest.TestCase):
    def test_index_preserves_unicode_boundaries_markup_and_duplicate_positions(self):
        terms = ("ml", "i", "城市", "城市模型", "abc", "ab", "model-validation", "A B", "f1", "ML",
                 "外部", "模型", "model validation", "İ", "δ", "㎏", "ml", "-", "na+", "x  y", "c++")
        index = core.KeywordIndex(terms)
        for fields in [
            (), ("", ""), ("ML模型，城市模型外部", "abc and AB"), ("model", "validation"),
            ("model ‑ validation", "城市数据"), ("<i>model</i> validation", "testing x   y"),
            ("A–B", "iml ML⁺ ml4"), ("ｍｌ", "δ Ｆ１"), ("i ı İ", "C++ NA+"),
            ("a kg", "iML"), ("a b", "x-y"), ("ml", "ML"), ("-", ""),
        ]:
            with self.subTest(fields=fields):
                self.assertEqual(index.hits(*fields), core.keyword_hits(terms, *fields))

    def test_sparse_short_phrases_do_not_require_extra_full_text_passes(self):
        short = ("a", "AI", "i", "δ", "城市", "模型", "i", "a b", "-", "c++")
        terms = short + tuple(f"{i:04d} method" for i in range(80))
        index = core.KeywordIndex(terms)
        fields = [("a-b AI模型 — İ", "0079 method C++"), ("城市", "δ"), ("a", "b"),
                  ("０000 method", "i ‐ AI"), ("i", "0078 method")]
        for pair in fields:
            self.assertEqual(index.hits(*pair), core.keyword_hits(terms, *pair))
        self.assertEqual(index.widths, {4})

    def test_medium_outline_indexes_distinct_lookups_without_counting_repeated_leads(self):
        points = [dict(id=f"p{i}", section="验证", question="哪些方法？",
                       terms=[f"model {i:02d} test {j:02d}" for j in range(100)]) for i in range(21)]
        outline = normalize_outline(dict(schema_version=1, title="验证", points=points))
        for distinct in (3, 40):
            leads = [Lead(1, i+1, i+1, f"study {i % distinct}", "model 20 test 99", "", "", "verify", False)
                     for i in range(80)]
            catalog = Catalog(leads=leads)
            with self.subTest(distinct=distinct), patch.object(
                    core.KeywordIndex, "_build", autospec=True, side_effect=core.KeywordIndex._build) as build:
                items = assign(outline, catalog)
                entries = find_leads(items, catalog)
                self.assertEqual(len(entries), len(leads))
                self.assertEqual({e["涉及问题"] for e in entries}, {"p20"})
                self.assertEqual(sum(items[-1].next_steps.values()), len(leads))
                self.assertEqual(build.call_count, int(distinct == 40))

    def test_large_term_list_reuses_preparation_without_joining_fields(self):
        terms = tuple(f"validation protocol {i:05d}" for i in range(4100))
        rows = [("model " + terms[i], terms[4099-i]) for i in range(9)]
        rows.extend([("validation protocol", "00102"), ("no literal occurrence", "unrelated")])
        expected = [core.keyword_hits(terms, *row) for row in rows]
        with patch.object(core, "_required_phrase", wraps=core._required_phrase) as prepare:
            index = core.KeywordIndex(terms)
            self.assertEqual([index.hits(*row) for row in rows], expected)
            self.assertEqual(prepare.call_count, len(terms))
        self.assertEqual(expected[0], [terms[0], terms[-1]])
        self.assertEqual(expected[-2:], [[], []])

    def test_many_hits_do_not_prepare_the_accepted_phrases_a_second_time(self):
        terms = tuple(f"trial {i:04d}" for i in range(4100))
        field = " / ".join(terms[:20])
        with patch.object(core, "_required_phrase", wraps=core._required_phrase) as prepare:
            index = core.KeywordIndex(terms)
            for _ in range(5):
                self.assertEqual(index.hits(field), list(terms[:20]))
            self.assertEqual(prepare.call_count, len(terms))

    def test_many_repeated_leads_do_not_pay_to_build_an_unused_index(self):
        points = [dict(id=f"p{i}", section="验证", question="哪项研究？",
                       terms=[f"model {i:02d} test {j:02d}" for j in range(100)]) for i in range(41)]
        outline = normalize_outline(dict(schema_version=1, title="方法", points=points))
        leads = [Lead(i, 1, 1, "model 00 test 01", "", "", "", "verify", False) for i in range(1, 20)]
        catalog = Catalog(leads=leads)
        with patch.object(core.KeywordIndex, "_build", side_effect=AssertionError("unnecessary index")):
            entries = find_leads(assign(outline, catalog), catalog)
        self.assertEqual(len(entries), len(leads))
        self.assertEqual({e["涉及问题"] for e in entries}, {"p0"})

    def test_large_outline_does_not_promote_leads_or_change_claim_priority(self):
        points = [dict(id=f"p{i}", section="验证", question="哪项研究？",
                       terms=[f"test {i:02d} protocol {j:02d}" for j in range(100)]) for i in range(41)]
        terms = [point["terms"][0] for point in points]
        points[1]["dois"] = ["10.1234/required"]
        outline = normalize_outline(dict(schema_version=1, title="方法", points=points))
        leads = [Lead(1, i+1, i+1, terms[i], terms[40-i], "10.1234/required" if i == 0 else "",
                      "", "verify", False) for i in range(10)]
        claims = {str(i): Claim(str(i), {"doi": "", "title": terms[i], "role": "primary"},
                                 {"text": "Example", "evidence": [], "kind": "qualitative"}, [1])
                  for i in range(10)}
        catalog = Catalog(leads=leads, claims=claims)
        with patch("litsearch.synthesis_plan.keyword_hits", side_effect=AssertionError("repeated full scan")):
            assignments = assign(outline, catalog)
            entries = find_leads(assignments, catalog)
        self.assertEqual(assignments[0].suggestions, ["0"])
        self.assertTrue(all(item.gaps and item.papers == 0 for item in assignments))
        self.assertEqual(entries[0]["涉及问题"], "p0 p1 p40")
        self.assertEqual(entries[0]["指定 DOI 的问题"], "p1")
        self.assertEqual(entries[0]["命中词"], terms[0] + "、" + terms[40])
        self.assertEqual(len(entries), 10)
        self.assertEqual(sum(sum(q.next_steps.values()) for q in assignments), 21)
