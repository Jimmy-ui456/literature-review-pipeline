from __future__ import annotations

import copy
import json
import socket
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from litsearch.cli import _load_records, build_parser, run
from litsearch.core import (classify_and_score, contains_term, extract_evidence, extract_results_like,
                            merge_records, norm_doi, safe_pdf_name, title_key)
from litsearch.evidence import apply_review_decisions, build_evidence_cards, review_template
from litsearch.models import AuditEvent, Record
from litsearch.net import HttpClient, NetworkError, _public_connection
from litsearch.outputs import _md_text, excel_safe
from litsearch.pdfs import pdf_matches_record
from litsearch.sources import fetch_europepmc
from litsearch.topics import load_topic
from litsearch.verification import MetadataStore, verify_record, _metadata_conflicts, _publication_years


TITLE = "Metabolic engineering of Escherichia coli for pantothenate production"
DOI = "10.1234/test-work"
ABSTRACT = "Engineered Escherichia coli produced pantothenate at a titer of 12 g/L in batch fermentation."


class RegistryClient:
    """Synthetic registry fixtures, deliberately NOT real citations."""
    def __init__(self, *, title: str = TITLE, absent: bool = False, unavailable: bool = False,
                 retract: bool = False, updates_fail: bool = False, correction: bool = False) -> None:
        self.title, self.absent, self.unavailable = title, absent, unavailable
        self.retract, self.updates_fail, self.correction = retract, updates_fail, correction
        self.calls = 0

    def get_json(self, url: str) -> dict:
        self.calls += 1
        if self.unavailable:
            raise NetworkError("temporary service failure", status=503)
        if "api.crossref.org/works?" in url:
            if self.updates_fail:
                raise NetworkError("updates endpoint unavailable", status=503)
            if self.retract or self.correction:
                return {"message": {"total-results": 1, "items": [{"update-to": [
                    {"DOI": DOI, "type": "retraction" if self.retract else "correction"}]}]}}
            return {"message": {"total-results": 0, "items": []}}
        if "api.crossref.org/works/" in url:
            if self.absent:
                raise NetworkError("not a Crossref DOI", status=404)
            return {"message": {"DOI": DOI, "title": [self.title], "type": "journal-article",
                                "published": {"date-parts": [[2025]]}, "author": [{"given": "A", "family": "Smith"}]}}
        if self.absent:
            return {"hitCount": 0, "resultList": {"result": []}}
        return {"hitCount": 1, "resultList": {"result": [{"id": "123", "source": "MED", "doi": DOI,
                 "title": self.title, "pubYear": "2025", "abstractText": ABSTRACT,
                 "authorList": {"author": [{"fullName": "Smith A"}]},
                 "pubTypeList": {"pubType": ["Journal Article"]}}]}}


