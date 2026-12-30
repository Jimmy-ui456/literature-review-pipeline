from __future__ import annotations

import copy
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from litsearch.citation_numbers import rendered_numbers
from litsearch.engineering import (CONTEXT, _citations, audit_report, canonical_url, digest, load_protocol,
                                  main, quantity_hints, search_crossref, text_digest)
from litsearch.models import Record
from litsearch.net import NetworkError
from litsearch.verification import MetadataStore, verify_record


class JournalClient:
    """Bibliographic regression only; not a live registry response or experiment."""
    def __init__(self, journal="ACS Omega", doi="10.1021/acsomega.4c09272", year=2025):
        self.journal, self.doi, self.year = journal, doi, year

    def get_json(self, url):
        if "works?" in url:
            return {"message": {"total-results": 0, "items": []}}
        if "api.crossref.org/works/" in url:
            return {"message": {"DOI": self.doi, "title": ["Regression title"],
                                "container-title": [self.journal], "published": {"date-parts": [[self.year]]}}}
        return {"hitCount": 0, "resultList": {"result": []}}


class BibliographyRegressionTests(unittest.TestCase):
    def test_two_real_wrong_journals_are_blocked(self):
        for journal, doi, year in [("ACS Omega", "10.1021/acsomega.4c09272", 2025),
                                   ("Nanomaterials", "10.3390/nano11061408", 2021)]:
            with self.subTest(journal=journal), tempfile.TemporaryDirectory() as td:
                rec = Record(title="Regression title", doi=doi, year=str(year), journal="Micromachines")
                verify_record(rec, MetadataStore(Path(td), JournalClient(journal, doi, year)))
                self.assertEqual(rec.identity_status, "metadata_conflict")
                self.assertEqual(rec.journal, "Micromachines")
                self.assertEqual(rec.identity_checks[0]["remote_journal"], journal)

    def test_correct_journal_and_punctuation_pass(self):
        with tempfile.TemporaryDirectory() as td:
            rec = Record(title="Regression title", doi="10.1021/acsomega.4c09272", journal="ACS   Omega.")
            verify_record(rec, MetadataStore(Path(td), JournalClient()))
            self.assertEqual(rec.identity_status, "verified")

    def test_doi_suffix_year_is_not_publication_year(self):
        with tempfile.TemporaryDirectory() as td:
            doi = "10.1016/j.apsusc.2025.164983"
            rec = Record(title="Regression title", doi=doi, year="2026", journal="Applied Surface Science")
            verify_record(rec, MetadataStore(Path(td), JournalClient("Applied Surface Science", doi, 2026)))
            self.assertEqual(rec.identity_status, "verified")


class EngineeringAuditTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.doc = self.root / "draft.md"
        self.catalog = self.root / "catalog.json"
        self.source = {"id": "s1", "citation": "Regression source", "journal": "Nanomaterials",
                       "doi": "10.3390/nano11061408", "urls": ["https://example.org/source"],
                       "kind": "research", "access_level": "full_text", "audit_note": "test fixture"}
        self.write_catalog()
        self.protocol = load_protocol("wet_etch")
        self.paragraph = "Ge removal 3.7 nm/cycle at 20 °C. [1]"
        self.doc.write_text(self.paragraph + "\n参考文献\n[1] Nanomaterials. https://example.org/source\n", encoding="utf-8")

    def write_catalog(self):
        self.catalog.write_text(json.dumps({"schema_version": 1, "sources": [self.source]}), encoding="utf-8")

    def ledger(self):
        snap = self.root / "source.txt"
        snap.write_text(self.paragraph, encoding="utf-8")
        c = {"paragraph_sha256": text_digest(self.paragraph), "source_ids": ["s1"],
             "context": {k: "explicit fixture" for k in CONTEXT},
             "quote": self.paragraph, "locator": "fixture section 1", "snapshot_path": "source.txt",
             "snapshot_sha256": digest(snap), "source_url": "https://example.org/source"}
        c["context"].update(value="3.7", unit="nm/cycle", metric="planar_epc")
        p = self.root / "claims.json"
        p.write_text(json.dumps({"schema_version": 1, "document_sha256": digest(self.doc), "checks": [c]}), encoding="utf-8")
        return p

    def test_engineering_units_detected_but_identifiers_ignored(self):
        for text in ("3.7 nm/cycle", "8 Å/cycle", "155 °C", "1000 wph", "50 µm/h", "20:1", "75%"):
            self.assertTrue(quantity_hints(text), text)
        self.assertFalse(quantity_hints("DOI 10.1016/j.apsusc.2025.164983 [16]"))

    def test_word_and_preflight_share_compact_and_expanded_numbers(self):
        cases = {
            "[1]": "1", "[1]–[3]": "123", "[1], [3]": "13", "[2]—[4]": "234",
            "[1,2]": "12", "[1, 3–5]": "1345", "[1–3]": "123", "[1，3-5]": "1345",
            "[1], [3–5]": "1345", "[2-4,7]": "2347", "[1,2,3]": "123", "[1—3]": "123",
            "[ 1 , ３ – ５ ]": "1345", "[1], [3]–[5]": "1345",
            "［１、３–５］": "1345", "［1］–［3］": "123", "[1;3；5]": "135",
        }
        for display, numbers in cases.items():
            with self.subTest(display=display):
                self.assertEqual(rendered_numbers(display), list(numbers))
                self.assertEqual(_citations(f"Results {display}."), set(numbers))
        self.assertEqual(_citations("See [1][2] and [1]."), {"1", "2"})
        self.assertFalse(_citations("See https://example.org/p[4] and [A] at [0.5] [ ] [-]"))
        self.assertEqual(rendered_numbers("[1]\n–[3]"), [])
        self.assertFalse(_citations("HTTPS://example.org/a[4] and 10.1234/x[7]"))

    def test_truncated_reference_is_an_issue_not_a_partial_range(self):
        for partial in ("[1,3", "[1]–[3", "［１"):
            with self.subTest(partial=partial):
                errors = []
                self.assertEqual(_citations("Claim [4] and " + partial, errors, 8), {"4"})
                self.assertEqual(errors, ["invalid_citation_group:paragraph_8:" + partial])

    def test_sentence_after_link_and_malformed_brackets_share_word_syntax(self):
        for link in ("HTTPS://example.org/a[1]", "10.1234/fig[1]"):
            text = f"原始资料 {link}。模型准确率为 82.1%［2］。"
            self.assertEqual(_citations(text), {"2"})
            self.assertEqual(quantity_hints(text), ["82.1%"])
        for display in ("［1]", "[1］", "[1]–［3]", "[1]–3", "[1]–3]"):
            with self.subTest(display=display):
                issues = []
                self.assertEqual(_citations("Use " + display, issues), set())
                self.assertEqual(len(issues), 1)
                self.assertTrue(issues[0].startswith("invalid_citation_group:"))

    def test_wrapped_reference_preserves_balanced_parentheses_in_doi(self):
        self.source["doi"] = "10.1000/foo(2024)"
        self.write_catalog()
        self.doc.write_text("Test [1].\nReferences\n[1] Nanomaterials (https://doi.org/10.1000/foo(2024)).",
                            encoding="utf8")
        result = audit_report(self.doc, self.catalog, self.protocol)
        self.assertEqual(result["references"][0]["source_ids"], ["s1"])

    def test_prose_period_cannot_select_between_two_distinct_catalog_identifiers(self):
        self.source["doi"] = "10.1234/study."
        self.write_catalog()
        self.doc.write_text("Test [1].\nReferences\n[1] Nanomaterials. doi:10.1234/study.", encoding="utf8")
        one = audit_report(self.doc, self.catalog, self.protocol)
        self.assertEqual(one["references"][0]["source_ids"], ["s1"])
        other = {**self.source, "id": "s2", "doi": "10.1234/study", "urls": ["https://example.org/another"]}
        self.catalog.write_text(json.dumps({"schema_version": 1, "sources": [self.source, other]}), encoding="utf8")
        ambiguous = audit_report(self.doc, self.catalog, self.protocol)
        self.assertEqual(ambiguous["references"][0]["source_ids"], [])
        self.assertIn("reference_1:ambiguous_doi_punctuation", ambiguous["hard_issues"])

    def test_invalid_clusters_do_not_create_partial_associations(self):
        for display in ("[0]", "[1,1]", "[1], [1]", "[3]–[1]", "[1–90000]", "[1,3–5,4]", "[1,,4]",
                        "[1,2]–[4]", "[1]–[2–4]", "[1]–[2]–[4]", "[9999999999]"):
            with self.subTest(display=display):
                self.doc.write_text(f"Test {display} and [2]\nReferences\n[1] Test\n[2] More", encoding="utf8")
                result = audit_report(self.doc, self.catalog, self.protocol)
                self.assertEqual(result["uncited_reference_numbers"], ["1"])
                self.assertEqual(result["hard_issues"], ["invalid_citation_group:paragraph_1:" + display])

    def test_missing_interior_number_and_source_binding_are_reported(self):
        self.paragraph = "Test result 3.7 nm/cycle [1,3–5]."
        self.doc.write_text(self.paragraph + "\nReferences\n[1] Other\n[3] Nanomaterials "
                            "https://example.org/source\n[5] Another\n", encoding="utf8")
        result = audit_report(self.doc, self.catalog, self.protocol, self.ledger())
        self.assertEqual(result["hard_issues"], ["undefined_citation:4"])
        self.assertFalse(result["uncited_reference_numbers"])
        self.assertNotIn("claim_source_not_cited_here", result["quantity_checks"][0]["issues"])

    def test_scope_mentions_are_not_certified_as_complete(self):
        a = audit_report(self.doc, self.catalog, self.protocol)
        self.assertFalse(a["scientific_approval"])
        self.assertEqual(a["coverage"][6]["status"], "missing")
        self.assertEqual(a["coverage"][6]["semantic_completeness"], "not_assessed")

    def test_quantity_without_ledger_needs_review(self):
        a = audit_report(self.doc, self.catalog, self.protocol)
        self.assertIn("structured_data_check_missing", a["quantity_checks"][0]["issues"])

    def test_bound_quote_passes_only_mechanical_checks(self):
        a = audit_report(self.doc, self.catalog, self.protocol, self.ledger())
        self.assertEqual(a["quantity_checks"][0]["status"], "mechanical_checks_complete")
        self.assertFalse(a["scientific_approval"])

    def _compare(self, claim, quoted, value, *, snapshot=None, attribution=None):
        self.paragraph = claim + " [1]"
        self.doc.write_text(self.paragraph + "\nReferences\n[1] Nanomaterials. https://example.org/source",
                            encoding="utf8")
        path = self.ledger()
        snap = self.root / "source.txt"
        snap.write_text(snapshot or quoted, encoding="utf8")
        data = json.loads(path.read_bytes())
        check, = data["checks"]
        check.update(quote=quoted, snapshot_sha256=digest(snap))
        check["context"].update(metric="accuracy", value=value, unit="%")
        if attribution:
            check["attribution"] = attribution
        path.write_text(json.dumps(data), encoding="utf8")
        row, = audit_report(self.doc, self.catalog, self.protocol, path)["quantity_checks"]
        return row

    def test_numbers_cannot_be_taken_from_the_wrong_model_or_truncated(self):
        quote = "Model A accuracy was 82.1% and model B accuracy was 92.1%."
        cases = [
            ("Model A accuracy 92.1%.", quote, "92.1", "ambiguous_attribution"),
            ("Model A accuracy 2.1%.", "Model A accuracy 82.1%.", "82.1", "context_value_or_unit_not_in_claim"),
            ("Model A accuracy 2.1%.", "Model A accuracy 82.1%.", "2.1", "numeric_hint_not_in_evidence_quote"),
            ("Model A accuracy 82.1%.", "Model B accuracy 82.1%.", "82.1", "subject_or_condition_mismatch"),
        ]
        for text, original, value, issue in cases:
            with self.subTest(original=original, text=text, value=value):
                row = self._compare(text, original, value)
                self.assertEqual(row["status"], "needs_review")
                self.assertIn(issue, row["issues"])
        for amount in ("2.1%", "82.1%"):
            row = self._compare(amount, amount, amount[:-1], snapshot="Raw reading −82.1% ± 1.2%")
            self.assertIn("quote_or_locator_not_replayable", row["issues"])
        selected = {"evidence_id": "s1", "subject": "Model A", "excerpt": "Model A accuracy was 82.1%"}
        row = self._compare("Model A accuracy ８２．１ ％.", quote, "82.1", attribution=selected)
        self.assertEqual(row["issues"], [])
        match, = row["matches"]
        self.assertEqual(quote[match["start"]:match["end"]], "82.1%")

    def test_unsupported_units_and_broken_values_never_disappear(self):
        for measurement in ("3 mW/cm²", "2.4 e3%", "5 arbitrary units", "1,200 mL"):
            with self.subTest(measurement=measurement):
                self.doc.write_text(f"Recorded {measurement} [1]\nReferences\n[1] Entry", encoding="utf8")
                row, = audit_report(self.doc, self.catalog, self.protocol)["quantity_checks"]
                self.assertIn("ambiguous_quantity", row["issues"])

    def test_audit_hashes_describe_the_text_inputs_that_were_checked(self):
        claims = self.ledger()
        expected = audit_report(self.doc, self.catalog, self.protocol, claims)

        def save_new_versions(line):
            for path in (self.doc, self.catalog, claims):
                path.write_bytes(b"updated")
            return quantity_hints(line)

        with patch("litsearch.engineering.quantity_hints", save_new_versions):
            self.assertEqual(audit_report(self.doc, self.catalog, self.protocol, claims), expected)

    def test_ledger_for_new_version_cannot_validate_already_read_draft(self):
        old = self.doc.read_bytes()
        new = old + b"another paragraph"
        self.doc.write_bytes(new)
        claims = self.ledger()
        self.doc.write_bytes(old)
        original = Path.open

        def open_input(path, *args, **kwargs):
            if path == claims:
                self.doc.write_bytes(new)
            return original(path, *args, **kwargs)

        with patch.object(Path, "open", open_input), self.assertRaisesRegex(ValueError, "stale"):
            audit_report(self.doc, self.catalog, self.protocol, claims)

    def test_changed_document_invalidates_claim_ledger(self):
        p = self.ledger()
        self.doc.write_text(self.doc.read_text(encoding="utf-8") + "new paragraph", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "stale"):
            audit_report(self.doc, self.catalog, self.protocol, p)

    def test_changed_snapshot_is_detected(self):
        p = self.ledger()
        (self.root / "source.txt").write_text("modified", encoding="utf-8")
        a = audit_report(self.doc, self.catalog, self.protocol, p)
        self.assertIn("source_snapshot_missing_or_changed", a["quantity_checks"][0]["issues"])

    def test_changed_structured_value_is_not_supported_by_valid_quote(self):
        p = self.ledger()
        d = json.loads(p.read_text(encoding="utf-8"))
        d["checks"][0]["context"]["value"] = "999"
        p.write_text(json.dumps(d), encoding="utf-8")
        a = audit_report(self.doc, self.catalog, self.protocol, p)
        self.assertIn("context_value_or_unit_not_in_quote", a["quantity_checks"][0]["issues"])

    def test_snapshot_digest_and_quote_use_the_same_bytes(self):
        ledger = self.ledger()
        snapshot = self.root / "source.txt"
        read = Path.read_bytes

        def replace_after_read(path):
            data = read(path)
            if path == snapshot:
                snapshot.write_bytes(b"New version")
            return data

        with patch.object(Path, "read_bytes", replace_after_read):
            report = audit_report(self.doc, self.catalog, self.protocol, ledger)
        self.assertEqual(report["quantity_checks"][0]["issues"], [])
        renewed = audit_report(self.doc, self.catalog, self.protocol, ledger)
        self.assertIn("source_snapshot_missing_or_changed", renewed["quantity_checks"][0]["issues"])

    def test_bibliographic_access_cannot_support_experimental_numbers(self):
        self.source["access_level"] = "bibliographic"
        self.write_catalog()
        a = audit_report(self.doc, self.catalog, self.protocol, self.ledger())
        self.assertIn("access_level_cannot_support_data", a["quantity_checks"][0]["issues"])

    def test_not_reported_conditions_stay_visible(self):
        p = self.ledger()
        d = json.loads(p.read_text(encoding="utf-8"))
        d["checks"][0]["context"]["temperature"] = "not_reported"
        p.write_text(json.dumps(d), encoding="utf-8")
        a = audit_report(self.doc, self.catalog, self.protocol, p)
        self.assertIn("condition_or_measurement_not_reported", a["quantity_checks"][0]["issues"])

    def test_wrong_journal_and_undefined_reference_are_found(self):
        self.doc.write_text("3.7 nm/cycle [2]\n参考文献\n[1] Micromachines https://example.org/source", encoding="utf-8")
        a = audit_report(self.doc, self.catalog, self.protocol)
        self.assertIn("undefined_citation:2", a["hard_issues"])
        self.assertIn("reference_1:journal_missing_or_conflicting", a["hard_issues"])

    def test_version_query_parameters_are_not_deduplicated(self):
        self.assertNotEqual(canonical_url("https://example.org/catalog?v=2023"), canonical_url("https://example.org/catalog?v=2024"))

    def test_doi_and_url_only_duplicates_have_one_identity(self):
        self.doc.write_text("Data [1][2]\n附录 B｜参考文献与可核验原始来源\n"
                            "[1] Nanomaterials DOI 10.3390/nano11061408\n"
                            "[2] Nanomaterials https://example.org/source", encoding="utf-8")
        a = audit_report(self.doc, self.catalog, self.protocol)
        self.assertEqual(a["duplicate_groups"], [["1", "2"]])

    def test_legacy_doi_not_truncated_at_angle_brackets_in_reference(self):
        from urllib.parse import quote
        name = "10.1234/0000-0000(199911)2:3<123::AID-TEST>3.0.CO;2-Z"
        self.source["doi"] = name
        self.write_catalog()
        self.doc.write_text("Data [1][2][3]\n参考文献\n"
                            f"[1] Nanomaterials DOI {name}\n"
                            f"[2] Nanomaterials https://doi.org/{quote(name, safe='/')}.\n"
                            f"[3] Nanomaterials DOI {name[:-1]}B\n", encoding="utf-8")
        a = audit_report(self.doc, self.catalog, self.protocol)
        self.assertEqual([r["source_ids"] for r in a["references"]], [["s1"], ["s1"], []])
        self.assertEqual(a["duplicate_groups"], [["1", "2"]])
        self.source["doi"] = name.split("<")[0]
        self.write_catalog()
        again = audit_report(self.doc, self.catalog, self.protocol)
        self.assertTrue(all(not ref["source_ids"] for ref in again["references"]))

    def test_soft_wrapped_hyperlinks_can_match_catalog(self):
        self.doc.write_text("Data [1]\n参考文献\n[1] Nanomaterials https:/\u200b/example.org/source", encoding="utf-8")
        a = audit_report(self.doc, self.catalog, self.protocol)
        self.assertEqual(a["references"][0]["source_ids"], ["s1"])

    def test_cli_returns_review_status_and_csv(self):
        out = self.root / "out"
        code = main(["audit", "--document", str(self.doc), "--catalog", str(self.catalog), "--out-dir", str(out)])
        self.assertEqual(code, 2)
        self.assertTrue((out / "quantity_checks.csv").exists())
        self.assertFalse(json.loads((out / "run_manifest.json").read_text(encoding="utf-8"))["network_used"])


