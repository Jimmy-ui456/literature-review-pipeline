"""Open reading copies must identify the article and preserve its usage limits."""
from __future__ import annotations

import hashlib
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

from litsearch.models import Record
from litsearch.net import NetworkError
from litsearch.open_access import article_body, converted_id, eligible, pmc_files, retrieve
from tests.test_open_access import DOI, PMC, TITLE, XML, manifest


def with_meta(content: bytes, xml: bytes = XML) -> bytes:
    return xml.replace(b"</article-meta>", content + b"</article-meta>")


def object_url(suffix: str, data: bytes) -> str:
    checksum = hashlib.md5(data, usedforsecurity=False).hexdigest()
    return f"s3://pmc-oa-opendata/{PMC}.1/{PMC}.1.{suffix}?md5={checksum}"


def response(data: bytes):
    return SimpleNamespace(body=data, status=200)


LICENSE = (b'<permissions><license xmlns:ali="http://www.niso.org/schemas/ali/1.0/">'
           b'<ali:license_ref>https://creativecommons.org/licenses/by-nc-nd/4.0/</ali:license_ref>'
           b'</license></permissions>')
ORIGINAL = with_meta(LICENSE)
PLAIN = (f"ARTICLE INFORMATION\r\nPMCID: {PMC}\r\nDOI: {DOI}\r\nArticle version: 1\r\n"
         f"License URL: https://creativecommons.org/licenses/by-nc-nd/4.0/\r\n{TITLE}\r\n"
         f"{'Full paragraph. ' * 30}").encode()


class ReadingIntegrityTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.out = Path(temp.name) / "copy"
        self.record = Record(TITLE, doi=DOI, pmcid=PMC)
        self.client = Mock()
        self.client.get_json.return_value = {**manifest(), "xml_url": object_url("xml", XML)}
        self.client.request.return_value = response(XML)

    def test_converter_declines_error_envelopes_and_disputed_input(self):
        row = {"doi": DOI, "pmcid": PMC}
        for item in ({"errors": ["blocked"], "records": [row]},
                     {"records": [{**row, "requested-id": "10.1000/other"}]},
                     {"records": [{**row, "error": "missing"}]},
                     {"records": [{**row, "pmid": False}]}):
            with self.subTest(item=item):
                self.assertEqual(converted_id(item, DOI), "")

    def test_holds_unreliable_article_types_before_network(self):
        for kind in ("Retracted Publication", "Published Erratum", "preprint", "Expression of Concern"):
            with self.subTest(kind=kind):
                self.record.publication_types = [kind]
                self.assertFalse(eligible(self.record))
                with self.assertRaises(ValueError):
                    retrieve(self.record, self.client, self.out)
        self.client.get_json.assert_not_called()

    def test_malformed_or_contradictory_manifest_is_not_permission(self):
        for changes in ({"errors": ["timeout"]}, {"status": "error"}, {"pmid": True},
                        {"pmid": ["123"]}, {"is_historical_ocr": True}, {"is_retracted": 0}):
            with self.subTest(changes=changes):
                self.client.get_json.return_value = {**manifest(), **changes}
                self.assertEqual(pmc_files(self.record, PMC, self.client, 1), {})

    def test_do_not_count_caption_supplement_or_reference_as_body(self):
        for tag in (b"caption", b"table-wrap", b"supplementary-material", b"ref-list",
                    b"abstract", b"sec sec-type='supplementary-material'"):
            xml = XML.replace(b"<body>", b"<body><" + tag + b">").replace(
                b"</body>", b"</" + tag.split()[0] + b"></body>")
            with self.subTest(tag=tag), self.assertRaises(ValueError):
                article_body(xml, self.record, PMC)

    def test_valid_body_omits_nested_table_and_never_doubles_paragraphs(self):
        embedded = b"<table-wrap><caption><p>Caption goes here.</p></caption></table-wrap>"
        xml = XML.replace(b"A" * 160, b"A" * 160 + embedded + b" after")
        self.assertEqual(article_body(xml, self.record, PMC), "A" * 160 + " after\n\n" + "B" * 166)

    def test_rejects_article_level_conflicts_and_updates(self):
        for identity in (b'<article-id pub-id-type="pmcid-ver">PMC9.1</article-id>',
                         b'<article-id pub-id-type="pmcid-ver">PMC123.2</article-id>',
                         b'<article-id pub-id-type="doi">10.1000/other</article-id>',
                         b'<article-id pub-id-type="pmid">7</article-id><article-id pub-id-type="pmid">8</article-id>',
                         b'<related-article related-article-type="retraction-forward"/>',
                         b'<related-article related-article-type="corrected-article"/>'):
            with self.subTest(identity=identity), self.assertRaises(ValueError):
                article_body(with_meta(identity), self.record, PMC)

    def test_no_derivatives_keeps_original_bytes_and_provenance(self):
        self.client.get_json.return_value.update(license_code="CC BY-NC-ND",
                                                 xml_url=object_url("xml", ORIGINAL),
                                                 text_url=object_url("txt", PLAIN))
        self.client.request.side_effect = [response(ORIGINAL), response(PLAIN)]
        before = self.record.to_dict()
        result = retrieve(self.record, self.client, self.out)
        self.assertEqual(result["status"], "matched_pending_review")
        self.assertEqual(result["license_code"], "CC BY-NC-ND")
        self.assertEqual(result["text_origin"], "provider_original")
        self.assertEqual((self.out / "article.xml").read_bytes(), ORIGINAL)
        self.assertEqual((self.out / "reading.txt").read_bytes(), PLAIN)
        self.assertEqual(result["sha256"], hashlib.sha256(ORIGINAL).hexdigest())
        self.assertEqual(result["text_sha256"], hashlib.sha256(PLAIN).hexdigest())
        self.assertEqual(self.record.to_dict(), before)
        self.assertIsNone(result["human_review"])
        self.assertEqual(result["science_approval"], "none")

    def test_no_derivatives_does_not_make_an_extract_when_text_is_missing(self):
        self.client.get_json.return_value.update(license_code="CC BY-NC-ND",
                                                 xml_url=object_url("xml", ORIGINAL))
        self.client.request.return_value = response(ORIGINAL)
        info = retrieve(self.record, self.client, self.out)
        self.assertEqual(info["status"], "matched_pending_review")
        self.assertEqual(info["text_origin"], "none")
        self.assertTrue((self.out / "article.xml").is_file())
        self.assertFalse((self.out / "reading.txt").exists())

    def test_wrong_text_checksum_or_identity_never_saves_text(self):
        for i, (declared, actual) in enumerate((
                (PLAIN, PLAIN + b" changed"), (PLAIN.replace(b"PMC123", b"PMC456"),) * 2,
                (PLAIN.replace(DOI.encode(), b"10.1000/other"),) * 2)):
            with self.subTest(i=i):
                self.client.get_json.return_value.update(license_code="CC BY-NC-ND",
                                                         xml_url=object_url("xml", ORIGINAL),
                                                         text_url=object_url("txt", declared))
                self.client.request.side_effect = [response(ORIGINAL), response(actual)]
                dst = self.out / str(i)
                info = retrieve(self.record, self.client, dst)
                self.assertEqual(info["text_origin"], "none")
                self.assertFalse((dst / "reading.txt").exists())

    def test_bad_xml_digest_does_not_count_even_with_right_doi(self):
        self.client.request.side_effect = lambda url, **_: (
            response(XML + b" ") if "opendata" in url else response(b"not an article"))
        result = retrieve(self.record, self.client, self.out)
        self.assertEqual(result["status"], "unavailable")
        self.assertEqual([x.name for x in self.out.iterdir()], ["access.json"])
        self.assertIn("checksum_mismatch", {v.get("reason") for v in result["attempts"]})

    def test_manuscript_and_retracted_source_return_a_reason_without_a_copy(self):
        for i, (fields, reason) in enumerate((({"is_manuscript": True, "license_code": "TDM"}, "manuscript"),
                                              ({"is_retracted": True}, "retracted"),
                                              ({"license_code": "not listed"}, "license_unconfirmed"),
                                              ({"doi": "10.1000/conflicting"}, "identifier_conflict"))):
            with self.subTest(fields=fields):
                replies = [{**manifest(), **fields}]
                if fields.get("is_manuscript"):
                    replies.append({"records": []})  # No published version found by the ID service.
                self.client.get_json.reset_mock()
                self.client.get_json.side_effect = replies
                dst = self.out / str(i)
                info = retrieve(self.record, self.client, dst)
                self.assertEqual(self.client.get_json.call_count, len(replies))
                self.assertEqual((info["status"], info["reason"]), ("unavailable", reason))
                self.assertEqual([x.name for x in dst.iterdir()], ["access.json"])
        self.client.request.assert_not_called()

    def test_inconsistent_publisher_license_is_not_overridden_by_manifest(self):
        self.client.get_json.return_value.update(xml_url=object_url("xml", ORIGINAL))
        self.client.request.return_value = response(ORIGINAL)
        report = retrieve(self.record, self.client, self.out)
        self.assertEqual(report["status"], "unavailable")
        self.assertFalse((self.out / "article.xml").exists())

    def test_converter_failure_preserves_network_status_and_hides_query(self):
        self.record.pmcid = ""
        self.client.get_json.side_effect = NetworkError("https://example.org/?token=private", status=429)
        info = retrieve(self.record, self.client, self.out)
        self.assertEqual(info["status"], "unavailable")
        self.assertTrue(any(r.get("http") == 429 for r in info["attempts"]))
        self.assertNotIn("private", (self.out / "access.json").read_text("utf8"))
