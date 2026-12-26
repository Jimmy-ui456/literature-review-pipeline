"""A report must resolve every matching catalog row once in the original order."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from litsearch import engineering


def source(uid, name, *urls, journal=""):
    return dict(id=uid, citation="Synthetic ML validation", doi=name, urls=list(urls), journal=journal,
                kind="research", access_level="full_text", audit_note="Offline test only")


class ReferenceIndexTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.document = Path(folder.name) / "draft.md"
        self.catalog = Path(folder.name) / "catalog.json"
        self.protocol = engineering.load_protocol("wet_etch")

    def audit(self, sources, entries):
        self.catalog.write_text(json.dumps(dict(schema_version=1, sources=sources)), encoding="utf8")
        refs = [f"[{i}] Synthetic paper. {entry}" for i, entry in enumerate(entries, 1)]
        markers = "".join(f"[{i}]" for i in range(1, len(entries) + 1))
        self.document.write_text("\n".join(["Validation results " + markers, "References", *refs]), encoding="utf8")
        report = engineering.audit_report(self.document, self.catalog, self.protocol)
        self.assertEqual(report["uncited_reference_numbers"], [])
        self.assertFalse(report["scientific_approval"])
        return report

    def test_same_doi_and_repeated_links_keep_all_rows_and_diagnostics_once(self):
        doi = "10.1000/abc"
        link = "https://example.org/version?id=1"
        sources = [source("z", doi.upper(), link, link + "#page", journal="First Journal"),
                   source("a", doi, "https://example.org/other", journal="Second Journal")]
        report = self.audit(sources, [doi + " " + link + " " + link, link])
        first, second = report["references"]
        self.assertEqual(first["source_ids"], ["a", "z"])
        self.assertEqual(first["issues"], ["journal_missing_or_conflicting:First Journal",
                                           "journal_missing_or_conflicting:Second Journal"])
        self.assertEqual(second["source_ids"], ["z"])
        self.assertEqual(report["duplicate_groups"], [["1", "2"]])

    def test_link_versions_collisions_and_catalog_changes_do_not_leak_between_reports(self):
        link = "https://example.org/article?version="
        sources = [source("a", "", link + "1"), source("b", "", link + "2")]
        entries = [link + "1", link + "2", link + "3"]
        report = self.audit(sources, entries)
        self.assertEqual([r["source_ids"] for r in report["references"]], [["a"], ["b"], []])
        sources[1]["urls"] = [link + "1"]
        again = self.audit(sources, entries)
        self.assertEqual([r["source_ids"] for r in again["references"]], [[], [], []])
        self.assertIn("reference_1:conflicting_source_identifiers", again["hard_issues"])

    def test_url_cannot_break_a_tie_between_distinct_doi_names(self):
        link = "https://example.org/paper"
        doi = "10.1000/text"
        report = self.audit([source("a", doi, link), source("b", doi + ".", link + "2")], [doi + ". " + link])
        self.assertEqual(report["references"][0]["source_ids"], [])
        self.assertEqual(report["hard_issues"], ["reference_1:ambiguous_doi_punctuation"])

    def test_many_anchors_on_one_page_do_not_multiply_the_single_reference_cost(self):
        link = "https://example.org/results?version=1"
        pages = [link + "#page=" + str(i) for i in range(1000)]
        # Compare with one direct lookup on this Python version. Some
        # versions stop consuming the generator once every URL is found.
        with patch.object(engineering, "canonical_url", wraps=engineering.canonical_url) as normalize:
            wanted = {engineering.canonical_url(link)}
            self.assertEqual(wanted.intersection(engineering.canonical_url(u) for u in pages), wanted)
            single_lookup = normalize.call_count
            normalize.reset_mock()
            report = self.audit([source("a", "", *pages)], [link])
        self.assertEqual(report["references"][0]["source_ids"], ["a"])
        self.assertLessEqual(normalize.call_count, single_lookup)

    def test_normalization_work_follows_input_size_instead_of_all_pairs(self):
        count = 32
        sources = [source(str(i), f"10.1000/model-{i}", f"https://example.org/test?id={i}") for i in range(count)]
        entries = [s["doi"] if i % 2 else s["urls"][0] for i, s in enumerate(sources)]
        with (patch.object(engineering, "norm_doi", wraps=engineering.norm_doi) as dois,
              patch.object(engineering, "canonical_url", wraps=engineering.canonical_url) as urls):
            report = self.audit(sources, entries)
        self.assertFalse(report["hard_issues"])
        self.assertEqual([r["source_ids"] for r in report["references"]], [[str(i)] for i in range(count)])
        self.assertLessEqual(dois.call_count, 4 * count)
        self.assertLessEqual(urls.call_count, 4 * count)
