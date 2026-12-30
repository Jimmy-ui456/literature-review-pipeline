"""Synthetic publication identities. The same DOI and title must not hide contradictions."""
from __future__ import annotations

import tempfile
import unittest
from itertools import permutations
from pathlib import Path

from litsearch.core import merge_records
from litsearch.evidence import build_evidence_cards
from litsearch.models import Record
from litsearch.review_queue import _check_issues
from litsearch.topics import keyword_topic
from litsearch.verification import MetadataStore, verify_record

TITLE = "Optical fiber measurements in reference materials"
DOI = "10.1234/identity-check"


def crossref(given="Alice", family="Example"):
    return {"given": given, "family": family}


def indexed(given="Alice", family="Example"):
    letters = "".join(w[0] for w in given.split())
    return {"firstName": given, "lastName": family, "fullName": f"{family} {letters}", "initials": letters}


class Registry:
    def __init__(self):
        self.work = {"DOI": DOI, "title": [TITLE], "author": [crossref()], "issued": {"date-parts": [[2025]]}}
        self.article = {"source": "MED", "id": "321", "title": TITLE, "doi": DOI, "pubYear": "2025",
                        "authorList": {"author": [indexed()]},
                        "abstractText": "The study compares optical fiber measurements on reference materials."}
        self.updates = {"total-results": 0, "items": []}
        self.requests = []

    def get_json(self, url):
        self.requests.append(url)
        if "api.crossref.org/works?" in url:
            return {"message": self.updates}
        if "api.crossref.org/works/" in url:
            return {"message": self.work}
        return {"hitCount": 1, "resultList": {"result": [self.article]}}


