"""Keep linked author manuscripts separate from the version of record."""
from __future__ import annotations

import csv
import importlib.util
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from litsearch import access_arxiv as ax, access_batch as batch, access_transport as transport
from litsearch.access_checks import AccessIssue
from litsearch.access_index import alex_work
from litsearch.models import Record
from litsearch.net import HttpClient, NetworkError, Response
from litsearch.open_access import retrieve
from tests.test_access_batch import save
from tests.test_access_index import index, article_pdf
from tests.test_open_access import DOI, TITLE


KEY = "2107.12345"
REF = ax.Reference(KEY, True)
V = ax.Version(KEY + "v3", True)
PUBLISHER = "https://doi.org/" + DOI
RECORD = Record(TITLE, doi=DOI, authors=["Test Author"])
FEED = f"""<feed xmlns="http://www.w3.org/2005/Atom" xmlns:ax="http://arxiv.org/schemas/atom"
 xmlns:o="http://a9.com/-/spec/opensearch/1.1/">
 <o:totalResults>1</o:totalResults><o:startIndex>0</o:startIndex><o:itemsPerPage>1</o:itemsPerPage>
 <entry><id>{V.page}</id><title>{TITLE}</title><summary>Research abstract.</summary>
 <author><name>Test Author</name></author><ax:doi>{DOI}</ax:doi>
 <link rel="alternate" href="{V.page}"/><link type="application/pdf" href="{V.pdf}"/></entry></feed>"""
PAGE = f"""<html><head><meta property="og:url" content="{V.page}"><meta name="citation_arxiv_id" content="{KEY}">
<meta name="citation_doi" content="{DOI}"><meta name="citation_title" content="{TITLE}">
<meta name="citation_pdf_url" content="https://arxiv.org/pdf/{KEY}"></head><body>
<a class="has_license" href="https://creativecommons.org/licenses/by/4.0/">license</a>
<a href="/pdf/{V.identifier}">PDF</a></body></html>"""


def work():
    data = index(DOI, None)
    data["locations"][0].update(doi=PUBLISHER, is_oa=False, license=None, license_id=None)
    data["ids"]["arxiv"] = "https://arxiv.org/abs/" + KEY
    data["locations"].append(dict(
        id="pmh:oai:arXiv.org:" + KEY, is_oa=True, is_accepted=False, is_published=False,
        version="submittedVersion", landing_page_url="http://arxiv.org/abs/" + KEY,
        pdf_url="https://arxiv.org/pdf/" + KEY, doi="https://doi.org/10.48550/arxiv." + KEY,
        source=dict(id="https://openalex.org/S4306400194", type="repository"),
        license="cc-by", license_id="https://openalex.org/licenses/cc-by"))
    return data


def client(data=None, *, feed=FEED, page=PAGE, pdf=b"not a PDF"):
    fake = Mock()
    fake.get_json.side_effect = [{"records": []}, {"hitCount": 0, "resultList": {"result": []}}, data or work()]
    fake.request.side_effect = [Response(feed.encode(), "application/atom+xml", REF.api, 200),
                                Response(page.encode(), "text/html", V.page, 200),
                                Response(pdf, "application/pdf", V.pdf, 200)]
    return fake


class ManuscriptTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def test_publication_and_author_ids_must_independently_agree(self):
        self.assertEqual(alex_work(work(), RECORD).manuscript, REF)
        for n, patch_ in [(0, {"landing_page_url": ""}), (0, {"doi": None}), (0, {"is_published": False}),
                          (1, {"source": {}}), (1, {"version": "publishedVersion"}), (1, {"is_oa": 1}),
                          (1, {"doi": PUBLISHER}), (1, {"id": "pmh:oai:arXiv.org:2107.11111"}),
                          (1, {"pdf_url": V.pdf}), (1, {"landing_page_url": "https://bad.test/abs/" + KEY})]:
            data = work()
            data["locations"][n].update(patch_)
            with self.subTest(change=patch_):
                self.assertIsNone(alex_work(data, RECORD).manuscript)
        data = work()
        data["locations"].append(data["locations"][-1])
        self.assertIsNone(alex_work(data, RECORD).manuscript)

    def test_unversioned_or_external_files_and_invalid_keys_not_sent(self):
        for u in [REF.api, V.page, V.pdf]:
            self.assertTrue(ax.endpoint(u))
            for bad in [u + "#", u + "&key=private", u.replace("https:", "http:"), u.replace(".org", ".org.bad"),
                        u.replace(KEY, "2113.12345"), u.replace(KEY, "../" + KEY)]:
                self.assertFalse(ax.endpoint(bad), bad)
        self.assertFalse(ax.endpoint(V.pdf[:-2]))
        self.assertFalse(ax.landing(KEY + '" onclick="evil'))
        self.assertFalse(ax.landing(None))

    def test_identifier_is_bound_to_the_month_and_sequence_format(self):
        for value in ("0704.0001", "1412.9999", "1501.00001", "2612.12345"):
            self.assertTrue(ax.landing(value + "v1"))
            self.assertTrue(ax.endpoint(ax.Reference(value, False).api))
        for value in ("0703.0021", "0704.0000", "1412.99999", "1501.0001", "2406.00000",
                      "1500.12031", "1813.12133", "1234.12345", "2507.12345v0", "2612.12345/"):
            self.assertFalse(ax.landing(value))
            self.assertFalse(ax.endpoint(ax.Reference(value, False).api))

    def test_pause_and_interval_shared_across_jobs_in_this_process(self):
        with patch.object(transport, "_ARXIV_NEXT", {}), patch.object(transport.time, "monotonic", return_value=1), \
                patch.object(HttpClient, "request") as send:
            send.return_value.body = b""
            first, second = transport.ReadingClient(), transport.ReadingClient()
            with patch.object(second.cancelled, "wait", return_value=False) as wait:
                first.request(REF.api)
                second.request(REF.api)
                self.assertGreaterEqual(wait.call_args.args[0], 3)
                first.request(V.page)
                second.request(V.pdf)
                self.assertGreaterEqual(wait.call_args.args[0], 15)
            second.cancelled.set()
            with self.assertRaises(NetworkError):
                second.request(V.pdf)
            self.assertEqual(send.call_count, 4)

    def test_indexed_url_alone_never_triggers_author_lookup(self):
        c = client()
        result = retrieve(RECORD, c, self.root / "no", include_pdf=True)
        c.request.assert_not_called()
        self.assertEqual(result["status"], "unavailable")
        self.assertEqual(result["author_version"]["status"], "indexed")
        self.assertFalse(result["files"])

    def test_no_copy_for_missing_or_unknown_rights_or_absent_doi(self):
        for i, opts in enumerate([{"license": None}, {"license_id": None}, {"license": "cc-by-sa"}, {}]):
            data = work()
            data["locations"][-1].update(opts)
            feed = FEED if opts else FEED.replace(f"<ax:doi>{DOI}</ax:doi>", "")
            c = client(data, feed=feed)
            r = retrieve(RECORD, c, self.root / str(i), include_pdf=True, check_arxiv=True)
            self.assertEqual(c.request.call_count, 1)
            self.assertEqual(r["author_version"]["url"], V.page)
            self.assertEqual(r["author_version"]["doi_matched"], bool(opts))
            self.assertFalse(r["files"])

    def test_one_confirmed_author_query_alone_sends_nothing_to_the_file_service(self):
        c = client()
        r = retrieve(RECORD, c, self.root / "meta", check_arxiv=True)
        self.assertEqual(r["author_version"]["identifier"], V.identifier)
        self.assertEqual(c.request.call_count, 1)
        self.assertEqual(c.request.call_args.args[0], REF.api)

    def test_conflicts_never_display_a_misleading_link(self):
        for i, bad in enumerate([FEED.replace(TITLE, "Other title"), FEED.replace("Test Author", "Someone"),
                                 FEED.replace(DOI, "10.1234/other"), FEED.replace("Research", "Withdrawn"),
                                 FEED.replace(V.page, V.page[:-1] + "2"), FEED.replace(KEY, "2201.11111")]):
            c = client(feed=bad)
            r = retrieve(RECORD, c, self.root / str(i), check_arxiv=True, include_pdf=True)
            self.assertEqual(c.request.call_count, 1)
            self.assertEqual(r["author_version"]["status"], "conflict")
            self.assertFalse(r["author_version"]["url"])
            self.assertFalse(r["files"])

    def test_single_valid_version_and_explicit_license_required(self):
        self.assertEqual(ax.check_feed(FEED.encode(), REF, RECORD), V)
        self.assertEqual(ax.check_license(PAGE.encode(), V, RECORD), "CC BY 4.0")
        for bad in [FEED.replace("1</o:total", "2</o:total"), FEED.replace("<entry>", "<entry/><entry>"),
                    FEED.replace("<id>", "<id>err</id><id>"), FEED.replace("2005/Atom", "2005/Other"),
                    FEED.replace("summary", "other"), "<!DOCTYPE feed>" + FEED, FEED[:-1]]:
            with self.assertRaises(AccessIssue):
                ax.check_feed(bad.encode(), REF, RECORD)
        for bad in [PAGE.replace("/by/", "/by-nc/"), PAGE.replace(V.page, V.page[:-1]),
                    PAGE.replace("has_license", "other"), PAGE + PAGE, PAGE.replace("citation_doi", "comment"),
                    PAGE.replace("/pdf/" + V.identifier, "/pdf/" + KEY), PAGE.replace(TITLE, "Other study")]:
            with self.assertRaises(AccessIssue):
                ax.check_license(bad.encode(), V, RECORD)

    @unittest.skipUnless(importlib.util.find_spec("reportlab"), "reportlab")
    def test_pdf_needs_printed_version_title_and_unique_doi(self):
        flag = "arXiv:" + V.identifier
        self.assertEqual(ax.check_pdf(article_pdf(DOI, flag=flag), V, RECORD), 2)
        for change in [dict(flag=""), dict(flag=flag + "1"), dict(flag=flag, doi="10.1111/other"),
                       dict(flag=flag, title="Other work"), dict(flag=flag, short=True)]:
            with self.assertRaises(AccessIssue):
                ax.check_pdf(article_pdf(**{"doi": DOI, **change}), V, RECORD)

    @unittest.skipUnless(importlib.util.find_spec("reportlab"), "reportlab")
    def test_manifest_counts_and_filename_keep_author_copy_separate(self):
        book = self.root / "snapshot" / "screen"
        save(book, [RECORD.to_dict()])
        cat = batch.catalog(book)
        with self.assertRaises(ValueError):
            cat.select([1], provider="pmc", check_arxiv=True)
        self.assertNotIn("arxiv.org", cat.select([1]).preview())
        plan = cat.select([1], include_pdf=True, check_arxiv=True)
        self.assertIn("export.arxiv.org", plan.preview())
        self.assertNotIn(TITLE, plan.preview())
        raw = article_pdf(DOI, flag="arXiv:" + V.identifier)
        with patch.object(batch, "ReadingClient", return_value=client(pdf=raw)):
            result = batch.run(plan, self.root, online=True)
        directory = result.directory
        self.assertEqual(result.checked, 0)
        counts = json.loads((directory / "summary.json").read_bytes())["counts"]
        self.assertEqual((counts["pdf"], counts["matched"], counts["author_links"], counts["author_copies"]),
                         (0, 0, 1, 1))
        receipt = json.loads((directory / "paper-0001/access.json").read_bytes())
        self.assertEqual((receipt["status"], receipt["pdf"]["status"]), ("unavailable", "unavailable"))
        self.assertEqual((receipt["ai_status"], receipt["human_review"]), ("pending", None))
        self.assertEqual((directory / "paper-0001/author-manuscript.pdf").read_bytes(), raw)
        self.assertFalse((directory / "paper-0001/article.pdf").exists())
        self.assertIn(V.page, result.report.read_text("utf8"))
        with (directory / "access.csv").open(encoding="utf-8-sig", newline="") as src:
            self.assertEqual(next(csv.DictReader(src))["作者稿入口"], V.page)
        from litsearch.access_history import inspect

        saved = inspect(cat, directory)
        self.assertEqual(saved.manuscripts, {1})
        self.assertIn("作者稿", saved.label(1))
        self.assertNotIn(1, saved.attempted | saved.published)
        self.assertEqual(saved.skip, {1})
        self.assertFalse(cat.suggest(history=saved))
        (directory / "paper-0001/author-manuscript.pdf").write_bytes(b"x" + raw[1:])
        self.assertEqual(inspect(cat, directory).unchecked, {1})
