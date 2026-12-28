"""Bound suggestions without changing explicit links or the DOI-first ordering."""
import unittest
from unittest.mock import patch

from litsearch import synthesis_plan as plan
from litsearch.synthesis_sources import Catalog, Claim


def uid(i):
    return f"{i:024x}"


def claims(count):
    catalog = Catalog()
    for i in reversed(range(count)):
        doi = f"10.5555/paper-{i // 2}"
        paper = dict(doi=doi, record_key=doi, title="Machine learning validation", role="primary")
        data = dict(text="Results for this cohort", kind="quantitative", evidence=[{"source_kind": "pdf_results"}])
        catalog.claims[uid(i)] = Claim(uid(i), paper, data, [1])
    return catalog


def outline(*specs):
    points = [dict(id=f"q{i}", question="验证结果如何？", section="验证", **spec)
              for i, spec in enumerate(specs)]
    return plan.normalize_outline(dict(schema_version=1, title="评估", points=points))


class SuggestionTests(unittest.TestCase):
    def test_common_hit_stops_after_twelve_eligible_unselected_claims_per_question(self):
        catalog = claims(160)
        value = outline(*(dict(terms=["validation"], claims=[uid(i)]) for i in range(16)))
        with patch.object(plan, "mismatch", wraps=plan.mismatch) as checks:
            items = plan.assign(value, catalog)
        for i, item in enumerate(items):
            self.assertEqual(item.suggestions, [uid(j) for j in range(13) if j != i][:12])
            self.assertEqual([c.uid for c in item.linked], [uid(i)])
            self.assertEqual(item.gaps, [])
        self.assertLessEqual(checks.call_count, 13 * len(items))

    def test_doi_first_then_literal_hits_deduplicated_by_claim_in_id_order(self):
        catalog = claims(52)
        catalog.claims[uid(51)].paper["title"] = "Other study"
        catalog.claims[uid(44)].paper["doi"] = "https://doi.org/10.5555/PAPER-22"
        terms = ["validation", "machine learning"]
        many = [f"10.5555/paper-{i}" for i in range(24, 17, -1)]
        few = ["10.5555/paper-25", "10.5555/paper-22", "10.5555/paper-24"]
        value = outline(dict(terms=terms, dois=many), dict(terms=terms, dois=few),
                        dict(terms=terms, dois=few, claims=[uid(44)]))
        full, mixed, linked = plan.assign(value, catalog)
        self.assertEqual(full.suggestions, [uid(i) for i in range(36, 48)])
        self.assertEqual(mixed.suggestions, [uid(i) for i in (44, 45, 48, 49, 50, 51, *range(6))])
        self.assertEqual(linked.suggestions, [uid(i) for i in (48, 49, 50, 51, *range(8))])
        self.assertEqual(linked.missing_dois, [few[0], few[2]])
        self.assertEqual([c.uid for c in linked.linked], [uid(44)])
        self.assertEqual((mixed.papers, mixed.missing_dois, mixed.linked), (0, few, []))

    def test_rejected_doi_hits_are_not_checked_again_as_keyword_hits(self):
        catalog = claims(40)
        for row in catalog.claims.values():
            row.paper["doi"] = "10.5555/shared"
        catalog.claims[uid(39)].paper["role"] = "background"
        value = outline(dict(dois=["10.5555/shared"], terms=["validation"], role="background"))
        with patch.object(plan, "mismatch", wraps=plan.mismatch) as checks:
            item, = plan.assign(value, catalog)
        self.assertEqual(item.suggestions, [uid(39)])
        self.assertLessEqual(checks.call_count, len(catalog.claims))

    def test_ineligible_prefix_can_exhaust_all_hits_or_leave_late_suggestions(self):
        catalog = claims(170)
        spec = dict(terms=["machine learning", "validation"], role="primary", pdf=True, quantitative=True,
                    dois=["10.5555/paper-50", "10.5555/paper-78"],
                    claims=[uid(i) for i in (0, 1, 2, 3, 156, 800)])
        for i in range(156):
            row = catalog.claims[uid(i)]
            if i % 4 == 0:
                row.caution = "待核对"
            elif i % 4 == 1:
                row.paper["role"] = "method"
            elif i % 4 == 2:
                row.data["evidence"] = [{"source_kind": "abstract"}]
            else:
                row.data["kind"] = "qualitative"
        item, none = plan.assign(outline(spec, dict(terms=spec["terms"], role="background")), catalog)
        self.assertEqual(item.suggestions, [uid(i) for i in range(157, 169)])
        self.assertEqual(list(item.rejected), [uid(i) for i in (0, 1, 2, 3, 800)])
        self.assertEqual(item.missing_dois, ["10.5555/paper-50"])
        self.assertEqual([c.uid for c in item.linked], [uid(156)])
        self.assertEqual(none.suggestions, [])
        self.assertEqual(none.papers, 0)
