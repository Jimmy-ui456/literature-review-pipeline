"""Consistent article IDs across search, replay, verification and review."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock

from litsearch.core import classify_and_score
from litsearch.discovery import Budgets, Discovery, build_plan
from litsearch.discovery_bridge import _record
from litsearch.evidence import apply_review_decisions, build_evidence_cards, review_template
from litsearch.models import Record
from litsearch.review_queue import _check_issues
from litsearch.service_probe import ContractError, epmc_contract
from litsearch.sources import fetch_europepmc
from litsearch.topics import keyword_topic, load_topic
from litsearch.verification import epmc_record, verify_record


TITLE = "Optical instrument calibration on a rotating platform"
DOI = "10.1234/fixture-state"
ABSTRACT = "We evaluated an optical sensor by reading the dial twice."
ROW = dict(id="123", source="MED", title=TITLE, doi=DOI, abstractText=ABSTRACT)


def page(*items):
    return {"hitCount": len(items), "resultList": {"result": list(items)}}


class Registry:
    def __init__(self, *items):
        self.items = items

    def get(self, url):
        if "crossref.org/works?" in url:
            return {"message": {"total-results": 0, "items": []}}, {}
        if "crossref.org/works/" in url:
            return {"message": {"DOI": DOI, "title": [TITLE], "abstract": ABSTRACT}}, {}
        return page(*self.items), {}


class ArticleIDs(unittest.TestCase):
    def test_conflicting_ids_cannot_be_approved_with_matching_title_and_doi(self):
        for extra in (dict(pmid="456"), dict(pmcid="PMC3", fullTextIdList={"fullTextId": ["PMC4"]}),
                      dict(source="PMC", id="PMC1", pmcid="PMC2")):
            with self.subTest(**extra):
                rec = Record(title=TITLE, doi=DOI, abstract=ABSTRACT)
                verify_record(rec, Registry({**ROW, **extra}))
                self.assertEqual(rec.identity_status, "metadata_conflict")
                self.assertFalse(rec.verified_abstract)
                self.assertIn("编号冲突", _check_issues(rec))
                topic = keyword_topic(["optical"])
                classify_and_score(rec, topic)
                build_evidence_cards(rec, topic)
                self.assertTrue(rec.evidence)
                self.assertFalse(any(card["eligible"] for card in rec.evidence))
                review = review_template([rec], topic)
                review["decisions"][0].update(
                    decision="include", reviewer="Test", reason="Synthetic case",
                    claims=[dict(kind="qualitative", text="The article discusses an optical sensor.",
                                 evidence_ids=[rec.evidence[0]["id"]])])
                self.assertEqual(apply_review_decisions([rec], topic, payload=review), [])

    def test_bad_identifiers_never_make_a_successful_check_or_leak_into_issues(self):
        for extra in (dict(id="0"), dict(id="0001"), dict(pmid=123), dict(pmid="１２３"),
                      dict(pmid=False), dict(pmcid="PMC0"), dict(pmcid=["PMC1"]),
                      dict(pmcid="PMC9", fullTextIdList={"fullTextId": ["PPR1"]}),
                      dict(pmcid="PMC9", fullTextIdList={"fullTextId": ["PMC9"], "error": "private"}),
                      dict(pmid="private"), dict(source="med", pmid="999")):
            with self.subTest(**extra):
                rec = Record(title=TITLE, doi=DOI)
                verify_record(rec, Registry({**ROW, **extra}))
                self.assertEqual(rec.identity_status, "verified_updates_unknown")
                self.assertIn("编号列表异常", _check_issues(rec))
                self.assertNotIn("private", str(rec.identity_checks))
                self.assertNotIn("private", _check_issues(rec))

    def test_invalid_input_stops_before_any_request(self):
        for extra in (dict(pmid="0"), dict(pmid="１２３"), dict(pmcid="4")):
            rec, client = Record(title=TITLE, doi=DOI, **extra), Mock()
            verify_record(rec, client)
            self.assertEqual(rec.identity_status, "invalid_identifier")
            client.get.assert_not_called()

    def test_no_abstract_selected_when_full_text_versions_disagree(self):
        for first, second in (("PMC1", "PMC2"), ("PMC2", "PMC1")):
            rec = Record(title=TITLE, doi=DOI)
            verify_record(rec, Registry(dict(ROW, pmcid=first), dict(ROW, pmcid=second)))
            self.assertEqual(rec.identity_status, "metadata_conflict")
            self.assertFalse(rec.verified_abstract)
            self.assertIn(["PMC1", "PMC2"], [c.get("pmcids") for c in rec.identity_checks])

    def test_a_conflict_cannot_clear_an_explicit_retraction(self):
        flagged = dict(ROW, pmid="456", pubTypeList={"pubType": ["Retracted Publication"]})
        for items in ((ROW, flagged), (flagged, ROW)):
            rec = Record(title=TITLE, doi=DOI)
            verify_record(rec, Registry(*items))
            self.assertEqual(rec.identity_status, "retracted")
            self.assertFalse(rec.verified_abstract)

    def test_full_text_and_preprint_ids_are_not_med_ids(self):
        for item in (ROW, dict(ROW, pmid="123"),
                     dict(ROW, pmcid="PMC2", fullTextIdList={"fullTextId": ["PPR3", "pmc2"]}),
                     dict(ROW, source="PPR", id="PPR3", fullTextIdList={"fullTextId": ["PPR3"]}),
                     dict(ROW, source="PMC", id="PMC2")):
            with self.subTest(item=item):
                rec = Record(title=TITLE, doi=DOI, pmcid="pmc2")
                verify_record(rec, Registry(item))
                self.assertEqual(rec.identity_status, "verified")
                self.assertEqual(epmc_record(item).pmid, "123" if item["source"] == "MED" else "")
        self.assertEqual(epmc_record(dict(ROW, source="PMC", id="PMC2")).pmcid, "PMC2")

    def test_search_replay_probe_and_citation_pages_fail_closed(self):
        bad = dict(ROW, pmid="456")
        client = Mock()
        client.get_json.return_value = page(ROW, bad)
        with self.assertRaises(ValueError):
            fetch_europepmc(3, client=client, topic=load_topic(), events=[])
        with self.assertRaises(ContractError):
            epmc_contract(page(bad))
        with self.assertRaises(ValueError):
            _record(bad)
        with self.assertRaises(ValueError):
            _record(dict(source="MED", id="0", title=[TITLE], DOI=DOI))
        with TemporaryDirectory() as tmp:
            discovery = Discovery(build_plan(load_topic(), [], [], Budgets()), Path(tmp))
            for kind, container, field in (("search", "resultList", "result"),
                                           ("citations", "citationList", "citation"),
                                           ("references", "referenceList", "reference")):
                with self.subTest(kind=kind), self.assertRaises(ValueError):
                    discovery._page({"hitCount": 1, container: {field: [bad]}}, kind, 0, None, [])
