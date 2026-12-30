"""A notice may be supplied separately even if the article's own lookup is clean."""
from __future__ import annotations

import csv
import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from litsearch import cli
from litsearch.batch_notices import link_batch_notices
from litsearch.core import merge_records
from litsearch.evidence import apply_review_decisions, build_evidence_cards, review_template
from litsearch.library_import import read_library
from litsearch.models import Record
from litsearch.review_queue import _version_note
from litsearch.source_notices import article_link, crossref_links
from litsearch.topics import keyword_topic
from litsearch.verification import MetadataStore, verify_record
from scripts.run_synthetic_demo import network_blocked


TITLE = "Optical fiber measurements on synthetic material"
DOI = "10.1234/synthetic-article"
NOTICE_DOI = "10.1234/fictional-notice"
TOPIC = keyword_topic(["optical fiber"])


class CleanRegistry:
    def get_json(self, url):
        if "api.crossref.org/works?" in url:
            return {"message": {"total-results": 0, "items": []}}
        if "api.crossref.org/works/" in url:
            return {"message": {"DOI": DOI, "title": [TITLE], "type": "journal-article"}}
        return {"hitCount": 1, "resultList": {"result": [{
            "source": "MED", "id": "120", "title": TITLE, "doi": DOI,
            "abstractText": "The study compares optical fiber measurements on synthetic materials.",
        }]}}


def notice(provider, kind):
    if provider == "crossref":
        links = crossref_links({"DOI": NOTICE_DOI, "update-to": [{"DOI": DOI.upper(), "type": kind}]})
    else:
        links = [article_link(provider, kind, "120", "122")]
    return Record("Synthetic editorial notice", doi=NOTICE_DOI, pmid="122", source_notices=links)


class BatchNoticeTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)

    def _include(self, article):
        payload = review_template([article], TOPIC)
        payload["decisions"][0].update(
            decision="include", reviewer="Test fixture", reason="Synthetic case", role="primary",
            claims=[{"kind": "qualitative", "text": "The study compares optical fiber measurements.",
                     "evidence_ids": [article.evidence[0]["id"]]}])
        return payload

    def test_same_batch_notice_blocks_approval_even_when_lookup_is_clean(self):
        for provider, kind in (("pubmed", "RetractionOf"), ("europepmc", "Erratum for"),
                               ("pubmed", "ExpressionOfConcernFor"), ("crossref", "correction"),
                               ("crossref", "retraction"), ("crossref", "unfamiliar update")):
            with self.subTest(provider=provider, kind=kind):
                src = Record(TITLE, doi=DOI, pmid="120")
                other = notice(provider, kind)
                rows = merge_records([src, other], TOPIC)
                target = next(row for row in rows if row.doi == DOI)
                self.assertEqual(src.source_notices, [])
                links = target.source_notices
                self.assertEqual(len(links), 1)
                self.assertEqual((links[0]["source"], links[0]["provider"]), ("batch", provider))
                self.assertEqual(links[0]["notice_id"], NOTICE_DOI if provider == "crossref" else "122")
                self.assertEqual(links[0]["target_id"], DOI if provider == "crossref" else "120")
                self.assertEqual(Record.from_dict(target.to_dict()).source_notices, links)
                self.assertEqual(merge_records([other, target], TOPIC)[0].source_notices, links)
                verify_record(target, MetadataStore(self.root / "cache", CleanRegistry()))
                build_evidence_cards(target, TOPIC)
                self.assertEqual(target.identity_status, "publication_update")
                self.assertTrue(target.evidence)
                self.assertFalse(any(card["eligible"] for card in target.evidence))
                self.assertEqual(apply_review_decisions([target], TOPIC, payload=self._include(target)), [])
                self.assertEqual(target.review_status, "blocked_identity")

    def test_do_not_reverse_links_guess_by_title_or_relay_indirect_alerts(self):
        sender = Record("Synthetic report", pmid="122", doi=NOTICE_DOI, source_notices=[
            article_link("pubmed", "retraction in", "120", "122"),
            article_link("europepmc", "erratum in", "120", "122"),
            article_link("pubmed", "retraction of", "120 and 121", "122"),
            *crossref_links({"DOI": NOTICE_DOI, "updated-by": [{"DOI": DOI, "type": "retraction"}]}),
        ])
        original = Record(TITLE, doi=DOI, pmid="120")
        unrelated = Record(TITLE, doi="10.1234/another-article", pmid="130")
        target = next(r for r in merge_records([sender, original], TOPIC) if r.doi == DOI)
        self.assertFalse(target.source_notices)
        verify_record(target, MetadataStore(self.root / "cache", CleanRegistry()))
        build_evidence_cards(target, TOPIC)
        self.assertEqual(target.identity_status, "verified")
        self.assertEqual(len(apply_review_decisions([target], TOPIC, payload=self._include(target))), 1)
        rows = merge_records([original, unrelated, notice("pubmed", "RetractionOf")], TOPIC)
        by_id = {r.pmid: r for r in rows}
        self.assertEqual(by_id["130"].source_notices, [])
        self.assertEqual(len(by_id["122"].source_notices), 1)
        self.assertEqual(len(by_id["120"].source_notices), 1)
        again = merge_records([by_id["120"], by_id["122"], unrelated], TOPIC)
        self.assertEqual({r.pmid: r.source_notices for r in again}, {k: v.source_notices for k, v in by_id.items()})

    def test_cross_identifier_notice_uses_only_matched_registry_id_and_keeps_review_key(self):
        for provider, ids, kind in (("pubmed", {"doi": DOI}, "RetractionOf"),
                                    ("europepmc", {"doi": DOI}, "ErratumFor"),
                                    ("crossref", {"pmid": "120"}, "correction")):
            with self.subTest(provider=provider), network_blocked():
                path = self.root / (provider + ".json")
                path.write_text(json.dumps([Record(TITLE, **ids).to_dict(), notice(provider, kind).to_dict()]),
                                encoding="utf-8")
                out = self.root / provider
                with redirect_stdout(io.StringIO()), patch("litsearch.cli.HttpClient", return_value=CleanRegistry()):
                    self.assertEqual(cli.main(["--from-json", str(path), "--keyword", "optical fiber",
                                               "--verify-online", "--out-dir", str(out),
                                               "--skip-pdf-extraction", "--cache-dir", str(self.root / "cache")]), 0)
                target, = json.loads((out / "literature_records.json").read_bytes())
                self.assertEqual((target["doi"], target["pmid"]), (ids.get("doi", ""), ids.get("pmid", "")))
                self.assertEqual(target["identity_status"], "publication_update")
                self.assertEqual([r["provider"] for r in target["source_notices"]], [provider])
                self.assertTrue(target["evidence"])
                self.assertTrue(all(not card["eligible"] for card in target["evidence"]))
                self.assertEqual(json.loads((out / "review_ready.json").read_bytes()), [])
                self.assertEqual(json.loads((out / "raw_records.json").read_bytes())[0]["source_notices"], [])
                with (out / "review_queue.csv").open(encoding="utf-8-sig", newline="") as handle:
                    row = next(item for item in csv.DictReader(handle) if item["题名"] == TITLE)
                self.assertIn("同批", row["版本提示"])
                self.assertIn(NOTICE_DOI if provider == "crossref" else "PMID 122", row["版本提示"])
                self.assertEqual(row["建议操作"], "核对撤回标记" if kind == "RetractionOf" else "查阅更新通知")
                self.assertIn("同批", (out / "review_overview.html").read_text(encoding="utf-8"))

    def _tagged(self, relation):
        path = self.root / "sample.nbib"
        path.write_text("PMID- 122\nTI  - Fictional notice\nAID - " + NOTICE_DOI + " [doi]\n" + relation + "\n",
                        encoding="utf-8")
        rows, _, issues = read_library(path)
        self.assertFalse(issues)
        return rows[0]

    def test_tagged_target_doi_survives_missing_pmid_on_imported_article(self):
        for tag in ("ROF", "EFR", "UOF", "ECF", "RRF", "CRF"):
            with self.subTest(tag=tag):
                sender = self._tagged(f"{tag} - Only a reference. doi: {DOI.upper()}.\n      PMID: 120")
                self.assertEqual((sender.doi, sender.pmid), (NOTICE_DOI, "122"))
                self.assertEqual(sender.source_notices[0]["related_doi"], DOI)
                self.assertEqual(Record.from_dict(sender.to_dict()).source_notices, sender.source_notices)
                self.assertNotIn("Only a reference", repr(sender.to_dict()))
                for pmid in ("", "120"):
                    target = next(r for r in merge_records([Record(TITLE, doi=DOI, pmid=pmid), sender], TOPIC)
                                  if r.doi == DOI)
                    self.assertEqual(target.pmid, pmid)
                    self.assertEqual(len(target.source_notices), 1)
                    link, = target.source_notices
                    self.assertEqual((link["target_id"], link["related_doi"], link["notice_id"]),
                                     ("120", DOI, "122"))
                    self.assertEqual(Record.from_dict(target.to_dict()).source_notices, target.source_notices)

    def test_related_doi_requires_one_unambiguous_label_and_a_nonself_pmid(self):
        for ref in (f"doi: {DOI}.", f"doi: {DOI}. PMID: 122", f"doi: {DOI}. PMID: 120 or 121",
                    f"doi: {DOI}.. PMID: 120", f"xdoi: {DOI}. PMID: 120", f"{DOI}. PMID: 120",
                    f"doi: {DOI}. doi: {DOI}. PMID: 120", f"doi: {DOI}. PMID: 120. PMID: 121",
                    f"doi: {DOI}. PMID: abc", f"doi: {NOTICE_DOI}. PMID: 120",
                    f"doi: {DOI}. PMID: 120\nROF - doi: 10.1234/conflicting. PMID: 120"):
            with self.subTest(ref=ref):
                sender = self._tagged("ROF - " + ref)
                self.assertFalse(any("related_doi" in link for link in sender.source_notices))
                target = next(row for row in merge_records([Record(TITLE, doi=DOI), sender], TOPIC)
                              if row.doi == DOI)
                self.assertFalse(target.source_notices)

    def test_reciprocal_markers_and_reference_dois_remain_directional(self):
        sender = self._tagged(f"RIN - Example. doi: {DOI}. PMID: 120\nCIN - doi: {DOI}. PMID: 120")
        target = next(row for row in merge_records([Record(TITLE, doi=DOI), sender], TOPIC) if row.doi == DOI)
        self.assertFalse(target.source_notices)
        self.assertEqual(sender.source_notices, [{"source": "pubmed", "type": "retraction in", "pmid": "120"}])

    def test_conflicting_target_pmids_cannot_clear_an_explicit_doi_signal(self):
        senders = [self._tagged(f"ROF - Original. doi: {DOI}. PMID: {pmid}") for pmid in ("120", "121")]
        senders[1].pmid = "123"
        senders[1].doi = "10.1234/notice-two"
        for order in (senders, senders[::-1]):
            with self.subTest(order=[r.pmid for r in order]):
                target = Record(TITLE, doi=DOI)
                link_batch_notices([target, *order])
                self.assertEqual(len(target.source_notices), 1)
                self.assertEqual(Record.from_dict(target.to_dict()).source_notices, target.source_notices)
                hint = _version_note(target)
                self.assertIn("PMID 不一致", hint)
                self.assertIn(DOI, hint)
                self.assertNotRegex(hint, r"\b12[0-3]\b")
                verify_record(target, MetadataStore(self.root / "cache", CleanRegistry()))
                self.assertEqual(target.identity_status, "publication_update")

    def test_redundant_reverse_and_forward_links_have_one_actionable_location(self):
        target = Record(TITLE, pmid="120", source_notices=[article_link("pubmed", "RetractionIn", "122", "120")])
        sender = notice("pubmed", "RetractionOf")
        link_batch_notices([sender, target])
        link_batch_notices([target, sender])
        self.assertEqual(len(target.source_notices), 2)
        self.assertEqual(_version_note(target).count("PMID 122"), 1)
        self.assertIn("同批", _version_note(target))

    def test_late_link_invalidates_old_card_and_cannot_overwrite_conflict_or_retraction(self):
        target = Record(TITLE, pmid="120")
        verify_record(target, MetadataStore(self.root / "cache", CleanRegistry()))
        build_evidence_cards(target, TOPIC)
        self.assertTrue(any(card["eligible"] for card in target.evidence))
        include = self._include(target)
        self.assertEqual(len(apply_review_decisions([target], TOPIC, payload=include)), 1)
        sender = notice("pubmed", "RetractionOf")
        self.assertFalse(apply_review_decisions([target, sender], TOPIC, payload=include))
        self.assertEqual(target.review_status, "blocked_identity")
        self.assertFalse(any(card["eligible"] for card in target.evidence))
        for status in ("metadata_conflict", "retracted", "invalid_identifier"):
            record = Record(TITLE, pmid="120", identity_status=status)
            link_batch_notices([sender, record], use_checks=True)
            self.assertEqual(record.identity_status, status)

    def test_only_matched_work_checks_can_supply_new_outgoing_links(self):
        for source, identifier, relation in (
            ("europepmc", {"remote_pmid": "122"}, {"pmid": "120", "type": "RetractionOf"}),
            ("crossref", {"remote_doi": NOTICE_DOI}, {"doi": DOI, "type": "correction"}),
        ):
            for status, expected in (("matched", True), ("conflict", False), ("unavailable", False)):
                with self.subTest(source=source, status=status):
                    sender = Record("Notice", doi=NOTICE_DOI, pmid="122", identity_checks=[
                        {"source": source, "status": status, **identifier, "publication_links": [relation]}])
                    target = Record(TITLE, pmid="120", doi=DOI)
                    link_batch_notices([target, sender], use_checks=True)
                    self.assertEqual(bool(target.source_notices), expected)
                    sender.identity_checks[0].update(remote_pmid="333", remote_doi="10.1234/wrong")
                    unlinked = Record(TITLE, pmid="120", doi=DOI)
                    link_batch_notices([unlinked, sender], use_checks=True)
                    self.assertFalse(unlinked.source_notices)

    def test_malformed_batch_hints_are_rejected_on_json_input(self):
        valid = {"source": "batch", "provider": "pubmed", "target_id": "120",
                 "type": "erratum for", "notice_id": "122"}
        for bad in ({"provider": "other"}, {"type": "erratum in"}, {"type": []},
                    {"target_id": "122"}, {"target_id": "0120"}, {"target_id": "12.0"},
                    {"notice_id": "122 "}, {"related_doi": "bad"}, {"extra": ""}):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                Record.from_dict({"title": TITLE, "source_notices": [{**valid, **bad}]})
