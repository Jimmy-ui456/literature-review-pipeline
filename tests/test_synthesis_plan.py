"""Validate question requirements and shared search batches in isolation."""
import unittest

from litsearch import discovery
from litsearch.synthesis_plan import assign, normalize_outline, recovery_plans
from litsearch.synthesis_sources import Catalog
from tests.synthesis_fixture import outline


class OutlineTests(unittest.TestCase):
    def test_untrusted_outline_and_invalid_types(self):
        for changes in [{"id": "results"}, {"id": "../x"}, {"min_papers": True}, {"role": []},
                        {"claims": ["x"]}, {"claims": ["0"*24]*2}, {"pdf": 1}, {"terms": ["a*"]},
                        {"dois": ["no-doi"]}, {"approved": True}, {"question": "one\ntwo"}]:
            plan = outline()
            plan["points"][0].update(changes)
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                normalize_outline(plan)

    def test_multi_source_recovery_is_batched_with_unique_queries(self):
        value = outline()
        value["sources"] = ["crossref", "dblp"]
        value["points"][0]["terms"] = ["phrase " + str(i) for i in range(12)]
        value["points"][1]["terms"] = ["PHRASE 5", "phrase 12"]
        normalized = normalize_outline(value)
        plans = recovery_plans(assign(normalized, Catalog()), normalized["sources"])
        self.assertEqual([len(p["terms"]) for p in plans], [6, 6, 1])
        for row in plans:
            discovery.validate_plan(row["plan"])
        self.assertEqual(plans[0]["terms"]["phrase 5"], ["design", "results"])

    def test_doi_stays_with_a_relevant_topic_and_is_never_silently_dropped(self):
        value = outline()
        design, results = value["points"]
        design["terms"] = ["design " + str(i) for i in range(6)]
        results.update(terms=["independent evaluation"], dois=["10.1234/results"])
        spec = normalize_outline(value)
        items = assign(spec, Catalog())
        plans = recovery_plans(items, spec["sources"])
        self.assertFalse(plans[0]["dois"])
        self.assertEqual(plans[1]["dois"], {"10.1234/results": ["results"]})
        self.assertEqual(plans[1]["plan"]["seeds"], [{"doi": "10.1234/results"}])
        self.assertTrue(all(not item.deferred_dois for item in items))
        items[1].spec["terms"] = []
        plans = recovery_plans(items, spec["sources"])
        self.assertEqual(len(plans), 1)
        self.assertFalse(plans[0]["dois"])
        self.assertEqual(items[1].deferred_dois, ["10.1234/results"])

    def test_shared_doi_preserves_one_lookup_and_marks_questions_outside_its_search_terms(self):
        value = outline()
        left, right = value["points"]
        doi = "10.1234/shared"
        left.update(terms=[f"split {i}" for i in range(6)], dois=[doi])
        right.update(terms=["confidence interval"], dois=[doi])
        value["points"].append({"id": "empty", "section": "方法", "question": "如何验证？", "dois": [doi]})
        spec = normalize_outline(value)
        items = assign(spec, Catalog())
        plans = recovery_plans(items, spec["sources"])
        self.assertEqual([p["plan"]["seeds"] for p in plans], [[{"doi": doi}], []])
        self.assertEqual(plans[0]["dois"][doi], ["design", "results", "empty"])
        self.assertEqual(plans[0]["doi_review"], {doi: {"other_batch": ["results"], "no_terms": ["empty"]}})
        self.assertEqual(plans[1]["doi_review"], {})
        self.assertTrue(all(not item.deferred_dois for item in items))
        for p in plans:
            discovery.validate_plan(p["plan"])

    def test_shared_targets_once_with_all_owners_preserved_and_excess_listed(self):
        value = outline()
        design, results = value["points"]
        design["dois"] = ["10.1234/paper" + str(i) for i in range(100)]
        results["dois"] = ["10.1234/paper15", "10.1234/overflow"]
        spec = normalize_outline(value)
        items = assign(spec, Catalog())
        plans = recovery_plans(items, spec["sources"])
        self.assertEqual(plans[0]["dois"]["10.1234/paper15"], ["design", "results"])
        self.assertEqual(plans[0]["doi_review"], {})
        self.assertEqual(len(plans[0]["plan"]["seeds"]), 100)
        self.assertEqual(items[1].deferred_dois, ["10.1234/overflow"])
        discovery.validate_plan(plans[0]["plan"])
