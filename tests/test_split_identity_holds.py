"""Offline replays for possible duplicate papers with complementary identifiers."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from litsearch import claim_links, synthesis
from litsearch.engineering import digest
from litsearch.synthesis_sources import _SourceChecks, load_catalog
from tests.synthesis_fixture import Record, fixture, outline, read, save
from tests.test_claim_links import CLAIM, DOI

PMID = "12345678"
OTHER = "10.1234/separate"


class SplitIdentityHoldTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        temp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(temp.cleanup)
        cls.root = Path(temp.name)
        offline = patch("socket.socket.connect", side_effect=AssertionError("unexpected network"))
        offline.start()
        cls.addClassCleanup(offline.stop)
        cls.doi_hold = fixture(cls.root / "held-doi", misstate_value=True)
        cls.pmid_ok = cls.paper("approved-pmid", doi="", pmid=PMID)
        cls.other = fixture(cls.root / "separate", doi=OTHER, title="Independent machine learning benchmark")

    @classmethod
    def paper(cls, name, *, held=False, **changes):
        def record(**values):
            if values["doi"] == DOI:
                values.update(changes)
            return Record(**values)

        with patch("tests.synthesis_fixture.Record", side_effect=record):
            return fixture(cls.root / name, misstate_value=held)

    def test_possible_copy_and_unrelated_paper_through_actual_writing_and_audit(self):
        sources = [self.doi_hold, self.pmid_ok, self.other]
        before = {f: digest(f) for src in sources for f in src.parent.rglob("*") if f.is_file()}
        first, second = [read(src / "review_ready.json")[0] for src in sources[1:]]
        plan = save(self.root / "outline.json", outline(first["claims"][0]["claim_id"],
                                                        second["claims"][1]["claim_id"]))
        draft = self.root / "draft.md"
        draft.write_text(f"{CLAIM} [1]\n{CLAIM} [2]\nReferences\n[1] PMID: {PMID}\n[2] {OTHER}", encoding="utf8")
        for index, runs in enumerate((sources, list(reversed(sources)))):
            catalog = load_catalog(runs)
            held = [c for c in catalog.claims.values() if c.paper["pmid"] == PMID]
            self.assertEqual(len(held), 2)
            for c in held:
                self.assertIn("可能是同一篇", c.caution)
                self.assertFalse(c.paper["doi"])
            target = self.root / f"draft-{index}"
            summary = synthesis.prepare(target, runs=tuple(runs), outline_file=plan)
            self.assertEqual((summary["cited_papers"], summary["network_requests"]), (1, 0))
            for name in ("manuscript.md", "cited.bib"):
                content = (target / name).read_text(encoding="utf8")
                self.assertIn(OTHER, content)
                self.assertNotIn(PMID, content)
                self.assertNotIn(DOI, content)
            self.assertIn("可能是同一篇", (target / "claims.csv").read_text(encoding="utf-8-sig"))
            for name in ("draft.txt", "comparison.csv"):
                self.assertNotIn(first["claims"][0]["claim_id"], (target / name).read_text(encoding="utf-8-sig"))
            report = claim_links.audit(draft, catalog)
            suspect, independent = report["sentences"]
            self.assertIn("withheld_source", suspect["issues"])
            self.assertFalse(suspect["claim_ids"])
            self.assertEqual(independent["status"], "matched")
        self.assertTrue(all(digest(f) == original for f, original in before.items()))

    def test_reverse_identifiers_and_recovery_from_corrected_review(self):
        pmid_hold = self.paper("held-pmid", held=True, doi="", pmid=PMID)
        doi_ok = self.paper("approved-doi")
        for sources in ([pmid_hold, doi_ok], [doi_ok, pmid_hold]):
            catalog = load_catalog(sources)
            self.assertEqual(len(catalog.claims), 2)
            self.assertTrue(all(c.caution for c in catalog.claims.values()))
        recovered = load_catalog([self.pmid_ok, doi_ok])
        self.assertEqual(len(recovered.claims), 4)
        self.assertFalse(any(c.caution for c in recovered.claims.values()))
        self.assertFalse(any(c.caution for c in load_catalog([doi_ok]).claims.values()))

    def test_all_four_nonempty_fields_and_opposite_identifiers_are_required(self):
        changes = [
            {"title": "Machine learning validation example, revised"},
            {"year": "2024"}, {"authors": ["Example, B."]},
            {"abstract": "Machine learning validation used a different test set. "
                         "The synthetic test achieved an accuracy of 82.1% on the test set."},
            {"doi": OTHER, "pmid": ""}, {"authors": []}, {"year": ""},
        ]
        for i, change in enumerate(changes):
            with self.subTest(change=change):
                peer = self.paper(f"different-{i}", **{"doi": "", "pmid": PMID, **change})
                catalog = load_catalog([self.doi_hold, peer])
                self.assertEqual(len(catalog.claims), 2)
                self.assertFalse(any(c.caution for c in catalog.claims.values()))

    def test_verified_links_override_similarity_in_either_direction(self):
        for i, (doi, pmid, expected) in enumerate((
                (DOI, PMID, True), (DOI, "87654321", False), ("10.1234/different", PMID, False))):
            with self.subTest(doi=doi, pmid=pmid):
                def mapping(**values):
                    if values["doi"] != OTHER:
                        values.update(doi=doi, pmid=pmid)
                    return Record(**values)

                with patch("tests.synthesis_fixture.Record", side_effect=mapping):
                    proof = fixture(self.root / f"proof-{i}", title="Independent machine learning benchmark", doi=OTHER)
                for runs in ([proof, self.pmid_ok, self.doi_hold], [self.doi_hold, self.pmid_ok, proof]):
                    catalog = load_catalog(runs)
                    matched = [c for c in catalog.claims.values() if c.paper["pmid"] == PMID]
                    self.assertEqual(len(matched), 2)
                    for claim in matched:
                        self.assertEqual(bool(claim.caution), expected)
                        self.assertNotIn("可能是同一篇", claim.caution)

    def test_different_versions_of_one_identifier_keep_their_original_warning(self):
        revision = self.paper("changed-version", doi="", pmid=PMID, year="2024")
        catalog = load_catalog([self.doi_hold, self.pmid_ok, revision])
        self.assertTrue(catalog.claims)
        self.assertTrue(all("不同书目版本" in row.caution for row in catalog.claims.values()))

    def test_incomplete_metadata_and_unverified_abstract_never_establish_a_copy(self):
        base = dict(title="Example", year="2025", authors=["A", "B"], abstract="Same text",
                    verified_abstract="Same text", identity_status="verified")

        def check(change, peer_change, run=2):
            checks = _SourceChecks()
            held = Record(doi=DOI, review_status="blocked_quantity", **{**base, **change})
            peer = Record(pmid=PMID, review_status="approved", **{**base, **peer_change})
            checks.observe(held, "recheck_quantity", run=1)
            checks.observe(peer, "approved", run=run)
            self.assertEqual(checks.aliases, {})
            self.assertEqual(checks.blocked, {"doi:" + DOI})
            return checks.possible_quantity_copies()

        self.assertEqual(check({}, {}), {"pmid:" + PMID})
        self.assertFalse(check({}, {}, run=1))
        self.assertFalse(check({}, {"authors": ["B", "A"]}))
        self.assertFalse(check({"identity_status": "unverified"}, {}))
        for change in ({"authors": []}, {"authors": ["A", " "]}, {"title": " "},
                       {"year": ""}, {"verified_abstract": ""}):
            self.assertFalse(check(change, change))
