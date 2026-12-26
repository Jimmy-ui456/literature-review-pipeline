from __future__ import annotations

import contextlib
import hashlib
import io
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from litsearch.models import Record
from litsearch.net import NetworkError
from litsearch.open_access import article_body, converted_id, main, plos_file, pmc_files, retrieve
from litsearch.pdfs import add_candidate_pdf_urls

TITLE = "Examples of optical sensors with structured measurement data"
DOI = "10.1000/optical-example"
PMC = "PMC123"
XML = (f'<article article-type="research-article"><front><article-meta>'
       f'<article-id pub-id-type="doi">{DOI}</article-id><article-id pub-id-type="pmcid">{PMC}</article-id>'
       f'<title-group><article-title>{TITLE}</article-title></title-group></article-meta></front>'
       f'<body><p>{"A" * 160}</p><p>{"B" * 166}</p></body></article>').encode()


def manifest(xml=XML):
    checksums = {"pdf": "a" * 32, "xml": hashlib.md5(xml, usedforsecurity=False).hexdigest()}
    return dict(doi=DOI, pmcid=PMC, version=1, title=TITLE, is_pmc_openaccess=True, is_manuscript=False,
                is_retracted=False, license_code="CC BY",
                **{k+"_url": f"s3://pmc-oa-opendata/{PMC}.1/{PMC}.1.{k}?md5={digest}" for k, digest in checksums.items()})


class OpenAccessTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.out = Path(temp.name) / "reading"
        self.rec = Record(TITLE, doi=DOI, pmcid=PMC)
        self.client = Mock()
        self.client.get_json.return_value = manifest()
        self.client.request.return_value = SimpleNamespace(body=XML)

    def test_manifest_rejects_inconsistent_notices_versions_and_licenses(self):
        for key, val in (("pmcid", "PMC9"), ("version", True), ("license_code", None), ("doi", "10.1000/no"),
                         ("title", "Other title"), ("is_retracted", True), ("is_manuscript", True),
                         ("is_pmc_openaccess", 1)):
            with self.subTest(key=key):
                self.client.get_json.return_value = {**manifest(), key: val}
                self.assertEqual(pmc_files(self.rec, PMC, self.client, 1), {})

    def test_does_not_follow_arbitrary_manifest_location(self):
        self.client.get_json.return_value["pdf_url"] = "https://example.org/other.pdf"
        self.assertEqual(set(pmc_files(self.rec, PMC, self.client, 1)), {"xml"})
        self.assertEqual(plos_file("10.1371/journal.pone.01234?other", "printable"), "")

    def test_converter_requires_exact_doi_and_one_result(self):
        r = {"doi": DOI, "pmcid": PMC}
        self.assertEqual(converted_id({"records": [r]}, DOI), PMC)
        for rows in ([r, r], [{**r, "doi": "10.1000/b"}], [{**r, "pmcid": "PMC1/other"}], [{}], None):
            self.assertFalse(converted_id({"records": rows}, DOI))

    def test_pdf_discovery_puts_open_file_before_landing_page(self):
        self.client.get_json.side_effect = [{"records": [{"doi": DOI, "pmcid": PMC}]}, {}, manifest()]
        self.rec.pmcid = ""
        add_candidate_pdf_urls(self.rec, client=self.client, email="")
        self.assertEqual(self.rec.pdf_urls[0], "https://pmc-oa-opendata.s3.amazonaws.com/PMC123.1/PMC123.1.pdf")
        self.assertEqual(self.rec.pdf_identity_status, "unverified")

    def test_article_requires_title_identifier_and_paragraphs_in_body(self):
        self.assertGreater(len(article_body(XML, self.rec, PMC)), 300)
        for bad in (XML.replace(b"PMC123", b"PMC456"), XML.replace(DOI.encode(), b"10.1000/fake"),
                    XML.replace(TITLE.encode(), b"wrong"), XML.replace(b"research-article", b"correction"),
                    XML.replace(b"body", b"abstract"), b'<!ENTITY x "value">' + XML, XML.replace(b"A"*160, b"")):
            with self.assertRaises(ValueError):
                article_body(bad, self.rec, PMC)

    def test_uses_europe_pmc_after_unmatched_response(self):
        # Isolate a content failure from a checksum conflict, which must stop all routes.
        html = b"<html>Not an article</html>"
        self.client.get_json.return_value = manifest(html)
        self.client.request.side_effect = [SimpleNamespace(body=html), SimpleNamespace(body=XML)]
        info = retrieve(self.rec, self.client, self.out)
        self.assertEqual(info["platform"], "Europe PMC")
        self.assertIsNone(info["human_review"])
        self.assertEqual(self.rec.identity_status, "unverified")
        self.assertEqual((self.out / "article.xml").read_bytes(), XML)
        with self.assertRaises(ValueError):
            retrieve(self.rec, self.client, self.out)
        self.assertEqual(self.client.request.call_count, 2)

    def test_failed_sources_do_not_create_article(self):
        self.client.request.side_effect = NetworkError("failed", status=503)
        info = retrieve(self.rec, self.client, self.out)
        self.assertEqual(info["status"], "unavailable")
        self.assertEqual([f.name for f in self.out.iterdir()], ["access.json"])

    def test_doi_resolution_can_use_confirmed_europe_pmc_record(self):
        self.rec.pmcid = ""
        self.client.get_json.side_effect = [NetworkError("unavailable"),
            {"hitCount": 1, "resultList": {"result": [dict(title=TITLE, doi=DOI, pmcid=PMC, isOpenAccess="Y")]}},
            manifest()]
        result = retrieve(self.rec, self.client, self.out)
        self.assertEqual(result["status"], "matched_pending_review")
        self.assertEqual(result["platform"], "PMC Open Data")
        self.client.request.assert_called_once()

    def test_publisher_fallback_needs_independent_open_license(self):
        self.rec.doi = "10.1371/journal.pone.0101001"
        self.client.get_json.side_effect = NetworkError("missing")
        body = XML.replace(DOI.encode(), self.rec.doi.encode())
        self.client.request.return_value = SimpleNamespace(body=body)
        self.assertEqual(retrieve(self.rec, self.client, self.out)["status"], "unavailable")
        cc = (b'<permissions><license xmlns:xlink="http://www.w3.org/1999/xlink" '
              b'xlink:href="https://creativecommons.org/licenses/by/4.0/"/></permissions>')
        self.client.request.return_value = SimpleNamespace(body=body.replace(b"</article-meta>", cc+b"</article-meta>"))
        result = retrieve(self.rec, self.client, self.out.parent / "licensed")
        self.assertEqual(result["platform"], "PLOS ONE")
        self.assertFalse(result["manifest_verified"])

    def test_defaults_to_preview_and_conflicts_do_not_request(self):
        with patch("litsearch.open_access.HttpClient") as net, contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(main(["--title", TITLE, "--doi", DOI, "--out-dir", str(self.out)]), 0)
            net.assert_not_called()
        self.rec.identity_status = "metadata_conflict"
        with self.assertRaises(ValueError):
            retrieve(self.rec, self.client, self.out)
        self.client.get_json.assert_not_called()
        self.assertFalse(self.out.exists())