class IdentityTests(unittest.TestCase):
    def test_a_registry_match_cannot_erase_a_conflict_in_the_source_batch(self):
        for other in (Record(title=TITLE, volume="2", pmid="123"),
                      Record(title="An unrelated study", pmid="123")):
            for reverse in (False, True):
                rows = [Record(title=TITLE, volume="1", pmid="123"), other]
                records = merge_records(reversed(rows) if reverse else rows)
                rec = next(row for row in records if row.title == TITLE)
                self.assertTrue(rec.input_conflicts)
                with tempfile.TemporaryDirectory() as d:
                    source = Path(d) / "merged.json"
                    source.write_text(json.dumps([rec.to_dict()]), encoding="utf-8")
                    imported, = _load_records(source)
                self.assertEqual(imported.input_conflicts, rec.input_conflicts)
                self.verify(RegistryClient(), imported)
                self.assertEqual(imported.identity_status, "metadata_conflict")
                self.assertFalse(imported.verified_abstract)
                self.assertEqual(imported.identity_checks[0]["source"], "input")
                self.verify(RegistryClient(retract=True), imported)
                self.assertEqual(imported.identity_status, "retracted")

    def test_sparse_input_does_not_hide_contradictions_between_two_registries(self):
        for change, field in (
            ({"volume": "10"}, "volume"), ({"issue": "13"}, "issue"),
            ({"page": "820-829"}, "pages"), ({"page": "820-838"}, "pages"),
            ({"ISSN": ["2049-3630"]}, "ISSN"),
            ({"ISSN": [], "container-title": ["Different Journal"]}, "journal"),
            ({"page": "820–31"}, ""), ({"page": "820"}, ""),
            ({"page": "&NA;"}, ""), ({"container-title": ["An alternate journal name"]}, ""),
        ):
            class Client(RegistryClient):
                def get_json(self, url):
                    response = super().get_json(url)
                    if "api.crossref.org/works/" in url:
                        response["message"].update({"volume": "1", "issue": "3", "page": "820-831",
                                                    "ISSN": ["0378-5955"], "container-title": ["Journal"]}, **change)
                    elif "resultList" in response:
                        response["resultList"]["result"][0].update(
                            pageInfo="820-831", journalInfo={"volume": "1", "issue": "3",
                                "journal": {"title": "Journal", "issn": "0378-5955", "essn": "2095-5545"}})
                    return response

            for identifier in ({"doi": DOI}, {"pmid": "123"}):
                with self.subTest(change=change, identifier=identifier):
                    rec = self.verify(Client(), Record(title=TITLE, **identifier))
                    self.assertEqual(rec.identity_status, "metadata_conflict" if field else "verified")
                    if field:
                        self.assertIn(field, rec.identity_checks[-1]["citation_conflicts"])
                        self.assertEqual(rec.verified_abstract, "")
                        build_evidence_cards(rec, load_topic())
                        self.assertFalse(any(c["eligible"] for c in rec.evidence))

    def test_supplied_electronic_locator_can_never_be_silently_replaced(self):
        class Client(RegistryClient):
            def get_json(self, url):
                response = super().get_json(url)
                if "api.crossref.org/works/" in url:
                    response["message"]["article-number"] = "e525"
                return response

        for values, expected in (({"pages": "e526"}, "metadata_conflict"),
                                 ({"article_number": "e526"}, "metadata_conflict"),
                                 ({"pages": "E525"}, "verified"), ({"pages": "71-82"}, "verified")):
            with self.subTest(values=values):
                rec = self.verify(Client(), Record(title=TITLE, doi=DOI, **values))
                self.assertEqual(rec.identity_status, expected)
                self.assertEqual(rec.pages, values.get("pages", ""))

    def test_doi_discovered_via_pmid_gets_checked_without_rewriting_the_review_key(self):
        for switches, expected in (({}, "verified"), ({"retract": True}, "retracted"),
                                   ({"correction": True}, "publication_update"),
                                   ({"updates_fail": True}, "verified_updates_unknown")):
            with self.subTest(expected=expected):
                rec = Record(title=TITLE, pmid="123")
                client = RegistryClient(**switches)
                self.verify(client, rec)
                self.assertEqual(rec.identity_status, expected)
                self.assertEqual((rec.doi, rec.pmid), ("", "123"))
                self.assertEqual(rec.verified_abstract, ABSTRACT)
                self.assertEqual([c["source"] for c in rec.identity_checks],
                                 ["europepmc", "crossref", "crossref_updates"])
                self.assertEqual(rec.identity_checks[-1]["checked_doi"], DOI)
                self.assertEqual(client.calls, 3)
                build_evidence_cards(rec, load_topic())
                self.assertEqual(any(c["eligible"] for c in rec.evidence), expected == "verified")

    def test_pmid_only_absent_and_malformed_doi_are_distinct(self):
        for value, expected in ((None, "verified"), ("not-a-doi", "verified_updates_unknown"),
                                (123, "verified_updates_unknown")):
            client = RegistryClient()
            get = client.get_json

            def lookup(url):
                data = get(url)
                row = data["resultList"]["result"][0]
                if value is None:
                    row.pop("doi")
                else:
                    row["doi"] = value
                return data

            with self.subTest(value=value), patch.object(client, "get_json", lookup):
                rec = self.verify(client, Record(title=TITLE, pmid="123"))
                self.assertEqual(rec.identity_status, expected)
                self.assertEqual(client.calls, 1)

    def test_multiple_dois_for_one_pmid_require_resolution_before_more_requests(self):
        client = RegistryClient()
        get = client.get_json

        def lookup(url):
            data = get(url)
            rows = data["resultList"]["result"]
            rows.append({**rows[0], "doi": "10.1234/other"})
            data["hitCount"] = 2
            return data

        with patch.object(client, "get_json", lookup):
            rec = self.verify(client, Record(title=TITLE, pmid="123"))
        self.assertEqual(rec.identity_status, "metadata_conflict")
        self.assertEqual(client.calls, 1)

    def test_malformed_or_incomplete_europe_pmc_matches_do_not_establish_identity(self):
        for fields in ({"hitCount": False}, {"hitCount": "1"}, {"hitCount": 2},
                       {"hitCount": 0}, {"hitCount": 101}, {"error": "service failure"}):
            client = RegistryClient()
            get = client.get_json

            def lookup(url):
                return {**get(url), **fields}

            with self.subTest(fields=fields), patch.object(client, "get_json", lookup):
                rec = self.verify(client, Record(title=TITLE, pmid="123"))
                self.assertEqual(rec.identity_status, "unverified")
                self.assertFalse(rec.verified_abstract)
                self.assertEqual(client.calls, 1)

    def test_europe_pmc_correction_and_retraction_signals_block_release_even_without_doi(self):
        for fields, expected in (
            # NLM distinguishes the notice itself from the article being retracted.
            ({"pubTypeList": {"pubType": ["Retraction Notice"]}}, "publication_update"),
            ({"pubTypeList": {"pubType": ["Retracted Publication"]}}, "retracted"),
            ({"pubTypeList": {"pubType": ["Published Erratum"]}}, "publication_update"),
            ({"pubTypeList": {"pubType": ["Expression of Concern"]}}, "publication_update"),
            ({"commentCorrectionList": {"commentCorrection": [{"type": "Erratum in"}]}}, "publication_update"),
            ({"commentCorrectionList": {"commentCorrection": ["invalid"]}}, "verified_updates_unknown"),
            ({"commentCorrectionList": {"commentCorrection": [{"type": ""}]}}, "verified_updates_unknown"),
            ({"commentCorrectionList": {"commentCorrection": [{"type": "Preprint in"}]}}, "verified"),
        ):
            client = RegistryClient()
            get = client.get_json

            def lookup(url):
                data = get(url)
                row = data["resultList"]["result"][0]
                row.pop("doi")
                row.update(fields)
                return data

            with self.subTest(fields=fields), patch.object(client, "get_json", lookup):
                rec = self.verify(client, Record(title=TITLE, pmid="123"))
                self.assertEqual(rec.identity_status, expected)
                self.assertTrue(rec.identity_checks)

    def test_epmc_link_direction_blocks_old_versions_without_retracting_the_notice(self):
        from litsearch.topics import keyword_topic
        topic = keyword_topic(["optical detector"])
        for kind, expected in (
            ("Retraction in", "retracted"), ("Retraction of", "publication_update"),
            ("Retracted and republished in", "retracted"),
            ("Retracted and republished from", "publication_update"),
            ("Republished in", "publication_update"), ("Republished from", "publication_update"),
            ("Update in", "publication_update"), ("Update of", "publication_update"),
            ("Correction in", "publication_update"), ("Expression of concern for", "publication_update"),
            ("Comment in", "verified"), ("Preprint of", "verified"),
            ("New unknown relationship", "verified_updates_unknown"),
        ):
            item = {"id": "123", "source": "MED", "title": "Optical detector catalog",
                    "abstractText": "The optical detector was fitted with a new lens.",
                    "commentCorrectionList": {"commentCorrection": [
                        {"type": kind, "source": "MED", "id": "876"},
                        {"type": "Comment in", "source": "MED", "id": "800"}]}}
            client = RegistryClient()
            answer = {"hitCount": 1, "resultList": {"result": [item]}}
            with self.subTest(kind=kind), patch.object(client, "get_json", return_value=answer):
                rec = self.verify(client, Record(title=item["title"], pmid="123"))
                self.assertEqual(rec.identity_status, expected)
                self.assertEqual(rec.pmid, "123")
                self.assertEqual(rec.identity_checks[0]["retracted_flag"], expected == "retracted")
                if expected in ("retracted", "publication_update"):
                    link, = rec.identity_checks[0]["publication_links"]
                    self.assertEqual((link["type"], link["pmid"]), (kind, "876"))
                else:
                    self.assertNotIn("publication_links", rec.identity_checks[0])
                classify_and_score(rec, topic)
                build_evidence_cards(rec, topic)
                if expected != "verified":
                    self.assertFalse(any(c["eligible"] for c in rec.evidence))
                    decision = review_template([rec], topic)
                    decision["decisions"][0].update(decision="include", reviewer="Test", reason="Fixture")
                    self.assertEqual(apply_review_decisions([rec], topic, payload=decision), [])
                    self.assertEqual(rec.review_status, "blocked_identity")

    def test_epmc_notice_pair_never_masks_a_separate_retraction_or_uses_non_med_pmids(self):
        for reverse in (False, True):
            links = [{"type": "Retraction of", "source": "MED", "id": "725"},
                     {"type": "Retraction in", "source": "PPR", "id": "735"},
                     {"type": "Erratum in", "source": "MED", "id": "not a number"}]
            item = {"id": "123", "source": "MED", "title": "Optical detector catalog",
                    "pubTypeList": {"pubType": ["Retraction Notice"]},
                    "commentCorrectionList": {"commentCorrection": links[::-1] if reverse else links}}
            client = RegistryClient()
            answer = {"hitCount": 1, "resultList": {"result": [item]}}
            with self.subTest(reverse=reverse), patch.object(client, "get_json", return_value=answer):
                rec = self.verify(client, Record(title=item["title"], pmid="123"))
                self.assertEqual(rec.identity_status, "retracted")
                related = rec.identity_checks[0]["publication_links"]
                self.assertCountEqual([link["pmid"] for link in related if link.get("pmid")], ["725"])

    def test_crossref_error_envelope_cannot_be_a_successful_zero_update_check(self):
        for envelope in ({"status": "error"}, {"status": False}, {"message-type": "work"},
                         {"error": "service failure"}):
            client = RegistryClient()
            get = client.get_json

            def lookup(url):
                response = get(url)
                return {**response, **envelope} if "works?" in url else response

            with self.subTest(envelope=envelope), patch.object(client, "get_json", lookup):
                rec = self.verify(client)
                self.assertEqual(rec.identity_status, "verified_updates_unknown")
                self.assertEqual(next(c["status"] for c in rec.identity_checks if c["source"] == "crossref_updates"),
                                 "unavailable")

    def test_typeset_subscript_does_not_create_false_title_conflict(self):
        a = Record(title="Microbial production of vitamin B5", doi=DOI)
        b = Record(title="Microbial production of vitamin B (5)", doi=DOI)
        self.assertEqual(_metadata_conflicts(a, b), [])

    def test_crossref_wrapped_subscript_and_entities_are_rendered_before_review(self):
        from litsearch.evidence import _reference_fields
        client = RegistryClient()
        lookup = client.get_json
        title = "A MoS2 optical sensor"

        def reply(url):
            result = lookup(url)
            if "api.crossref.org/works/" in url:
                result["message"].update({"container-title": ["Sensors &amp; Measurements"],
                                          "publisher": "R&amp;D Press",
                                          "title": ["A MoS\n    <sub>2</sub>\n    optical sensor"]})
            elif "europepmc" in url:
                result["resultList"]["result"][0]["title"] = title
            return result

        with patch.object(client, "get_json", reply):
            row = self.verify(client, Record(title, doi=DOI, journal="Sensors & Measurements"))
            self.assertEqual(row.identity_status, "verified")
            reference = _reference_fields(row)
            self.assertEqual(reference["journal"], "Sensors & Measurements")
            self.assertEqual(reference["publisher"], "R&D Press")
            for wrong in ("A MoS3 optical sensor", "A MoS 2 optical sensor"):
                self.assertEqual(self.verify(client, Record(wrong, doi=DOI)).identity_status, "metadata_conflict")

    def test_online_print_year_difference_requires_explicit_dates(self):
        a = Record(title=TITLE, doi=DOI, year="2024")
        b = Record(title=TITLE, doi=DOI, year="2025")
        years = _publication_years({"pubYear": "2025", "firstPublicationDate": "2024-12-20"})
        self.assertEqual(_metadata_conflicts(a, b, years), [])
        self.assertTrue(_metadata_conflicts(a, b))

    def test_deposit_and_index_dates_are_not_publication_dates(self):
        self.assertEqual(_publication_years({"created": {"date-parts": [[2024]]}, "firstIndexDate": "2024-01-01"}), set())

    def test_publication_dates_validate_precision_and_their_source(self):
        self.assertEqual(_publication_years({"published": {"date-parts": [[2020]]},
                                            "issued": {"date-parts": [[2020, 2, 29]]},
                                            "published-print": {"date-parts": [[2021, 3]]},
                                            "published-online": {"date-parts": [[2019, 12, 2]]},
                                            "pubYear": "1998"}, "crossref"), {"2019", "2020", "2021"})
        self.assertEqual(_publication_years({"pubYear": "2025", "firstPublicationDate": "2024-02-29",
                                            "issued": {"date-parts": [[1990]]},
                                            "journalInfo": {"yearOfPublication": 2025}}, "europepmc"),
                         {"2024", "2025"})
        for bad in ([], [None], [True], [1999, 0], [1999, 2, 29], [1999, 2, 3, 1], ["1999"], [10**20]):
            self.assertEqual(_publication_years({"issued": {"date-parts": [bad]}}), set())
        self.assertTrue(_metadata_conflicts(Record(title=TITLE, year="2022"), Record(title=TITLE), {"2023"}))

    def test_invalid_primary_crossref_date_cannot_use_an_unchecked_year(self):
        for field, expected in (({"date-parts": [[2025, 2, 28]]}, "verified"),
                                ({"date-parts": [[None]]}, "verified"),
                                ({"date-parts": [[2025, 2, 29]]}, "verified_updates_unknown"),
                                (False, "verified_updates_unknown")):
            class Dates(RegistryClient):
                def get_json(self, url):
                    data = super().get_json(url)
                    if "api.crossref.org/works/" in url:
                        data["message"]["published"] = field
                    return data
            with self.subTest(field=field):
                self.assertEqual(self.verify(Dates()).identity_status, expected)

    def test_malformed_or_foreign_dates_cannot_resolve_year_differences(self):
        for epmc, cr in (
            ({"firstPublicationDate": "2024-not-a-date"}, {"published-print": {"date-parts": [[2024, 13]]}}),
            ({"electronicPublicationDate": "2024-02-30"}, {"published-online": {"date-parts": [[2024, True]]}}),
            ({"issued": {"date-parts": [[2024]]}}, {"firstPublicationDate": "2024-01-01"}),
            ({"journalInfo": {"printPublicationDate": "2024-03-01"}},
             {"published-print": {"date-parts": [[2024, 3], [2025]]}}),
        ):
            class BadDates(RegistryClient):
                def get_json(self, url):
                    data = super().get_json(url)
                    if "resultList" in data:
                        data["resultList"]["result"][0].update(epmc)
                    elif "api.crossref.org/works/" in url:
                        data["message"].update(cr)
                    return data
            with self.subTest(epmc=epmc, cr=cr):
                rec = self.verify(BadDates(), Record(title=TITLE, doi=DOI, year="2024"))
                self.assertEqual(rec.identity_status, "metadata_conflict")
                build_evidence_cards(rec, load_topic())
                self.assertFalse(any(c["eligible"] for c in rec.evidence))

    def verify(self, client: RegistryClient, record: Record | None = None) -> Record:
        rec = record or Record(title=TITLE, doi=DOI, year="2025", authors=["A Smith"])
        with tempfile.TemporaryDirectory() as directory:
            verify_record(rec, MetadataStore(Path(directory), client))
        return rec

    def test_real_identifier_with_wrong_title_is_quarantined(self):
        rec = self.verify(RegistryClient(), Record(title="Fabricated incredible pantothenate study", doi=DOI))
        self.assertEqual(rec.identity_status, "metadata_conflict")

    def test_matching_metadata_is_verified_and_abstract_is_authoritative(self):
        rec = self.verify(RegistryClient(), Record(title=TITLE, doi=DOI, abstract="invented 999 g/L"))
        self.assertEqual(rec.identity_status, "verified")
        self.assertEqual(rec.verified_abstract, ABSTRACT)
        build_evidence_cards(rec, load_topic())
        self.assertNotIn("999", json.dumps(rec.evidence))

    def test_404_does_not_mean_fabricated(self):
        rec = self.verify(RegistryClient(absent=True))
        self.assertEqual(rec.identity_status, "not_indexed")

    def test_transient_error_stays_unverified(self):
        self.assertEqual(self.verify(RegistryClient(unavailable=True)).identity_status, "unverified")

    def test_retraction_blocks_verified_status(self):
        self.assertEqual(self.verify(RegistryClient(retract=True)).identity_status, "retracted")

    def test_correction_requires_manual_resolution(self):
        self.assertEqual(self.verify(RegistryClient(correction=True)).identity_status, "publication_update")

    def test_notice_delimiters_cannot_disappear_in_normalized_registry_title(self):
        for marked, plain in (("Fiber report [Withdrawn]", "Fiber report withdrawn"),
                              ("撤稿声明：光纤报告", "撤稿声明 光纤报告")):
            with self.subTest(title=marked):
                rec = self.verify(RegistryClient(title=marked), Record(title=plain, doi=DOI))
                self.assertEqual(rec.identity_status, "metadata_conflict")
                self.assertFalse(rec.verified_abstract)
                self.assertIn("通知标记", str(rec.identity_checks))

    def test_direct_update_survives_empty_reverse_lookup_and_incomplete_title(self):
        for title in ([TITLE], None):
            client = RegistryClient()
            get = client.get_json

            def lookup(url):
                data = get(url)
                if "api.crossref.org/works/" in url:
                    data["message"].update({"title": title, "updated-by": [{"DOI": "10.1234/notice", "type": "correction"}]})
                return data

            with patch.object(client, "get_json", lookup):
                rec = self.verify(client)
                self.assertEqual(rec.identity_status, "publication_update")
                direct = next(c for c in rec.identity_checks if c["source"] == "crossref")
                self.assertEqual(direct["notice_dois"], ["10.1234/notice"])
                self.assertEqual(direct["notice_types"], ["correction"])

    def test_update_service_failure_does_not_silently_clear_retraction_risk(self):
        self.assertEqual(self.verify(RegistryClient(updates_fail=True)).identity_status, "verified_updates_unknown")

    def test_invalid_direct_notice_fields_cannot_be_cleared_by_a_valid_empty_reverse_check(self):
        for fields, expected in (
            ({"updated-by": {}}, "verified_updates_unknown"),
            ({"updated-by": [None]}, "verified_updates_unknown"),
            ({"updated-by": [{"type": ""}]}, "verified_updates_unknown"),
            ({"update-to": False}, "verified_updates_unknown"),
            ({"update-to": [{"type": "retraction"}]}, "publication_update"),
            ({"updated-by": [{"type": "retraction"}]}, "retracted"),
            ({"DOI": "10.0000/another"}, "metadata_conflict"),
            ({"updated-by": [], "update-to": []}, "verified"),
        ):
            client = RegistryClient()
            get = client.get_json

            def lookup(url):
                data = get(url)
                if "api.crossref.org/works/" in url:
                    data["message"].update(fields)
                return data

            with self.subTest(fields=fields), patch.object(client, "get_json", lookup):
                self.assertEqual(self.verify(client).identity_status, expected)

    def test_a_broken_author_field_never_hides_a_retraction_in_a_later_row(self):
        for first in (True, False):
            client = RegistryClient()
            get = client.get_json

            def lookup(url):
                data = get(url)
                if "resultList" in data:
                    row, = data["resultList"]["result"]
                    bad = {**row, "authorList": "invalid"}
                    notice = {**row, "pubTypeList": {"pubType": ["Retracted Publication"]}}
                    data["hitCount"] = 2
                    data["resultList"]["result"] = [bad, notice] if first else [row, {**notice, **{"authorList": "invalid"}}]
                return data

            with self.subTest(first=first), patch.object(client, "get_json", lookup):
                rec = self.verify(client)
                self.assertEqual(rec.identity_status, "retracted")
                self.assertTrue(any(c.get("retracted_flag") for c in rec.identity_checks))

    def test_conflicting_med_ids_for_one_doi_do_not_select_an_abstract_by_response_order(self):
        for reverse in (False, True):
            client = RegistryClient()
            get = client.get_json

            def lookup(url):
                data = get(url)
                if "resultList" in data:
                    row, = data["resultList"]["result"]
                    rows = [row, {**row, "id": "456", "abstractText": "A different abstract."}]
                    data["hitCount"] = 2
                    data["resultList"]["result"] = rows[::-1] if reverse else rows
                return data

            with self.subTest(reverse=reverse), patch.object(client, "get_json", lookup):
                rec = self.verify(client)
                self.assertEqual(rec.identity_status, "metadata_conflict")
                self.assertFalse(rec.verified_abstract)
                self.assertTrue(any(c.get("pmids") == ["123", "456"] for c in rec.identity_checks))

    def test_another_registry_match_cannot_clear_an_incomplete_notice_source(self):
        for failure in ("epmc_count", "epmc_nonrecord", "epmc_bad_id", "epmc_missing_source",
                        "epmc_timeout", "epmc_no_exact_match", "crossref_error", "crossref_truncated"):
            client = RegistryClient()
            get = client.get_json

            def lookup(url):
                data = get(url)
                if "api.crossref.org/works/" in url:
                    if failure == "crossref_error":
                        data["status"] = "error"
                        data["message"]["updated-by"] = [{"type": "retraction", "DOI": "10.1234/notice"}]
                    if failure == "crossref_truncated":
                        raise NetworkError("partial", category="incomplete_response")
                if "resultList" in data:
                    row, = data["resultList"]["result"]
                    if failure in {"epmc_count", "epmc_nonrecord"}:
                        row["pubTypeList"] = {"pubType": ["Retracted Publication"]}
                        data["hitCount"] = 2
                        if failure == "epmc_nonrecord":
                            data["resultList"]["result"].append(None)
                    if failure == "epmc_bad_id":
                        row["id"] = "not a PMID"
                    if failure == "epmc_missing_source":
                        row.pop("source")
                    if failure == "epmc_timeout":
                        raise NetworkError("timeout", category="timeout")
                    if failure == "epmc_no_exact_match":
                        row["doi"] = "10.1234/unrelated"
                return data

            with self.subTest(failure=failure), patch.object(client, "get_json", lookup):
                rec = self.verify(client)
                self.assertEqual(rec.identity_status, "verified_updates_unknown")
                self.assertTrue(any(c["source"] == "crossref_updates" and c["status"] == "checked"
                                    for c in rec.identity_checks))
                self.assertTrue(any(c["status"] == "unavailable" for c in rec.identity_checks))
                build_evidence_cards(rec, load_topic())
                self.assertFalse(any(card["eligible"] for card in rec.evidence))

    def test_conflicting_registry_abstracts_never_use_response_order(self):
        for extra, status in (({}, "verified"), ({"abstractText": ""}, "verified"),
                              ({"abstractText": "Different text."}, "metadata_conflict"),
                              ({"id": "PPR56", "source": "PPR", "abstractText": "Preprint text."},
                               "metadata_conflict")):
            for reverse in (False, True):
                client = RegistryClient()
                get = client.get_json

                def lookup(url):
                    data = get(url)
                    if "resultList" in data:
                        item, = data["resultList"]["result"]
                        rows = [item, {**item, **extra}]
                        data.update(hitCount=2, resultList={"result": rows[::-1] if reverse else rows})
                    return data

                with self.subTest(extra=extra, reverse=reverse), patch.object(client, "get_json", lookup):
                    rec = self.verify(client)
                    self.assertEqual(rec.identity_status, status)
                    self.assertEqual(rec.verified_abstract, ABSTRACT if status == "verified" else "")
                    if status == "metadata_conflict":
                        conflict, = [c for c in rec.identity_checks if c["status"] == "conflict"]
                        self.assertEqual(len(conflict["abstract_sha256"]), 2)
                        self.assertNotIn(extra["abstractText"], str(conflict))

    def test_malformed_reverse_updates_cannot_reach_review_ready(self):
        class Client(RegistryClient):
            def __init__(self, response):
                super().__init__()
                self.response = response

            def get_json(self, url):
                if "api.crossref.org/works?" in url:
                    return self.response
                return super().get_json(url)

        retraction = {"update-to": [{"DOI": DOI, "type": "retraction"}]}
        invalid_messages = [
            {"total-results": 0, "items": [], "errorMessage": "temporary failure"},
            {"total-results": 0, "items": [], "updated-by": [{"DOI": DOI, "type": "correction"}]},
            {"total-results": 0, "items": [], **retraction},
            {"total-results": "unknown", "items": []},
            {"total-results": "0", "items": []},
            {"total-results": True, "items": []},
            {"total-results": -1, "items": []},
            {"total-results": 0, "items": [retraction]},
            {"total-results": 1, "items": []},
            {"total-results": 1, "items": ["not a notice"]},
            {"total-results": 1, "items": [{"update-to": "invalid"}]},
            {"total-results": 1, "items": [{"update-to": ["invalid"]}]},
            {"total-results": 1, "items": [{}]},
            {"total-results": 1, "items": [{"update-to": []}]},
            {"total-results": 1, "items": [{"update-to": [{}]}]},
            {"total-results": 1, "items": [{"update-to": [{"DOI": DOI, "type": None}]}]},
            {"total-results": 1, "items": [{"update-to": [{"DOI": "10.1234/different", "type": "correction"}]}]},
        ]
        topic = load_topic()
        for message in invalid_messages:
            with self.subTest(message=message), tempfile.TemporaryDirectory() as directory:
                rec = Record(title=TITLE, doi=DOI, year="2025", authors=["A Smith"])
                events = verify_record(rec, MetadataStore(Path(directory) / "cache", Client({"message": message})))
                self.assertEqual(rec.identity_status, "verified_updates_unknown")
                self.assertEqual(events[0].status, "rejected")
                self.assertEqual(next(c for c in rec.identity_checks if c["source"] == "crossref_updates")["status"], "unavailable")
                classify_and_score(rec, topic)
                build_evidence_cards(rec, topic)
                self.assertTrue(rec.evidence)
                self.assertTrue(all(not card["eligible"] for card in rec.evidence))
                review = review_template([rec], topic)
                review["decisions"][0].update(
                    decision="include", reviewer="Test reviewer", reason="Synthetic test",
                    claims=[{"kind": "qualitative", "text": "The study concerns microbial production.",
                             "evidence_ids": [rec.evidence[0]["id"]]}])
                path = Path(directory) / "review.json"
                path.write_text(json.dumps(review), encoding="utf-8")
                self.assertEqual(apply_review_decisions([rec], topic, path), [])
                self.assertEqual(rec.review_status, "blocked_identity")

    def test_notices_keep_correct_doi_and_type_pairs_for_the_requested_work_only(self):
        client = RegistryClient()
        get = client.get_json
        orphan = {"type": "expression_of_concern"}
        z = {"DOI": "10.1234/z", "type": "correction"}
        a = {"DOI": "10.1234/a", "type": "retraction"}

        def lookup(url):
            data = get(url)
            if "works?" in url:
                data["message"] = {"total-results": 2, "items": [
                    {"DOI": "10.1234/z", "update-to": [
                        {"DOI": DOI, "type": "correction"}, {"DOI": DOI, "type": "correction"},
                        {"DOI": "10.1234/unrelated", "type": "retraction"}]},
                    {"DOI": "10.1234/a", "update-to": [{"DOI": DOI, "type": "retraction"}]},
                ]}
            elif "works/" in url:
                data["message"]["updated-by"] = [z, z, orphan, a]
            return data

        with patch.object(client, "get_json", lookup):
            rec = self.verify(client)
        self.assertEqual(rec.identity_status, "retracted")
        direct, reverse = rec.identity_checks[:2]
        expected = [{"doi": a["DOI"], "type": a["type"]}, {"doi": z["DOI"], "type": z["type"]}]
        self.assertCountEqual(direct["notice_pairs"], expected + [{"doi": "", "type": orphan["type"]}])
        self.assertCountEqual(reverse["notice_pairs"], expected)
        self.assertEqual(reverse["notice_count"], 2)

    def test_registry_errors_cannot_turn_plausible_counts_into_verification(self):
        for endpoint, source in (("works?", "crossref_updates"), ("works/", "crossref"), ("europepmc", "europepmc")):
            for error in ({"errorCode": "timeout"}, {"errorMessage": "service busy"},
                          {"errors": ["incomplete"]}, {"status": "error"}):
                client = RegistryClient()
                get = client.get_json

                def lookup(url):
                    if endpoint not in url:
                        return get(url)
                    data = {"hitCount": 0, "resultList": {"result": []}} if endpoint == "europepmc" else get(url)
                    return {**data, **error}

                with self.subTest(source=source, error=error), patch.object(client, "get_json", lookup):
                    rec = self.verify(client)
                    self.assertEqual(rec.identity_status, "verified_updates_unknown")
                    check, = [item for item in rec.identity_checks if item["source"] == source]
                    self.assertEqual(check["status"], "unavailable")
                    self.assertNotIn("service busy", check["reason"])

    def test_inner_registry_errors_and_misplaced_notices_are_not_clean_results(self):
        errors = [{"errorCode": "timeout"}, {"errorMessage": "service busy"},
                  {"error": "retry"}, {"errors": ["incomplete"]}, {"status": "failure"}]
        notice = [{"DOI": DOI, "type": "retraction"}]
        for endpoint, source in (("works?", "crossref_updates"), ("works/", "crossref"),
                                 ("europepmc", "europepmc")):
            fields = (({"updated-by": notice}, {"update-to": notice}, {"items": notice})
                      if endpoint != "europepmc" else ({"result": notice}, {"commentCorrectionList": notice}))
            cases = [("inner", x) for x in errors] + [("outer", x) for x in fields]
            if endpoint == "europepmc":
                cases += [("inner", {"commentCorrectionList": notice}), ("item", errors[1])]
            for layer, delta in cases:
                client = RegistryClient()
                get = client.get_json

                def lookup(url):
                    data = get(url)
                    if endpoint not in url:
                        return data
                    if endpoint == "europepmc" and layer != "item":
                        data = {"hitCount": 0, "resultList": {"result": []}}
                    part = data["resultList" if endpoint == "europepmc" else "message"]
                    if layer == "outer":
                        part = data
                    elif layer == "item":
                        part = part["result"][0]
                    part.update(delta)
                    return data

                with self.subTest(source=source, layer=layer, field=next(iter(delta))), \
                        patch.object(client, "get_json", lookup):
                    rec = self.verify(client)
                    self.assertEqual(rec.identity_status, "verified_updates_unknown")
                    check, = [c for c in rec.identity_checks if c["source"] == source]
                    self.assertEqual((check["status"], check["failure_category"]), ("unavailable", "invalid_response"))
                    self.assertNotIn("service busy", str(rec.identity_checks))

    def test_a_failed_inner_notice_list_blocks_approval_without_hiding_a_known_retraction(self):
        for container, key in (("commentCorrectionList", "commentCorrection"), ("pubTypeList", "pubType")):
            for retract in (False, True):
                client = RegistryClient()
                get = client.get_json

                def lookup(url):
                    data = get(url)
                    if "europepmc" in url:
                        item = data["resultList"]["result"][0]
                        signal = {"type": "Retraction in"} if key == "commentCorrection" else "Retracted Publication"
                        item[container] = {key: [signal] if retract else [], "errorMessage": "private error"}
                    return data

                with self.subTest(container=container, retract=retract), patch.object(client, "get_json", lookup):
                    rec = self.verify(client)
                    self.assertEqual(rec.identity_status, "retracted" if retract else "verified_updates_unknown")
                    self.assertFalse(rec.identity_checks[-1]["notice_fields_complete"])
                    self.assertNotIn("private error", str(rec.identity_checks))

    def test_partial_responses_preserve_a_linked_retraction_without_reporting_success(self):
        for endpoint, source in (("works?", "crossref_updates"), ("works/", "crossref"),
                                 ("europepmc", "europepmc")):
            client = RegistryClient(retract=endpoint == "works?")
            get = client.get_json

            def lookup(url):
                data = get(url)
                if endpoint not in url:
                    return data
                result = data["resultList" if endpoint == "europepmc" else "message"]
                result["error"] = "incomplete payload"
                if endpoint == "works/":
                    result["updated-by"] = [{"DOI": "10.1234/notice", "type": "retraction"}]
                elif endpoint == "works?":
                    result["items"][0]["DOI"] = "10.1234/notice"
                else:
                    result["result"][0]["commentCorrectionList"] = {
                        "commentCorrection": [{"type": "Retraction in", "id": "356", "source": "MED"}]}
                return data

            with self.subTest(endpoint=endpoint), patch.object(client, "get_json", lookup):
                rec = self.verify(client)
                self.assertEqual(rec.identity_status, "retracted")
                check, = [c for c in rec.identity_checks if c["source"] == source]
                self.assertEqual(check["status"], "unavailable")
                if endpoint == "europepmc":
                    self.assertEqual(check["publication_links"][0]["pmid"], "356")
                    self.assertFalse(rec.verified_abstract)
                else:
                    self.assertEqual(check["notice_dois"], ["10.1234/notice"])
                self.assertNotIn("incomplete payload", str(rec.identity_checks))

    def test_valid_reverse_updates_preserve_existing_decisions(self):
        for options, expected in (({}, "verified"), ({"retract": True}, "retracted"),
                                  ({"correction": True}, "publication_update")):
            with self.subTest(options=options):
                rec = self.verify(RegistryClient(**options))
                self.assertEqual(rec.identity_status, expected)
                self.assertEqual(next(c for c in rec.identity_checks if c["source"] == "crossref_updates")["status"], "checked")

    def test_reverse_update_targets_distinguish_literal_percent_from_url_encoding(self):
        target = "10.1234/part%23b"
        for attached, expected in (("https://doi.org/10.1234/part%2523B", "retracted"),
                                   ("https://doi.org/10.1234/part%23B", "verified_updates_unknown"),
                                   ("10.1234/part#b", "verified_updates_unknown")):
            client = RegistryClient()
            seen = []

            def lookup(url):
                seen.append(url)
                if "works?" in url:
                    return {"message": {"total-results": 1, "items": [
                        {"DOI": "10.1234/notice", "update-to": [{"DOI": attached, "type": "retraction"}]}]}}
                if "works/" in url:
                    return {"message": {"DOI": target, "title": ["Synthetic optical instruments"]}}
                return {"hitCount": 0, "resultList": {"result": []}}

            with self.subTest(attached=attached), patch.object(client, "get_json", lookup):
                rec = self.verify(client, Record(title="Synthetic optical instruments", doi=target))
                self.assertEqual(rec.identity_status, expected)
                self.assertEqual(len(seen), 3)
                self.assertTrue(all("part%2523b" in url for url in seen))
                self.assertEqual(rec.identity_checks[1]["checked_doi"], target)

    def test_crossref_zero_notices_over_incomplete_transport_are_not_verification(self):
        from tests.test_net import FakeResponse

        for mode in ("206", "truncated", "complete"):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as directory:
                registry = RegistryClient()

                class Opener:
                    def open(self, request, timeout):
                        url = request.full_url
                        body = json.dumps(registry.get_json(url)).encode()
                        response = FakeResponse(body, url=url, content_length=len(body))
                        if "api.crossref.org/works?" in url:
                            if mode == "206":
                                response.status = 206
                            elif mode == "truncated":
                                response.headers["Content-Length"] = str(len(body) + 1)
                        return response

                client = HttpClient(email="", retries=0, opener=Opener(), sleeper=lambda s: None)
                store = MetadataStore(Path(directory), client)
                row = Record(title=TITLE, doi=DOI, year="2025", authors=["A Smith"])
                verify_record(row, store)
                complete = mode == "complete"
                self.assertEqual(row.identity_status, "verified" if complete else "verified_updates_unknown")
                self.assertEqual(any("api.crossref.org/works?" in json.loads(p.read_bytes())["url"]
                                     for p in Path(directory).rglob("*.json")), complete)
                build_evidence_cards(row, load_topic())
                self.assertEqual(any(c["eligible"] for c in row.evidence), complete)

    def test_year_mismatch_is_not_silently_overwritten(self):
        self.assertEqual(self.verify(RegistryClient(), Record(title=TITLE, doi=DOI, year="1995")).identity_status, "metadata_conflict")

    def test_mismatched_pmid_is_detected(self):
        self.assertEqual(self.verify(RegistryClient(), Record(title=TITLE, doi=DOI, pmid="999")).identity_status, "metadata_conflict")

    def test_no_identifiers_never_verified_by_title_search(self):
        client = RegistryClient()
        self.assertEqual(self.verify(client, Record(title=TITLE)).identity_status, "unverified")
        self.assertEqual(client.calls, 0)

    def test_invalid_pmid_is_not_query_injection(self):
        client = RegistryClient()
        self.assertEqual(self.verify(client, Record(title=TITLE, pmid="1 OR *")).identity_status, "invalid_identifier")
        self.assertEqual(client.calls, 0)


