"""Cross-field checks on ordinary article metadata, with no live services."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from collections import Counter
from unittest.mock import Mock

from litsearch.core import classify_and_score, merge_records
from litsearch.discovery_bridge import _record
from litsearch.evidence import apply_review_decisions, build_evidence_cards, review_template
from litsearch.models import SOURCE_QUARANTINE, Record
from litsearch.outputs import RawRecordCheckpoints
from litsearch.review_overview import _verification_note
from litsearch.review_queue import _check_issues, _step, _version_note, write_review_queue
from litsearch.sources import _openalex_batch, fetch_europepmc, fetch_pubmed, record_from_openalex
from litsearch.topics import keyword_topic
from litsearch.verification import epmc_record, verify_record


DOI = "10.1234/example"
TITLE = "Optical measurement of a test surface"
ARTICLE_ID = f'<ArticleId IdType="doi">{DOI}</ArticleId>'
TOPIC = keyword_topic(["optical"])


def article(pmid="123", ids=ARTICLE_ID, locators="", other=""):
    return (f"<PubmedArticle><MedlineCitation><PMID>{pmid}</PMID><Article>"
            f"<ArticleTitle>{TITLE}</ArticleTitle>{locators}</Article>{other}</MedlineCitation>"
            f"<PubmedData><ArticleIdList>{ids}</ArticleIdList></PubmedData></PubmedArticle>")


def fetch(*rows, **kwargs):
    client = Mock()
    client.get_json.return_value = {"esearchresult": {"idlist": ["123", "456"][:len(rows)]}}
    client.post_bytes.return_value.body = ("<PubmedArticleSet>" + "".join(rows) + "</PubmedArticleSet>").encode()
    return fetch_pubmed(len(rows), client=client, email="test@example.org", topic=TOPIC,
                        sleeper=lambda _: None, **kwargs)


class SourceIdentityTests(unittest.TestCase):
    def test_duplicates_normalize_without_consulting_references_or_invalidated_locators(self):
        locator = '<ELocationID EIdType="doi">https://doi.org/10.1234/EXAMPLE</ELocationID>'
        old = '<ELocationID EIdType="doi" ValidYN="N">10.1234/deleted</ELocationID>'
        other = ('<CommentsCorrectionsList><CommentsCorrections RefType="CommentOn">'
                 '<PMID>456</PMID></CommentsCorrections></CommentsCorrectionsList>')
        ids = (ARTICLE_ID * 2 + '<ArticleId IdType="pmc">pmc123</ArticleId>'
               '<ArticleId IdType="pubmed">123</ArticleId>')
        record, = fetch(article(ids=ids, locators=old + locator, other=other))
        self.assertEqual((record.pmid, record.doi, record.pmcid), ("123", DOI, "PMC123"))
        self.assertFalse(record.processing_warnings)
        self.assertEqual(fetch(article(ids="", locators=old + locator))[0].doi, DOI)

    def test_pubmed_quarantines_only_invalid_rows_and_never_guesses_a_pdf(self):
        alt = '<ArticleId IdType="doi">10.1234/other</ArticleId>'
        bad = '<ELocationID EIdType="doi">10.1234/other</ELocationID>'
        for row in (article(ids=ARTICLE_ID + alt), article(ids=alt + ARTICLE_ID),
                    article(ids=ARTICLE_ID + '<ArticleId IdType="pubmed">456</ArticleId>'),
                    article(ids=ARTICLE_ID + '<ArticleId IdType="pmc">private/../../bad</ArticleId>'),
                    article(ids=ARTICLE_ID + '<ArticleId IdType="doi"><i>private</i></ArticleId>'),
                    article(ids='<ArticleId IdType="pmc">PMC1</ArticleId><ArticleId IdType="pmc">PMC2</ArticleId>'),
                    article(other="<PMID>456</PMID>"), article(locators=bad),
                    article(ids="", locators='<ELocationID EIdType="doi" ValidYN="N">10.1234/x</ELocationID>')):
            events, saved = [], []
            with self.subTest(row=row):
                with self.assertRaisesRegex(ValueError, "identifier_issues") as exc:
                    fetch(row, article("456"), events=events, on_batch=saved.extend)
                self.assertNotIn("private", str(exc.exception) + str(saved) + str(events))
                self.assertEqual(events[-1].status, "failed")
                self.assertEqual(list(json.loads(events[-1].message)["identifier_issues"]), ["123"])
                blocked, ok = saved
                self.assertEqual((ok.doi, ok.processing_warnings), (DOI, []))
                self.assertEqual((blocked.doi, blocked.pmcid, blocked.pdf_urls), ("", "", []))
                restored = Record.from_dict(blocked.to_dict())
                restored.clear_derived_fields()
                self.assertEqual(restored.processing_warnings, [SOURCE_QUARANTINE])
                client = Mock()
                verify_record(restored, client)
                self.assertEqual(restored.identity_status, "invalid_identifier")
                client.get.assert_not_called()

    def test_openalex_checks_both_id_sets_and_requires_a_boolean_flag_if_present(self):
        row = dict(id="https://openalex.org/W1", display_name=TITLE, doi=DOI)
        ids = dict(openalex="W1", doi="https://doi.org/10.1234/EXAMPLE")
        for primary in (None, DOI):
            record = record_from_openalex(dict(row, ids=ids, doi=primary, is_retracted=False), "test")
            self.assertEqual(record.doi, DOI)
        for extra in (dict(ids=dict(doi="10.1234/other")), dict(ids=dict(openalex="W2")),
                      dict(ids=dict(doi="private")), dict(ids=[]), dict(ids={"error": "private"}),
                      dict(is_retracted=1), dict(is_retracted="false"), dict(is_retracted=None)):
            item = {**row, **extra}
            with self.subTest(**extra):
                with self.assertRaises(ValueError) as exc:
                    _openalex_batch({"results": [item], "meta": {"count": 1}}, 1)
                self.assertNotIn("private", str(exc.exception))
                with self.assertRaises(ValueError):
                    record_from_openalex(item, "test")


class CrossPageIdentityTests(unittest.TestCase):
    def test_conflicting_pubmed_row_marks_both_records_in_saved_output(self):
        client = Mock()
        requested = list(map(str, range(1, 102)))
        client.get_json.return_value = {"esearchresult": {"count": "101", "idlist": requested}}
        pages = ["".join(article(i, ids="") for i in requested[:100]), article("101", ids="") + article("9")]
        client.post_bytes.side_effect = [
            Mock(body=f"<PubmedArticleSet>{rows}</PubmedArticleSet>".encode()) for rows in pages]
        with TemporaryDirectory() as tmp:
            ck = RawRecordCheckpoints(Path(tmp), [])
            with self.assertRaisesRegex(ValueError, "conflicting"):
                fetch_pubmed(101, client=client, email="test@example.org", topic=TOPIC,
                             sleeper=lambda _: None, on_batch=ck.append)
            ck.finish()
            restored = [Record.from_dict(row) for row in json.loads(ck.path.read_bytes())]
            self.assertEqual(len(restored), 102)
            for row in restored:
                row.clear_derived_fields()
            self.assertEqual([r.pmid for r in restored if SOURCE_QUARANTINE in r.processing_warnings], ["9", "9"])

    def test_epmc_repeat_after_the_last_requested_row_still_carries_conflicts_and_notices(self):
        row = dict(id="123", source="MED", title=TITLE, doi=DOI)
        tail = dict(id="456", source="MED", title="Second article")
        for change in (dict(pmid="44"), dict(doi="10.1234/other"), dict(title="Changed title"),
                       dict(pubTypeList={"pubType": ["Retracted Publication"]}),
                       dict(commentCorrectionList={"commentCorrection": [
                           {"type": "Erratum in", "source": "MED", "id": "678"}]})):
            with self.subTest(change=change), TemporaryDirectory() as tmp:
                client = Mock()
                client.get_json.side_effect = [
                    dict(hitCount=2, nextCursorMark="next", resultList={"result": [row]}),
                    dict(hitCount=2, resultList={"result": [tail, {**row, **change}]})]
                ck = RawRecordCheckpoints(Path(tmp), [])
                kwargs = dict(client=client, topic=TOPIC, events=[], on_batch=ck.append, sleeper=lambda _: None)
                linked = "commentCorrectionList" in change
                if linked:
                    fetch_europepmc(2, **kwargs)
                else:
                    with self.assertRaisesRegex(ValueError, "inconsistent"):
                        fetch_europepmc(2, **kwargs)
                ck.finish()
                one, two = [Record.from_dict(x) for x in json.loads(ck.path.read_bytes())]
                self.assertEqual(ck.records, [one, two])
                self.assertFalse(two.processing_warnings or two.source_notices)
                if linked:
                    self.assertIn("更正通知 PMID 678", _version_note(one))
                else:
                    self.assertIn(SOURCE_QUARANTINE, one.processing_warnings)


class OlderIndex:
    """Both registries match the article but neither returns later notices."""
    def get(self, url):
        if "crossref.org/works?" in url:
            return {"message": {"total-results": 0, "items": []}}, {}
        if "crossref.org/works/" in url:
            return {"message": {"DOI": DOI, "title": [TITLE]}}, {}
        row = dict(id="123", source="MED", title=TITLE, doi=DOI,
                   abstractText="We measured an optical surface with a calibrated instrument.")
        return {"hitCount": 1, "resultList": {"result": [row]}}, {}


class RetainedSourceNotices(unittest.TestCase):
    def check_gate(self, record, action, hint):
        clean = Record(title=TITLE, doi=DOI)
        for items in ((clean, record, record), (record, record, clean)):
            merged, = merge_records(items, TOPIC)
            restored = Record.from_dict(json.loads(json.dumps(merged.to_dict())))
            restored.clear_derived_fields()
            self.assertEqual(len(restored.source_notices), 1)
            self.assertFalse(clean.source_notices)
            self.assertEqual(len(record.source_notices), 1)
            verify_record(restored, OlderIndex())
            self.assertEqual(restored.identity_status, "publication_update")
            classify_and_score(restored, TOPIC)
            self.assertEqual(_step(restored, True, Counter()), action)
            self.assertIn(hint, _version_note(restored))
            self.assertEqual(_version_note(restored).count(hint), 1)
            # Even an inconsistent status in legacy data cannot override a known issue.
            restored.identity_status = "verified"
            build_evidence_cards(restored, TOPIC)
            self.assertTrue(restored.evidence)
            self.assertFalse(any(card["eligible"] for card in restored.evidence))
            review = review_template([restored], TOPIC)
            review["decisions"][0].update(
                decision="include", reviewer="Test", reason="Synthetic case",
                claims=[dict(kind="qualitative", text="The article discusses optical measurements.",
                             evidence_ids=[restored.evidence[0]["id"]])])
            self.assertEqual(apply_review_decisions([restored], TOPIC, payload=review), [])

    def test_openalex_flag_is_retained_without_claiming_independent_confirmation(self):
        item = dict(title=TITLE, doi=DOI, is_retracted=True)
        self.check_gate(record_from_openalex(item, "test"), "retraction_label", "OpenAlex 标记为撤稿")

    def test_overview_counts_affected_articles_without_printing_source_text(self):
        item = record_from_openalex(dict(title=TITLE, doi=DOI, is_retracted=True), "test")
        item.source_notices.append(dict(source="pubmed", type="retraction in", pmid="123456"))
        with TemporaryDirectory() as tmp:
            summary = write_review_queue(Path(tmp), [item, Record("Other")], [item])
            note = _verification_note({"review_queue": summary})
        self.assertEqual(summary["source_notice_records"], 1)
        self.assertIn("有 1 条", note)
        self.assertIn("版本提示", note)
        self.assertNotIn(TITLE, note)
        self.assertNotIn("123456", note)

    def test_pubmed_direction_and_link_target_survive_replay(self):
        for kind, action, role in (("RetractionIn", "retraction_label", "撤稿通知"),
                                   ("RetractionOf", "publication_update", "被撤稿原文"),
                                   ("RetractedandRepublishedFrom", "publication_update", "被撤稿原文"),
                                   ("ErratumIn", "publication_update", "更正通知"),
                                   ("ExpressionOfConcernFor", "publication_update", "声明涉及的原文")):
            with self.subTest(kind=kind):
                link = (f'<CommentsCorrections RefType="{kind}"><RefSource>Test</RefSource>'
                        '<PMID>456</PMID></CommentsCorrections>')
                row, = fetch(article(other=f"<CommentsCorrectionsList>{link}</CommentsCorrectionsList>"))
                self.check_gate(row, action, "PubMed 所列" + role + " PMID 456")

    def test_comments_and_cited_papers_are_not_editorial_notices(self):
        for kind in ("CommentIn", "CommentOn", "AssociatedDataset", "Cites", "SummaryForPatientsIn"):
            link = f'<CommentsCorrections RefType="{kind}"><PMID>456</PMID></CommentsCorrections>'
            row, = fetch(article(other=f"<CommentsCorrectionsList>{link}</CommentsCorrectionsList>"))
            verify_record(row, OlderIndex())
            self.assertFalse(row.source_notices)
            self.assertEqual(row.identity_status, "verified")

    def test_incomplete_initial_source_information_survives_merge_replay_and_an_empty_lookup(self):
        for metadata in (
            {"commentCorrectionList": {"commentCorrection": {}}},
            {"commentCorrectionList": {"commentCorrection": [None]}},
            {"commentCorrectionList": {"commentCorrection": [{"type": "PRIVATE"}]}},
            {"commentCorrectionList": {"commentCorrection": [{"status": "error", "type": "Comment in"}]}},
            {"commentCorrection": [{"type": "Retraction in", "id": "789"}]},
            {"pubTypeList": {"errorMessage": "PRIVATE", "pubType": []}},
            {"pubTypeList": {}},
        ):
            payload = dict(title=TITLE, doi=DOI, id="123", source="MED", **metadata)
            for source in (epmc_record(payload), _record(payload)[0]):
                with self.subTest(metadata=metadata):
                    self.assertEqual(source.source_notices, [{"source": "europepmc", "type": "incomplete"}])
                    merged, = merge_records([Record(title=TITLE, doi=DOI), source, source], TOPIC)
                    record = Record.from_dict(merged.to_dict())
                    record.clear_derived_fields()
                    verify_record(record, OlderIndex())
                    self.assertEqual(record.identity_status, "verified_updates_unknown")
                    self.assertIn("Europe PMC", _check_issues(record))
                    self.assertNotIn("PRIVATE", _version_note(record))
                    self.assertEqual(_step(record, True, Counter()), "updates_unknown")
                    record.identity_status = "verified"
                    build_evidence_cards(record, TOPIC)
                    self.assertTrue(record.evidence)
                    self.assertFalse(any(c["eligible"] for c in record.evidence))
        for meta in ({}, {"commentCorrectionList": {"commentCorrection": []}},
                     {"commentCorrectionList": {"commentCorrection": [{"type": "Comment on"}]}}):
            record = epmc_record(dict(title=TITLE, source="MED", id="123", doi=DOI, **meta))
            verify_record(record, OlderIndex())
            self.assertEqual(record.identity_status, "verified")

    def test_missing_pubmed_relation_type_is_not_a_confirmed_update(self):
        data = "<CommentsCorrections><PMID>456</PMID></CommentsCorrections>"
        one, = fetch(article(other=f"<CommentsCorrectionsList>{data}</CommentsCorrectionsList>"))
        verify_record(one, OlderIndex())
        self.assertEqual(one.identity_status, "verified_updates_unknown")
        self.assertNotIn("456", _version_note(one))
        self.assertIn("PubMed", _version_note(one))
        with TemporaryDirectory() as tmp:
            summary = write_review_queue(Path(tmp), [one], [one])
        self.assertEqual((summary["source_notice_records"], summary["source_notice_incomplete"]), (0, 1))
        self.assertIn("未能读全", _verification_note({"review_queue": summary}))
        both = data + '<CommentsCorrections RefType="RetractionIn"><PMID>789</PMID></CommentsCorrections>'
        mixed, = fetch(article(other=f"<CommentsCorrectionsList>{both}</CommentsCorrectionsList>"))
        verify_record(mixed, OlderIndex())
        self.assertEqual(mixed.identity_status, "publication_update")
        self.assertIn("撤稿通知 PMID 789", _version_note(mixed))
        self.assertNotIn("456", _version_note(mixed))
        self.assertEqual(_step(mixed, True, Counter()), "retraction_label")

    def test_discovery_does_not_promote_non_med_ids_or_duplicate_confirmed_links(self):
        link = dict(source="MED", type="Erratum in", id="456")
        item = dict(title=TITLE, doi=DOI, id="123", source="MED",
                    commentCorrectionList={"commentCorrection": [link, link]})
        row, _ = _record(item)
        self.check_gate(row, "publication_update", "Europe PMC 所列更正通知 PMID 456")
        row.identity_checks = [dict(source="europepmc", publication_links=[dict(type=link["type"], pmid="456")])]
        self.assertEqual(_version_note(row).count("更正通知 PMID 456"), 1)
        link["source"] = "PPR"
        row, _ = _record(item)
        self.assertNotIn("456", _version_note(row))
        self.assertIn("更正通知待查", _version_note(row))

    def test_crossref_link_direction_is_separate_from_the_notice_type(self):
        for key, step, role in (("updated-by", "retraction_label", "撤稿通知"),
                                ("update-to", "publication_update", "更新对象")):
            link = {"type": "retraction", "DOI": "10.1234/TARGET"}
            row, _ = _record({"DOI": DOI, "title": [TITLE], key: [link]})
            self.check_gate(row, step, "Crossref 所列" + role + " DOI 10.1234/target")
        row, _ = _record({"DOI": DOI, "title": [TITLE], "updated-by": [{"DOI": DOI, "type": "unknown private"}]})
        self.assertNotIn("private", _version_note(row))
        self.assertNotIn(DOI, _version_note(row))
        self.assertIn("更新通知待查", _version_note(row))

    def test_replay_rejects_malformed_or_unbounded_notice_fields(self):
        for bad in (None, "raw", {}, {"source": "pubmed", "type": "unknown"},
                    {"source": "pubmed", "type": "incomplete", "pmid": "123"},
                    {"source": "unknown", "type": "incomplete"},
                    {"source": "europepmc", "type": "erratum in", "pmid": "private"},
                    {"source": "openalex", "type": "retraction flag", "extra": "private"},
                    {"source": "crossref", "type": "retraction", "relation": "updated-by", "doi": "bad"}):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                Record.from_dict({"title": TITLE, "source_notices": [bad]})