def crossref_page(ids, total, cursor="next"):
    return {"message": {"total-results": total, "next-cursor": cursor,
                        "query": {"search-terms": "semiconductor wet etching reaction kinetics mass transport"},
                        "items": [{"DOI": "10.1234/fixture" + str(n), "title": ["Synthetic item " + str(n)]} for n in ids]}}


class PagesClient:
    def __init__(self, pages):
        self.pages = iter(pages)
        self.urls = []

    def get_json(self, url):
        self.urls.append(url)
        p = next(self.pages)
        if isinstance(p, Exception):
            raise p
        return p


class EngineeringSearchTests(unittest.TestCase):
    def search(self, pages, budget=3):
        with tempfile.TemporaryDirectory() as td:
            p = copy.deepcopy(load_protocol("wet_etch"))
            p["facets"] = p["facets"][:1]
            result = search_crossref(p, PagesClient(pages), Path(td), budget, 2)
            raws = sorted(x.name for x in Path(td).glob("raw_*.json"))
            return result, raws

    def test_unknown_crossref_year_is_blank(self):
        page = crossref_page([1, 2], 2)
        for item, year in zip(page["message"]["items"], (None, 2020)):
            item["issued"] = {"date-parts": [[year]]}
        with tempfile.TemporaryDirectory() as td:
            search_crossref({"facets": load_protocol("wet_etch")["facets"][:1]}, PagesClient([page]), Path(td), 2, 2)
            rows = json.loads((Path(td) / "raw_records.json").read_text(encoding="utf-8"))
            self.assertEqual([row["year"] for row in rows], ["", "2020"])

    def test_repeat_crossref_result_keeps_update_from_the_later_copy(self):
        page = crossref_page([1, 1], 2)
        page["message"]["items"][1]["updated-by"] = [{"type": "correction", "DOI": "10.1234/NOTICE"}]
        with tempfile.TemporaryDirectory() as td:
            search_crossref({"facets": load_protocol("wet_etch")["facets"][:1]}, PagesClient([page]), Path(td), 2, 2)
            row, = json.loads((Path(td) / "raw_records.json").read_text(encoding="utf-8"))
            self.assertEqual(row["source_notices"], [{"source": "crossref", "relation": "updated-by",
                                                       "type": "correction", "doi": "10.1234/notice"}])

    def test_budget_truncation_is_explicit(self):
        r, _ = self.search([crossref_page([1, 2], 100), crossref_page([3], 100)])
        self.assertEqual(r["status"], "budget_truncated")
        self.assertEqual(r["candidate_count"], 3)
        self.assertFalse(r["identity_verified"])

    def test_later_failure_preserves_earlier_candidate_checkpoint(self):
        r, paths = self.search([crossref_page([1, 2], 4), NetworkError("fixture 403", status=403)])
        self.assertEqual(r["status"], "failed")
        self.assertEqual(r["candidate_count"], 2)
        self.assertIn("raw_records.json", paths)

    def test_offset_pagination_can_have_different_pages(self):
        r, _ = self.search([crossref_page([1, 2], 3, "same"), crossref_page([3], 3, "same")])
        self.assertEqual(r["status"], "complete_for_queries")

    def test_repeated_doi_page_is_failure(self):
        r, _ = self.search([crossref_page([1, 2], 4), crossref_page([1, 2], 4)], 4)
        self.assertEqual(r["status"], "failed")

    def test_short_incomplete_page_is_not_success(self):
        r, _ = self.search([crossref_page([1], 100)])
        self.assertEqual(r["status"], "failed")

    def test_invalid_registry_shape_is_preserved_and_failed(self):
        r, paths = self.search([{"message": {"items": "bad", "total-results": 1}}])
        self.assertEqual(r["status"], "failed")
        self.assertIn("raw_mechanism_001.json", paths)

    def test_silently_ignored_query_is_rejected(self):
        p = crossref_page([1, 2], 100)
        p["message"]["query"]["search-terms"] = None
        r, _ = self.search([p])
        self.assertEqual(r["status"], "failed")
        self.assertEqual(r["candidate_count"], 0)

    def test_search_explicitly_ranks_by_relevance_and_uses_offsets(self):
        from urllib.parse import parse_qs, urlsplit
        with tempfile.TemporaryDirectory() as td:
            p = copy.deepcopy(load_protocol("wet_etch")); p["facets"] = p["facets"][:1]
            client = PagesClient([crossref_page([1, 2], 3), crossref_page([3], 3)])
            search_crossref(p, client, Path(td), 3, 2)
            first, second = (parse_qs(urlsplit(u).query) for u in client.urls)
            self.assertEqual(first["sort"], ["score"])
            self.assertEqual(first["order"], ["desc"])
            self.assertEqual(second["offset"], ["2"])
            self.assertNotIn("cursor", first)
            saved = json.loads((Path(td) / "raw_records.json").read_bytes())
            self.assertEqual(saved, [Record.from_dict(row).to_dict() for row in saved])


if __name__ == "__main__":
    unittest.main()
