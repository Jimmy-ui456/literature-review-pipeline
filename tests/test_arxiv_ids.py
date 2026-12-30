"""arXiv lookup by explicit base IDs never supplies journal identities or automatically follows links."""
from __future__ import annotations

import contextlib
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from litsearch import arxiv_feed as feed, arxiv_search as search, net, search_assistant
from scripts.run_synthetic_demo import network_blocked
from tests import enter_context
from tests.test_arxiv_search import IDENT, entry, feed as title_page

FIRST = IDENT.split("v")[0]
SECOND = "2401.12345"
IDS = (FIRST, SECOND)
QUERY = "\n".join("arXiv:" + k for k in IDS)
URL = f"https://export.arxiv.org/api/query?id_list={FIRST}%2C{SECOND}&max_results=2"


def response(*entries, keys=IDS):
    raw = title_page(*entries, term="numbers", size=len(keys))
    return raw.replace(b'ti:"numbers"&amp;id_list=', ("&amp;id_list=" + ",".join(keys)).encode())


class NumberTests(unittest.TestCase):
    def setUp(self):
        enter_context(self, network_blocked())
        self.dest = Path(enter_context(self, tempfile.TemporaryDirectory()))
        enter_context(self, patch("litsearch.access_transport._ARXIV_NEXT", {}))

    def test_must_choose_either_public_numbers_or_a_title_query(self):
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            self.assertEqual(search_assistant.main(["--arxiv", *QUERY.splitlines()]), 0)
        self.assertIn("1 次请求", output.getvalue())
        self.assertIn(SECOND, output.getvalue())
        self.assertEqual(feed.ids_url(IDS), URL)
        with self.assertRaises(ValueError):
            search.run(search.prepare(QUERY), self.dest)
        for bad in ("", "2305.00000", "2313.10012", FIRST + "?a=1", FIRST + "v2",
                    SECOND + "/text", "10.48550/arxiv." + SECOND, "2502.１２３４５"):
            with self.assertRaises(ValueError):
                search.prepare("arXiv:" + bad)
        for invalid in (QUERY + "\nother", "title\n" + QUERY, QUERY + "\nARXIV:" + SECOND,
                        "\n".join(f"arXiv:2501.{i:05d}" for i in range(1, 12))):
            with self.assertRaises(ValueError):
                search.prepare(invalid)
        for invalid in ((), (FIRST, FIRST), (1,), (SECOND + "v1",), ("?" + FIRST,)):
            with self.assertRaises(ValueError):
                feed.ids_url(invalid)

    def test_ids_are_a_set_bound_to_one_complete_response_and_restore_selected_order(self):
        other = entry(SECOND + "v1")
        data = response(other, entry())
        page, held = feed.parse_ids(data, IDS)
        self.assertEqual([p.identifier for p in page.entries], [IDENT, SECOND + "v1"])
        self.assertFalse(held)
        for bad in (response(entry()), response(entry(), entry()), response(entry(), entry("2402.12345v1")),
                    response(other, entry(), keys=IDS[::-1]), title_page(other, entry(), size=2),
                    data.replace(b"2</s:total", b"3</s:total"), data.replace(b"<id>", b"<id>fake</id><id>"),
                    data.replace(b">0</s:start", b">1</s:start"), data.replace(b"2</s:items", b"1</s:items"),
                    data.replace(b"v1", b"v0"), data[:-10], b"<!DOCTYPE feed>" + data):
            with self.assertRaises(ValueError):
                feed.parse_ids(bad, IDS)

    def test_a_bad_reference_or_withdrawal_quarantines_exactly_its_own_base_id(self):
        for invalid in (entry(doi="2010.1234/bad"), entry(summary="withdrawn by author"),
                        entry().replace("arxiv.org/pdf", "example.org/pdf")):
            page, held = feed.parse_ids(response(invalid, entry(SECOND + "v2")), IDS)
            self.assertEqual([p.identifier for p in page.entries], [SECOND + "v2"])
            self.assertEqual(set(held), {FIRST})

    def test_reference_titles_stay_local_and_differences_cannot_be_selected(self):
        title = "Beta+2 <sample> & text"
        raw = response(entry(SECOND + "v3", title="Beta-2"), entry(title="First Article"))
        q = search.prepare(f"arXiv:{FIRST} | First article.\r\narXiv:{SECOND} | {title}")
        self.assertEqual(q.identifiers, IDS)
        self.assertNotIn(title, q.preview())
        self.assertIn("本机", q.preview())
        with patch.object(net.HttpClient, "request", return_value=net.Response(raw, "application/atom+xml", URL, 200)) as send:
            result = search.run(q, self.dest, online=True)
            self.assertEqual(send.call_count, 1)
            self.assertEqual(send.call_args.args[0], URL)
            self.assertNotIn(title, str(send.call_args))
        page = result.report.read_text("utf8")
        self.assertIn("题名不一致", page)
        self.assertIn("Beta+2 &lt;sample&gt; &amp; text", page)
        self.assertIn("Beta-2", page)
        self.assertIn("查询编号", page)
        self.assertNotIn("命中词", page)
        table = (result.directory / "authors.csv").read_text("utf-8-sig")
        self.assertIn("查询编号", table)
        self.assertNotIn(SECOND, table)
        cat = search.catalog(result.directory)
        self.assertEqual(cat.query, q)
        self.assertEqual([r.identifier for r, _ in cat.rows], [IDENT])
        self.assertEqual(set(cat.held), {SECOND})
        with self.assertRaises(ValueError):
            cat.select([2], pdf=True)
        sel = cat.select([1], pdf=True)
        spec = result.directory / search._CAPTURE
        saved = json.loads(spec.read_bytes())
        for titles in ([], None, ["first"], ["old", []], ["", "bad"], ["a" * 2001, "b"], ["\u202e", "b"],
                       ["abc\nmalformed", "b"], [" x ", "b"], {"ref": [1, 2]}):
            spec.write_text(json.dumps({**saved, "titles": titles}), "utf8")
            with self.assertRaises(ValueError):
                search.catalog(result.directory)
        spec.write_text(json.dumps({**saved, "titles": ["First article.", "Beta-2"]}), "utf8")
        with self.assertRaises(ValueError):
            search.run(sel, self.dest, online=True)

    def test_id_paste_never_guesses_incomplete_or_mixed_pairs(self):
        a, b = QUERY.splitlines()
        for bad in (a + " | ", a + " | title\n" + b, a + "\tX\n" + b, a + " | bad\u200b",
                    a + "\tX\tY", a + " | bad\x0btext", a + " | " + "b" * 2001, a + " | ---", None):
            with self.assertRaises(ValueError):
                search.prepare(bad)
        q = search.prepare(a + "\tLine | A\n" + b + "\tTitle B")
        self.assertEqual(q.titles, ("Line | A", "Title B"))
        self.assertEqual(q.identifiers, IDS)

    def test_checked_replay_ignores_csv_and_does_not_call_unconfirmed_urls(self):
        raw = response(entry(doi="2010.1234/bad"), entry(SECOND + "v3", title="New results"))
        with patch.object(net.HttpClient, "request", return_value=net.Response(raw, "application/atom+xml", URL, 200)) as send:
            result = search.run(search.prepare(QUERY), self.dest, online=True)
            self.assertEqual((result.network, result.checked, result.total), (1, 1, 1))
            self.assertEqual(send.call_args.args[0], URL)
            self.assertEqual(send.call_count, 1)
        page = result.report.read_text("utf8")
        self.assertIn("暂缓 1", page)
        self.assertIn("未核对", page)
        self.assertNotIn("2010.1234", page)
        self.assertNotIn("arxiv.org/abs/" + IDENT, page)
        (result.directory / "authors.csv").write_text("https://example.invalid", "utf8")
        catalog = search.catalog(result.directory)
        self.assertEqual(catalog.select([1], pdf=False).selected[0][1].identifier, SECOND + "v3")
        self.assertIn(FIRST, catalog.held)
        capture = result.directory / search._CAPTURE
        saved = json.loads(capture.read_bytes())
        for patch_ in (dict(identifiers=[SECOND, FIRST]), dict(format="arxiv-titles-v1"),
                       dict(identifiers=[FIRST + "/x", SECOND]), dict(link="https://example.invalid")):
            capture.write_text(json.dumps({**saved, **patch_}), "utf8")
            with self.assertRaises(ValueError):
                search.catalog(result.directory)
        capture.write_text(json.dumps(saved), "utf8")
        (result.directory / "response-1.xml").write_bytes(response(entry(), entry(SECOND + "v2")))
        with self.assertRaises(ValueError):
            search.run(catalog.select([1], pdf=False), self.dest, online=True)

    def test_missing_or_redirected_response_keeps_an_explicit_failure_without_files(self):
        raw = response(entry(), entry(SECOND + "v2"))
        for reply in (net.Response(raw, "application/atom+xml", URL + "&other", 200),
                      net.Response(raw, "application/atom+xml", URL, 206), net.Response(raw[:-4], "", URL, 200)):
            with patch("litsearch.access_transport._ARXIV_NEXT", {}), patch.object(
                    net.HttpClient, "request", return_value=reply):
                result = search.run(search.prepare(QUERY), self.dest, online=True)
            self.assertEqual((result.checked, result.total), (0, 1))
            catalog = search.catalog(result.directory)
            self.assertTrue(catalog.failures)
            self.assertFalse(catalog.rows)
            self.assertFalse((result.directory / "response-1.xml").exists())