class CacheTests(unittest.TestCase):
    def test_cache_offline_replay_and_tamper_rejection(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            client = RegistryClient()
            live = MetadataStore(root, client)
            url = "https://api.crossref.org/works/10.1234%2Ftest-work"
            data, _ = live.get(url)
            offline = MetadataStore(root, client, offline=True)
            self.assertEqual(offline.get(url)[0], data)
            self.assertEqual(client.calls, 1)
            path = next(root.glob("*.json"))
            snapshot = json.loads(path.read_text())
            snapshot["data"]["message"]["title"] = ["tampered"]
            path.write_text(json.dumps(snapshot), encoding="utf-8")
            with self.assertRaises(NetworkError):
                MetadataStore(root, client, offline=True).get(url)

    def test_expired_cache_cannot_verify_offline(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            url = "https://api.crossref.org/works/10.1234%2Ftest-work"
            MetadataStore(root, RegistryClient()).get(url)
            path = next(root.glob("*.json"))
            data = json.loads(path.read_text())
            data["fetched_at_utc"] = (datetime.now(timezone.utc) - timedelta(days=8)).isoformat()
            path.write_text(json.dumps(data), encoding="utf-8")
            with self.assertRaises(NetworkError):
                MetadataStore(root, RegistryClient(), offline=True).get(url)


class TopicAndDedupTests(unittest.TestCase):
    def test_switch_topics_without_global_state_or_glutathione_blacklist(self):
        for topic_name, product, host in [("pantothenate", "pantothenate", "Escherichia coli"),
                                         ("lysine", "lysine", "Corynebacterium glutamicum"),
                                         ("glutathione", "glutathione", "Saccharomyces cerevisiae")]:
            rec = Record(title=f"Metabolic engineering of {host} for {product} production")
            classify_and_score(rec, load_topic(topic_name))
            self.assertEqual(rec.relevance_status, "direct_candidate")
            self.assertEqual(rec.topic_id, topic_name)
        classify_and_score(rec, load_topic("lysine"))
        self.assertEqual(rec.relevance_status, "out_of_scope")

    def test_phrase_boundaries_and_nonlatin_titles(self):
        self.assertFalse(contains_term("pantothenic acidification", "pantothenic acid"))
        self.assertNotEqual(title_key("微生物泛酸生产"), title_key("微生物赖氨酸生产"))
        self.assertNotEqual(title_key("word " * 250 + "A"), title_key("word " * 250 + "B"))

    def test_doi_normalization_does_not_extract_from_garbage_or_truncate_legacy(self):
        self.assertEqual(norm_doi("garbage 10.1234/foo"), "")
        self.assertEqual(norm_doi("10.1002/(SICI)123<1::AID-X>3.0.CO;2-1"), "10.1002/(sici)123<1::aid-x>3.0.co;2-1")

    def test_same_doi_different_title_preserved_and_inputs_unchanged(self):
        items = [Record(title=TITLE, doi=DOI), Record(title="Different work", doi=DOI)]
        before = copy.deepcopy(items)
        result = merge_records(items)
        self.assertEqual(len(result), 2)
        self.assertTrue(all(r.processing_warnings for r in result))
        self.assertEqual(items, before)
        self.assertEqual(result, merge_records(list(reversed(items))))

    def test_title_only_ambiguous_identifiers_stay_separate(self):
        items = [Record(title=TITLE, doi=DOI), Record(title=TITLE)]
        self.assertEqual(len(merge_records(items)), 2)

    def test_pdf_name_collision_and_length(self):
        self.assertNotEqual(safe_pdf_name(Record(title=TITLE, doi="10.1234/a:b")),
                            safe_pdf_name(Record(title=TITLE, doi="10.1234/a_b")))
        self.assertLess(len(safe_pdf_name(Record(title=TITLE, doi="10.1234/" + "a" * 400))), 160)

    def test_gene_mention_does_not_become_intervention(self):
        rec = Record(title=TITLE, abstract="PanC was not overexpressed. Glucose reached 80 g/L and pantothenate reached 2 g/L.")
        extract_evidence(rec)
        self.assertNotIn("强化 PanC", rec.method_result_cn)
        self.assertNotIn("80", rec.final_yield)
        self.assertNotIn("2 g/L", rec.final_yield)

    def test_results_repeated_heading_keeps_both_pages_and_stops_at_methods(self):
        text = "Results\n" + ABSTRACT * 2 + "\n[[PAGE 2]]\nResults\n" + ABSTRACT + "\nMethods\nnot evidence"
        result = extract_results_like(text)
        self.assertEqual(result.count(ABSTRACT), 3)
        self.assertNotIn("not evidence", result)

    def test_nonbreaking_spaces_in_pdf_results_heading(self):
        text = "Introduction\ntext\nResults and\u00a0discussion\n" + ABSTRACT + "\nReferences\nnot evidence"
        self.assertIn(ABSTRACT, extract_results_like(text))
        self.assertNotIn("not evidence", extract_results_like(text))

    def test_pdf_doi_typographic_dash_can_match_without_relaxing_title(self):
        rec = Record(title=TITLE, doi=DOI)
        self.assertTrue(pdf_matches_record(rec, TITLE + "\n" + DOI.replace("-", "–")))
        self.assertFalse(pdf_matches_record(Record(title="Another distinct paper with a sufficiently long title", doi=DOI), TITLE + "\n" + DOI))


class ReviewGateTests(unittest.TestCase):
    def test_existing_verified_label_cannot_override_a_later_input_conflict(self):
        from litsearch.models import IDENTIFIER_CONFLICT, MERGED_CITATION_CONFLICT

        for restriction in (IDENTIFIER_CONFLICT, MERGED_CITATION_CONFLICT):
            self.rec.processing_warnings = [restriction]
            self.assertFalse(apply_review_decisions([self.rec], self.topic, payload=self.payload))
            self.assertEqual(self.rec.review_status, "blocked_identity")
            build_evidence_cards(self.rec, self.topic)
            self.assertTrue(self.rec.evidence)
            self.assertFalse(any(card["eligible"] for card in self.rec.evidence))

    def setUp(self):
        self.topic = load_topic()
        self.rec = Record(title=TITLE, doi=DOI, identity_status="verified", verified_abstract=ABSTRACT)
        classify_and_score(self.rec, self.topic)
        build_evidence_cards(self.rec, self.topic)
        self.payload = review_template([self.rec], self.topic)
        self.payload["decisions"][0].update(decision="include", reviewer="Test reviewer", reason="Target production studied",
                                            claims=[{"kind": "qualitative", "text": "The study concerns microbial pantothenate production.",
                                                     "evidence_ids": [self.rec.evidence[0]["id"]]}])

    def apply(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "decisions.json"
            path.write_text(json.dumps(self.payload), encoding="utf-8")
            return apply_review_decisions([self.rec], self.topic, path)

    def test_approved_evidence_requires_explicit_human_decision(self):
        self.assertEqual(apply_review_decisions([self.rec], self.topic, None), [])
        self.assertEqual(len(self.apply()), 1)
        self.assertEqual(self.rec.review_status, "approved")

    def test_invalid_evidence_id_blocked(self):
        self.payload["decisions"][0]["claims"][0]["evidence_ids"] = ["invented"]
        self.assertEqual(self.apply(), [])
        self.assertEqual(self.rec.review_status, "blocked_evidence")

    def test_review_cannot_override_identity_conflict(self):
        self.rec.identity_status = "metadata_conflict"
        self.assertEqual(self.apply(), [])
        self.assertEqual(self.rec.review_status, "blocked_identity")

    def test_cross_topic_decision_rejected(self):
        self.payload["topic_hash"] = load_topic("lysine").fingerprint
        with self.assertRaises(ValueError):
            self.apply()

    def test_stale_record_decision_rejected(self):
        self.rec.abstract = "changed imported abstract"
        with self.assertRaises(ValueError):
            self.apply()

    def test_quantitative_claim_requires_context_and_metric(self):
        self.payload["decisions"][0]["claims"][0]["kind"] = "quantitative"
        with self.assertRaises(ValueError):
            self.apply()

    def test_numeric_claim_cannot_disguise_as_qualitative(self):
        self.payload["decisions"][0]["claims"][0]["text"] = "Pantothenate reached 12 g/L."
        with self.assertRaises(ValueError):
            self.apply()

    def test_quantitative_claim_with_explicit_context_can_be_reviewed(self):
        claim = self.payload["decisions"][0]["claims"][0]
        claim.update(kind="quantitative", text="Pantothenate titer was 12 g/L.", context={
            "product": "pantothenate", "host": "Escherichia coli", "strain": "not_reported",
            "intervention": "engineered", "comparator": "not_reported", "cultivation": "batch fermentation",
            "medium": "not_reported", "metric": "titer", "value": "12", "unit": "g/L", "time": "not_reported",
            "scale": "not_reported", "limitations": "Synthetic fixture; abstract-only assertion, not a real finding"})
        self.assertEqual(len(self.apply()), 1)

    def test_role_prevents_review_from_becoming_primary_experiment(self):
        self.rec.relevance_status = "background_review"
        self.assertEqual(self.apply(), [])
        self.assertEqual(self.rec.review_status, "blocked_document_type")

    def test_supplement_pdf_is_not_parent_paper(self):
        text = "[[PAGE 1]]\nSupporting information\n" + TITLE + "\n" + DOI
        self.assertFalse(pdf_matches_record(self.rec, text))

    def test_imported_verified_flag_and_excerpt_are_not_trusted(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "records.json"
            self.rec.results_excerpt = "fake result"
            path.write_text(json.dumps([self.rec.to_dict()]), encoding="utf-8")
            loaded = _load_records(path)[0]
            self.assertEqual(loaded.identity_status, "unverified")
            self.assertFalse(loaded.results_excerpt)
            self.assertFalse(loaded.evidence)

    def test_doi_in_references_cannot_authenticate_wrong_pdf(self):
        text = "[[PAGE 1]]\nUnrelated study\n" + "irrelevant text " * 200 + f"\nReferences\n{TITLE}\n{DOI}"
        self.assertFalse(pdf_matches_record(self.rec, text))


class PaginationAndSecurityTests(unittest.TestCase):
    def test_epmc_pagination_and_cap_are_reported(self):
        class Client:
            calls = 0
            def get_json(self, url):
                self.calls += 1
                return {"hitCount": 5, "nextCursorMark": str(self.calls), "resultList": {"result": [
                    {"id": str(self.calls), "source": "MED", "title": TITLE}]}}
        client, events = Client(), []
        result = fetch_europepmc(2, client=client, topic=load_topic(), events=events, sleeper=lambda _: None)
        self.assertEqual(len(result), 2)
        self.assertEqual(events[-1].status, "truncated")

    def test_epmc_hitcount_changes_fail_before_second_batch(self):
        first = {"id": "1", "source": "MED", "title": "First"}
        second = {"id": "2", "source": "MED", "title": "Second"}
        for changed_total in (1, 3):
            with self.subTest(changed_total=changed_total):
                class Client:
                    def __init__(self):
                        self.pages = iter([
                            {"hitCount": 2, "nextCursorMark": "next", "resultList": {"result": [first]}},
                            {"hitCount": changed_total, "nextCursorMark": "last", "resultList": {"result": [second]}},
                        ])
                    def get_json(self, url):
                        return next(self.pages)
                events, batches = [], []
                with self.assertRaisesRegex(ValueError, f"initial=2; current={changed_total}; retrieved=1"):
                    fetch_europepmc(10, client=Client(), topic=load_topic(), events=events,
                                    on_batch=batches.append, sleeper=lambda _: None)
                self.assertEqual([[record.title for record in batch] for batch in batches], [["First"]])
                self.assertEqual([(event.stage, event.status) for event in events], [("search_coverage", "failed")])

    def test_epmc_stable_hitcount_zero_and_budget(self):
        class Client:
            def __init__(self, pages):
                self.pages = iter(pages)
            def get_json(self, url):
                return next(self.pages)
        def result(total, rows, cursor="next"):
            return {"hitCount": total, "nextCursorMark": cursor, "resultList": {"result": rows}}
        first = {"id": "1", "source": "MED", "title": "First"}
        second = {"id": "2", "source": "MED", "title": "Second"}
        for pages, limit, expected, status in (
                ([result(0, [])], 10, [], "success"),
                ([result(2, [first]), result(2, [second], "last")], 10, ["First", "Second"], "success"),
                ([result(2, [first])], 1, ["First"], "truncated")):
            with self.subTest(expected=expected):
                events = []
                records = fetch_europepmc(limit, client=Client(pages), topic=load_topic(), events=events,
                                          sleeper=lambda _: None)
                self.assertEqual([record.title for record in records], expected)
                self.assertEqual(events[-1].status, status)

    def test_epmc_loop_is_failure_not_success(self):
        class Client:
            def get_json(self, url):
                return {"hitCount": 5, "nextCursorMark": "*", "resultList": {"result": [
                    {"id": "1", "source": "MED", "title": TITLE}]}}
        with self.assertRaises(ValueError):
            fetch_europepmc(5, client=Client(), topic=load_topic(), events=[])

    def test_dns_alias_or_numeric_host_resolving_local_is_blocked_before_connect(self):
        entries = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 80))]
        with patch("litsearch.net.socket.getaddrinfo", return_value=entries), patch("litsearch.net.socket.socket") as sock:
            with self.assertRaises(NetworkError):
                _public_connection(("2130706433", 80))
            sock.assert_not_called()

    def test_dns_rebinding_uses_same_resolved_ip(self):
        entries = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("1.1.1.1", 443))]
        with patch("litsearch.net.socket.getaddrinfo", return_value=entries) as resolve, patch("litsearch.net.socket.socket") as sock:
            _public_connection(("public.test", 443))
            resolve.assert_called_once()
            sock.return_value.connect.assert_called_once_with(("1.1.1.1", 443))

    def test_audit_does_not_leak_key_or_email(self):
        event = AuditEvent("network", "failed", "failed", url="https://example.org/a?api_key=secret&email=private@example.org")
        self.assertNotIn("secret", json.dumps(event.to_dict()))
        self.assertNotIn("private@", json.dumps(event.to_dict()))

    def test_markdown_and_excel_injections_are_literal(self):
        self.assertNotIn("![x](", _md_text("![x](https://evil.invalid/pixel)"))
        self.assertEqual(excel_safe("\x00=1+1"), "'=1+1")

    def test_schema_rejects_malformed_scalar_and_array_elements(self):
        for value in ({"title": TITLE, "doi": []}, {"title": TITLE, "authors": [42]},
                      {"title": TITLE, "results_pages": [True]}, {"title": TITLE, "relevance_score": True}):
            with self.assertRaises(ValueError):
                Record.from_dict(value)

    def test_nonempty_output_is_not_overwritten(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "important.txt").write_text("keep")
            args = build_parser().parse_args(["--out-dir", str(root)])
            with self.assertRaisesRegex(ValueError, "输出目录"):
                run(args)
            self.assertEqual((root / "important.txt").read_text(), "keep")


if __name__ == "__main__":
    unittest.main()
