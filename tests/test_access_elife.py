"""The publisher's revision number need not equal the version DOI suffix."""
from __future__ import annotations

import hashlib
import importlib.util
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

from litsearch.access_checks import AccessIssue, inspect_article, parse_xml
from litsearch.access_elife import api_url, article, endpoint, published
from litsearch.models import Record
from litsearch.net import NetworkError, Response
from litsearch.open_access import retrieve
from tests.test_access_integrity import response
from tests.test_open_access import TITLE
from tests.test_pdf_regions import make_pdf

KEY = "10.7554/elife.123456"
API = "https://api.elifesciences.org/articles/123456"
CDN = "https://cdn.elifesciences.org/articles/123456/elife-123456-v1"
MIME = "application/vnd.elife.article-vor+json; version=8"
XML = f"""<article article-type="research-article"><front><article-meta>
<article-id pub-id-type="publisher-id">123456</article-id>
<article-id pub-id-type="doi">{KEY}</article-id>
<article-id pub-id-type="doi" specific-use="version">{KEY}.3</article-id>
<article-version article-version-type="publication-state">version of record</article-version>
<title-group><article-title>{TITLE}</article-title></title-group>
<permissions><license xmlns:xlink="http://www.w3.org/1999/xlink"
 xlink:href="https://creativecommons.org/licenses/by/4.0/"/></permissions></article-meta></front>
<body><p>{'A' * 180}</p><p>{'B' * 185}</p></body></article>""".encode()


def body(**changes):
    data = dict(status="vor", stage="published", id="123456", doi=KEY, title=TITLE, type="research-article",
                version=1, doiVersion=KEY + ".3", copyright={"license": "CC-BY-4.0"},
                xml=CDN + ".xml", pdf=CDN + ".pdf")
    return json.dumps({**data, **changes}).encode()


def printable(status):
    def first(p):
        p.setFont("Helvetica", 10)
        for i, text in enumerate((TITLE, "DOI: " + KEY, status, "This article is distributed under the terms of the",
                                  "Creative Commons Attribution License, which permits unrestricted use and",
                                  "redistribution provided that the original author and source are credited.")):
            p.drawString(30, 700 - 16 * i, text)

    def second(p):
        p.setFont("Helvetica", 10)
        for i in range(28):
            p.drawString(30, 700 - 16 * i, f"Public synthetic sample data and analysis. Line {i}.")

    return make_pdf([first, second])


class ElifeTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.rec = Record(TITLE, doi=KEY)
        self.version = published(body(), MIME, self.rec)

    def test_only_canonical_file_and_article_endpoints(self):
        self.assertEqual(api_url(KEY), API)
        for key in (KEY + ".3", KEY + ".sa0", KEY[:-1] + "a", "10.7554/other.123456", KEY + "?lookup"):
            self.assertFalse(api_url(key))
        for url in (API, CDN + ".xml", CDN + ".pdf"):
            self.assertTrue(endpoint(url))
            for bad in (url + "?token=private", url + "#part", url + "/..", url.replace("https:", "http:")):
                self.assertFalse(endpoint(bad))
        self.assertFalse(endpoint(CDN.replace("elife-123456", "elife-123457") + ".xml"))

    def test_require_authoritative_current_response_before_opening_files(self):
        for invalid in ({"status": "poa"}, {"type": "preprint"}, {"stage": "withdrawn"}, {"errors": ["x"]},
                        {"version": True}, {"id": "123457"}, {"version": 3}, {"doiVersion": KEY + ".3.sa1"},
                        {"title": "Other article"}, {"retracted": True}, {"correction": "pending"},
                        {"xml": "https://elsewhere.example/file"}, {"pdf": CDN + ".pdf?sig=value"},
                        {"copyright": {"license": "CC-BY-NC-4.0"}}, {"doi": KEY + ".3"}):
            with self.subTest(change=invalid), self.assertRaises(AccessIssue):
                published(body(**invalid), MIME, self.rec)
        with self.assertRaises(AccessIssue):
            published(body(), "application/json", self.rec)

    def test_separate_version_alias_must_be_labeled_and_exact(self):
        self.assertEqual(article(XML, self.version, self.rec, None).license_code, "CC BY")
        with self.assertRaises(AccessIssue):
            inspect_article(parse_xml(XML), self.rec, "")
        for source, change in ((b'version of record', b'reviewed preprint'), (b'specific-use="version"', b''),
                               (b'123456.3', b'123456.1'), (b'123456.3', b'123456.3.sa0'),
                               (b'123456</article-id>', b'123457</article-id>'),
                               (b'licenses/by/', b'licenses/by-nd/')):
            with self.subTest(key=source), self.assertRaises(AccessIssue):
                article(XML.replace(source, change), self.version, self.rec, None)

    def test_hold_on_conflict_without_falling_through_to_another_provider(self):
        client = Mock()
        client.request.return_value = Response(body(doiVersion="10.7554/elife.123457.3"), MIME, API, 200)
        result = retrieve(self.rec, client, self.root / "blocked", include_pdf=True)
        self.assertEqual(result["reason"], "version_conflict")
        self.assertEqual(result["files"], {})
        self.assertEqual(client.request.call_count, 1)
        client.get_json.assert_not_called()
        client.request.side_effect = NetworkError("offline", category="connection")
        result = retrieve(self.rec, client, self.root / "explicit", provider="elife")
        self.assertEqual(result["reason"], "connection")
        client.get_json.assert_not_called()

    def test_official_xml_is_never_rewritten(self):
        client = Mock()
        client.request.side_effect = [Response(body(), MIME, API, 200), response(XML)]
        result = retrieve(self.rec, client, self.root / "open")
        self.assertEqual([c.args[0] for c in client.request.call_args_list], [API, CDN + ".xml"])
        self.assertEqual(result["publisher_version"]["version_doi"], KEY + ".3")
        self.assertEqual(result["publisher_version"]["version"], 1)
        self.assertEqual(result["publisher_version"]["sha256"], hashlib.sha256(body()).hexdigest())
        self.assertEqual(result["status"], "matched_pending_review")
        self.assertIsNone(result["human_review"])
        self.assertEqual((self.root / "open" / "article.xml").read_bytes(), XML)
        self.assertEqual(result["pdf"]["status"], "not_requested")

    @unittest.skipUnless(importlib.util.find_spec("reportlab"), "reportlab")
    def test_pdf_must_also_have_a_version_of_record_label(self):
        for i, label in enumerate(("Version of Record", "Reviewed preprint")):
            client = Mock()
            client.request.side_effect = [Response(body(), MIME, API, 200), response(XML), response(printable(label))]
            out = self.root / str(i)
            info = retrieve(self.rec, client, out, provider="elife", include_pdf=True)
            self.assertEqual(client.request.call_args.args[0], CDN + ".pdf")
            self.assertEqual(info["platform"], "eLife")
            self.assertEqual((out / "article.pdf").exists(), i == 0)
            self.assertEqual(info["pdf"].get("reason"), None if not i else "version_conflict")