class AuthorChecks(unittest.TestCase):
    def check(self, service, authors=(), *, identifier="doi"):
        row = Record(title=TITLE, authors=list(authors), **{identifier: DOI if identifier == "doi" else "321"})
        with tempfile.TemporaryDirectory() as tmp:
            verify_record(row, MetadataStore(Path(tmp), service))
        return row

    def blocked(self, row, field):
        self.assertEqual(row.identity_status, "metadata_conflict")
        self.assertEqual(row.verified_abstract, "")
        self.assertIn(field, _check_issues(row))
        build_evidence_cards(row, keyword_topic(["optical fiber"]))
        self.assertFalse(any(c["eligible"] for c in row.evidence))

    def test_sparse_input_cannot_hide_a_different_author(self):
        for identifier in ("doi", "pmid"):
            for other in (indexed("Alice", "Other"), indexed("Bob"), indexed("Anna"), indexed("Bob", "Other")):
                with self.subTest(other=other, identifier=identifier):
                    client = Registry()
                    client.article["authorList"]["author"] = [other]
                    row = self.check(client, identifier=identifier)
                    self.blocked(row, "作者")
                    self.assertIn("来源间对照", _check_issues(row))

    def test_an_unrelated_lead_author_cannot_borrow_a_shared_coauthor(self):
        client = Registry()
        client.work["author"].append(crossref("Ben", "Peer"))
        client.article["authorList"]["author"] = [indexed("Chao", "Test"), indexed("Ben", "Peer")]
        self.blocked(self.check(client), "作者")
        for wrong in ("Alice Other", "B Example", "Anna Example", "Example, Anna"):
            with self.subTest(wrong=wrong):
                self.blocked(self.check(Registry(), [wrong]), "作者")

    def test_initials_are_supported_without_turning_two_full_names_into_the_same_person(self):
        for given, family, spelling in [
            ("Yi", "Li", "Li Y"), ("Yi", "Li", "Yi Li"), ("Yi", "Li", "Li, Yi"),
            ("Yu", "Wu", "Wu, Yu"), ("Alice", "Example", "Example, A."),
            ("Amy June", "Example", "Example AJ"), ("Amy June", "Example", "A.J. Example"),
            ("Mira", "van den Berg", "van den Berg M"),
        ]:
            with self.subTest(spelling=spelling):
                client = Registry()
                client.work["author"] = [crossref(given, family)]
                client.article["authorList"]["author"] = [indexed(given, family)]
                row = self.check(client, [spelling])
                self.assertEqual(row.identity_status, "verified")
                self.assertEqual(row.authors, [spelling])
        client = Registry()
        client.work["author"] = [crossref("Yu", "Wu")]
        client.article["authorList"]["author"] = [indexed("Yu", "Wu")]
        for wrong in ("Wu YY", "Wu, Yi", "Yu Li", "Li Y", "Y", "Wu"):
            self.blocked(self.check(client, [wrong]), "作者")

    def test_collective_and_short_literal_names_are_not_matched_by_shared_words(self):
        for left, right, expected in [
            ("Materials Working Group", "Materials Working Group", "verified"),
            ("Glass Working Group", "Optics Working Group", "metadata_conflict"),
            ("吴明", "吴明", "verified"), ("吴明", "吴铭", "metadata_conflict"),
        ]:
            with self.subTest(right=right):
                client = Registry()
                client.work["author"] = [{"name": left}]
                client.article["authorList"]["author"] = [{"collectiveName": right}]
                self.assertEqual(self.check(client, [left]).identity_status, expected)

    def test_years_must_be_compatible_even_without_an_input_year(self):
        client = Registry()
        client.article["pubYear"] = "2022"
        client.article["firstIndexDate"] = "2025-04-05"
        self.blocked(self.check(client), "年份")
        client.article.update(pubYear="2026", electronicPublicationDate="2025-12-20")
        self.assertEqual(self.check(client).identity_status, "verified")
        client.work.pop("issued")
        self.assertEqual(self.check(client).identity_status, "verified")

    def test_malformed_names_never_certify_an_identity_or_hide_a_retraction(self):
        for bad in ("array", "object", "list", "missing"):
            with self.subTest(bad=bad):
                client = Registry()
                if bad == "array":
                    client.work["author"][0]["family"] = ["Example"]
                elif bad == "object":
                    client.article["authorList"]["author"][0]["firstName"] = {"a": "Alice"}
                elif bad == "list":
                    client.article["authorList"]["author"].append("Example B")
                else:
                    client.work["author"] = [{}]
                row = self.check(client)
                self.assertNotEqual(row.identity_status, "verified")
                self.assertTrue(any(c.get("failure_category") == "invalid_response" for c in row.identity_checks))
                client.updates = {"total-results": 1, "items": [{"update-to": [{"DOI": DOI, "type": "retraction"}]}]}
                self.assertEqual(self.check(client).identity_status, "retracted")

    def test_preserve_a_clean_match_when_one_source_omits_authors(self):
        client = Registry()
        client.article.pop("authorList")
        self.assertEqual(self.check(client, ["A. Example"]).identity_status, "verified")
        client.work.pop("author")
        self.assertEqual(self.check(client).identity_status, "verified")

    def test_a_shared_coauthor_cannot_join_incompatible_first_authors_before_checks(self):
        def entry(name, doi=DOI):
            return Record(title=TITLE, year="2025", doi=doi, authors=[name, "Cora Peer"] if name else [],
                          source_ids=[name or "sparse"])

        original = entry("Alice Example")
        for name in ("Bob Other", "Anna Example", "Alice Other"):
            for order in permutations([original, entry(name), entry("")]):
                with self.subTest(first=name, order=[r.source_ids for r in order]):
                    group = merge_records(order)
                    self.assertEqual(len(group), 3)
                    self.assertTrue(all(r.input_conflicts and r.identity_status == "metadata_conflict" for r in group))
                    self.assertTrue(all(len(r.source_ids) == 1 for r in group))
            for order in permutations([original, entry(name, "")]):
                group = merge_records(order)
                self.assertEqual(len(group), 2)
                self.assertFalse(any(r.input_conflicts for r in group))
                self.assertEqual(next(r for r in group if not r.doi).authors[0], name)
        for name in ("Example, Alice", "Example, A.", "Alice Example"):
            group = merge_records([original, entry(name)])
            self.assertEqual(len(group), 1)
            self.assertFalse(group[0].input_conflicts)

    def test_an_expanded_short_given_name_is_not_a_block_of_initials(self):
        client = Registry()
        client.work["author"] = [crossref("Yara Isabel", "Wu")]
        client.article["authorList"]["author"] = [indexed("Yara Isabel", "Wu")]
        self.assertEqual(self.check(client, ["Wu YI"]).identity_status, "verified")
        for spelling in ("Wu Yi", "Yi Wu", "Wu, Yi"):
            self.blocked(self.check(client, [spelling]), "作者")

    def test_complete_reordered_lists_remain_together_but_cannot_be_approved(self):
        byline = ["Alice Example", "Cora Peer"]
        for doi in (DOI, ""):
            rows = [Record(TITLE, doi=DOI, year="2025", authors=byline),
                    Record(TITLE, doi=doi, year="2025", authors=byline[::-1])]
            for order in permutations(rows):
                record, = merge_records(order)
                self.assertIn("首位作者", _check_issues(record))
                record = Record.from_dict(record.to_dict())
                record.clear_derived_fields()
                with tempfile.TemporaryDirectory() as folder:
                    verify_record(record, MetadataStore(Path(folder), Registry()))
                self.blocked(record, "首位作者")

    def test_contradictory_family_name_cannot_be_hidden_behind_a_display_name(self):
        client = Registry()
        client.article["authorList"]["author"][0]["fullName"] = "Other B"
        row = self.check(client)
        self.assertNotEqual(row.identity_status, "verified")
        self.assertTrue(any(c.get("failure_category") == "invalid_response" for c in row.identity_checks))

    def test_displayed_name_and_initials_cannot_override_contradictory_given_names(self):
        for fields in ({"fullName": "Example B"}, {"fullName": "Example Anna"},
                       {"initials": "B", "fullName": "Example B"}, {"initials": "B"},
                       {"firstName": "", "fullName": "Example B", "initials": "A"}):
            with self.subTest(fields=fields):
                client = Registry()
                client.article["authorList"]["author"][0].update(fields)
                row = self.check(client, ["Alice Example"])
                self.assertNotEqual(row.identity_status, "verified")
                self.assertTrue(any(c.get("failure_category") == "invalid_response" for c in row.identity_checks))

    def test_indexed_forms_may_include_a_suffix_and_non_ascii_initials(self):
        for given, spelling, letters in (("İlçim", "Example İ", "İ"),
                                         ("Kenneth C", "Example KC Jr", "KC"),
                                         ("Xin'an", "Example X", "X")):
            with self.subTest(given=given):
                client = Registry()
                client.work["author"] = [crossref(given)]
                client.article["authorList"]["author"] = [
                    dict(indexed(given), initials=letters, fullName=spelling)]
                self.assertEqual(self.check(client).identity_status, "verified")

    def test_a_structured_chinese_name_can_have_no_space_between_family_and_given(self):
        client = Registry()
        client.work["author"] = [crossref("明", "吴")]
        client.article["authorList"] = {"author": [dict(indexed("明", "吴"), fullName="吴明")]}
        self.assertEqual(self.check(client, ["吴明"]).identity_status, "verified")
        self.blocked(self.check(client, ["吴铭"]), "作者")

    def test_explicit_registry_lists_reveal_a_missing_or_reordered_coauthor(self):
        for change in ("missing", "reordered", "changed", "initials"):
            with self.subTest(change=change):
                client = Registry()
                client.work["author"].extend([crossref("Mia", "Chen"), crossref("Carl", "Jones")])
                names = [indexed("Mia", "Chen"), indexed("Carl", "Jones")]
                if change == "missing":
                    names.pop()
                elif change == "reordered":
                    names.reverse()
                elif change == "changed":
                    names[0] = indexed("Mei", "Chen")
                else:
                    names[0] = indexed("M", "Chen")
                client.article["authorList"]["author"].extend(names)
                row = self.check(client)
                if change == "initials":
                    self.assertEqual(row.identity_status, "verified")
                else:
                    self.blocked(row, "作者")
                    self.assertEqual(row.identity_checks[-1]["author_position"], 3 if change == "missing" else 2)

    def test_missing_middle_initial_requires_explicit_registry_support(self):
        for given, initials, expected in (("Ana", "AJ", "verified"), ("Ana", "", "metadata_conflict"),
                                          ("Ana", "AK", "metadata_conflict"),
                                          ("Anna", "AJ", "metadata_conflict")):
            with self.subTest(given=given, initials=initials):
                client = Registry()
                client.work["author"] = [crossref("Ana J.", "Wu")]
                client.article["authorList"]["author"] = [
                    dict(indexed(given, "Wu"), initials=initials, fullName=f"Wu {initials}".strip())]
                row = self.check(client, ["Wu AJ"])
                self.assertEqual(row.identity_status, expected)
                indexed_check = next(c for c in row.identity_checks if c["source"] == "europepmc")
                self.assertEqual(indexed_check["remote_author_parts"][0]["given"], given)
