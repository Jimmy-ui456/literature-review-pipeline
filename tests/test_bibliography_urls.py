"""A URL mentioning a DOI as a parameter is not evidence of a citation."""
import importlib.util
import json
import unittest

from litsearch.claim_links import _identifiers
from litsearch.engineering import audit_report, digest
from tests import test_engineering as engineering


DOI = "10.1000/test"
MENTIONS = (
    "https://example.org/?related=" + DOI,
    "https://example.org/index#" + DOI,
    "HTTPS://example.org/?next=https://doi.org/" + DOI,
    "https://10.1000/test",
)
SOURCES = (
    DOI,
    "https://example.org/article/" + DOI + "?page=1",
    "https://example.org/" + DOI + "#results",
    "https://doi.org/10.1000%2FTEST?view=full",
    "https://example.org/" + DOI + "?related=10.1000/other",
)


class BibliographyUrlTests(unittest.TestCase):
    def test_draft_ignores_query_fragment_and_host_but_keeps_neighbor_ids(self):
        for url in MENTIONS:
            with self.subTest(url=url):
                entry = url + " PMID: 2345. DOI: 10.1000/other."
                self.assertEqual(_identifiers(entry, {DOI}).identifiers, {"pmid:2345", "doi:10.1000/other"})
        for url in SOURCES:
            with self.subTest(url=url):
                self.assertEqual(_identifiers(url, {DOI}).identifiers, {"doi:" + DOI})

    def test_names_and_resolver_paths_keep_distinct_suffixes(self):
        for suffix in ("#part", "?extra", "%23part", "(two)", "<24::aid-ref>"):
            name = DOI + suffix
            with self.subTest(name=name):
                self.assertEqual(_identifiers(name, {DOI, name}).identifiers, {"doi:" + name})
        link = "https://doi.org/" + DOI + "%2523part?related=10.1000/other"
        self.assertEqual(_identifiers(link, {DOI, DOI + "#part"}).identifiers, {"doi:" + DOI + "%23part"})

    def audit(self, entry, extra_url=None):
        fixture = engineering.EngineeringAuditTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        fixture.source["doi"] = DOI
        if extra_url:
            fixture.source["urls"].append(extra_url)
        fixture.write_catalog()
        fixture.doc.write_text(fixture.paragraph + "\nReferences\n[1] Nanomaterials. " + entry, encoding="utf8")
        report = audit_report(fixture.doc, fixture.catalog, fixture.protocol, fixture.ledger())
        self.assertFalse(report["scientific_approval"])
        return report["references"][0]["source_ids"], report["quantity_checks"][0]["status"]

    def test_engineering_uses_the_cited_path_for_quantity_support(self):
        for url in MENTIONS + ("https://example.org/10.1000/other?related=" + DOI,):
            with self.subTest(url=url):
                self.assertEqual(self.audit(url), ([], "needs_review"))
        for url in SOURCES:
            with self.subTest(url=url):
                self.assertEqual(self.audit(url), (["s1"], "mechanical_checks_complete"))

    def test_explicit_catalog_url_preserves_query_and_version(self):
        url = "https://example.org/view?version=1&related=" + DOI
        self.assertEqual(self.audit(url, url), (["s1"], "mechanical_checks_complete"))
        self.assertEqual(self.audit(url.replace("version=1", "version=2"), url), ([], "needs_review"))

    def test_publisher_path_cannot_override_conflicting_identifiers_in_the_same_entry(self):
        link = "https://example.org/article/" + DOI + "?page=1"
        other = "10.1000/other"
        fixture = engineering.EngineeringAuditTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        fixture.source["doi"] = DOI
        for entry, name, url in (
                (link, other, link),
                (link, "", link),
                (link + " DOI: " + other, other, "https://example.org/another"),
                (link + " DOI: 10.1000/unlisted", other, "https://example.org/another")):
            with self.subTest(entry=entry, name=name, url=url):
                second = dict(fixture.source, id="s2", doi=name, urls=[url])
                fixture.catalog.write_text(json.dumps(dict(schema_version=1, sources=[fixture.source, second])),
                                           encoding="utf8")
                fixture.doc.write_text(fixture.paragraph + "\nReferences\n[1] Nanomaterials. " + entry, encoding="utf8")
                report = audit_report(fixture.doc, fixture.catalog, fixture.protocol, fixture.ledger())
                self.assertEqual(report["quantity_checks"][0]["status"], "needs_review")
                self.assertEqual(report["references"][0]["source_ids"], [])
                self.assertIn("reference_1:conflicting_source_identifiers", report["hard_issues"])
        self.assertEqual(self.audit(link + " DOI: " + DOI, link), (["s1"], "mechanical_checks_complete"))

    @unittest.skipUnless(importlib.util.find_spec("lxml"), "optional citations dependencies not installed")
    def test_word_verifies_the_bibliography_path_without_editing_the_file(self):
        from tests.extensions import test_citation_adversarial as word

        fixture = word.CitationAdversarialTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        fixture.converted()
        for url in MENTIONS + SOURCES:
            with self.subTest(url=url):
                fixture.set_bibliography("[1] Synthetic. " + url)
                before = digest(fixture.output)
                self.assertEqual(word.verify(fixture.output)["numeric_correspondence_verified"], url in SOURCES)
                self.assertEqual(digest(fixture.output), before)
        fixture.set_bibliography("[1] Synthetic. https://example.org/10.1000/other?related=" + DOI)
        self.assertIn("bibliography_doi_mismatch:1", word.verify(fixture.output)["errors"])
