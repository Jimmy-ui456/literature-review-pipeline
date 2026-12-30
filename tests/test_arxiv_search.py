"""Author searches must stay separate from the publication and approval pipelines."""
from __future__ import annotations

import contextlib
import csv
import io
import json
import tempfile
import unittest
from dataclasses import replace
from html import escape
from pathlib import Path, PureWindowsPath
from threading import Event
from unittest.mock import patch

from litsearch import access_transport, arxiv_feed, arxiv_files, arxiv_search, net, search_assistant
from litsearch.access_checks import AccessIssue
from scripts.run_synthetic_demo import network_blocked
from tests.test_pdf_regions import make_pdf

TERM = "visual learning"
IDENT = "2305.12345v2"
TITLE = "Visual learning with examples"
PAGE = "https://arxiv.org/abs/" + IDENT
PDF = "https://arxiv.org/pdf/" + IDENT
RIGHTS = "https://creativecommons.org/licenses/by/4.0/"
DATE = "2023-05-23T12:04:01Z"


def entry(key=IDENT, title=TITLE, doi="", summary="Description."):
    ref = (f'<x:doi>{doi}</x:doi><link rel="related" title="doi" href="https://doi.org/{doi}"/>' if doi else "")
    return f"""<entry><id>http://arxiv.org/abs/{key}</id><title>{escape(title)}</title>
    <author><name>Mei Kim</name></author><author><name>John Lee</name></author>
    <published>{DATE}</published><updated>{DATE}</updated><summary>{escape(summary)}</summary>
    <link rel="alternate" type="text/html" href="https://arxiv.org/abs/{key}"/>
    <link rel="related" type="application/pdf" title="pdf" href="https://arxiv.org/pdf/{key}"/>
    {ref}</entry>"""


def feed(*rows, term=TERM, size=20):
    return f"""<feed xmlns="http://www.w3.org/2005/Atom" xmlns:x="http://arxiv.org/schemas/atom"
    xmlns:s="http://a9.com/-/spec/opensearch/1.1/">
    <title>arXiv Query: search_query=ti:"{escape(term)}"&amp;id_list=&amp;start=0&amp;max_results={size}</title>
    <s:itemsPerPage>{size}</s:itemsPerPage><s:startIndex>0</s:startIndex>
    <s:totalResults>{len(rows)}</s:totalResults>{''.join(rows)}</feed>""".encode()


def page():
    return f"""<html><head><meta property="og:url" content="{PAGE}"><meta name="citation_title" content="{TITLE}">
    <meta name="citation_author" content="Kim, Mei"><meta name="citation_author" content="Lee, John">
    <meta name="citation_date" content="2023/05/23"><meta name="citation_online_date" content="2023/05/23">
    <meta name="citation_arxiv_id" content="{IDENT[:-2]}"><meta name="citation_pdf_url" content="{PDF[:-2]}">
    </head><body><a href="/pdf/{IDENT}">PDF</a><a class="has_license" href="{RIGHTS}">CC BY</a></body></html>"""


def pdf(key=IDENT, title=TITLE, names="Mei Kim   John Lee", other="", short=False, repeat="", byline=()):
    def first(c):
        lines = ((title, names, *byline, "Abstract", "arXiv:" + key) if byline
                 else (title, names, "arXiv:" + key, other, repeat, "Abstract"))
        for i, line in enumerate(lines):
            c.drawString(25, 711 - i * 17, line)
        for i in range(26):
            c.drawString(25, 602 - i * 18, f"Description of the dataset in this evaluation series {i}.")
    def second(c):
        for i in range(26):
            c.drawString(25, 700 - i * 18, f"Detailed discussion for learning experiment {i}.")
    return make_pdf([first] if short else [first, second])


class AuthorIdentityTests(unittest.TestCase):
    def setUp(self):
        self.paper, = arxiv_feed.parse(feed(entry()), TERM, 20).entries

    def test_counts_and_query_are_binding_including_on_empty_responses(self):
        self.assertFalse(arxiv_feed.parse(feed(), TERM, 20).entries)
        data = feed(entry())
        for raw in (data.replace(b"1</s:total", b"2</s:total"), data.replace(b"0</s:start", b"1</s:start"),
                    data[:-1], feed().replace(b"0</s:total", b"?<extra/></s:total"),
                    feed().replace(b"0</s:total", b"0.0</s:total"), feed(term="other"),
                    feed(size=50), feed(entry(), entry()), b"<!DOCTYPE feed>" + data):
            with self.subTest(raw=raw[:80]), self.assertRaises(ValueError):
                arxiv_feed.parse(raw, TERM, 20)

    def test_no_foreign_or_mixed_links_and_no_extra_identifier(self):
        data = feed(entry(doi="10.1234/TEST"))
        self.assertEqual(arxiv_feed.parse(data, TERM, 20).entries[0].doi, "10.1234/test")
        for old, new in ((b"/pdf/", b"/other/"), (b"arxiv.org/pdf", b"example.org/pdf"),
                         (b"v2", b"v0"), (b"v2", b"v2?q=yes"), (b"doi.org/", b"doi.example/"),
                         (b"2023-05", b"2023-13"), (b"2305.", b"2313."), (b"<id>", b"<id>x</id><id>"),
                         (b"<author>", b"<author><name>Both</name>"), (b"<x:doi>", b"<x:doi>10.1234/b</x:doi><x:doi>")):
            with self.subTest(new=new), self.assertRaises(ValueError):
                arxiv_feed.parse(data.replace(old, new), TERM, 20)

    def test_duplicate_terms_join_but_conflicting_versions_or_notices_hold_the_id(self):
        other = "learning"
        first = arxiv_feed.parse(feed(entry()), TERM, 20)
        def merge(item):
            return arxiv_feed.combine({TERM: first, other: arxiv_feed.parse(feed(item, term=other), other, 20)})
        self.assertEqual(merge(entry()), ([(self.paper, (TERM, other))], {}))
        for row in (entry(IDENT[:-1] + "3"), entry(title="Learning at home"), entry(summary="Withdrawn by author."),
                    entry(doi="10.1234/abc"), entry().replace("John Lee", "Other Author")):
            papers, held = merge(row)
            self.assertFalse(papers)
            self.assertIn(IDENT[:-2], held)
        self.assertFalse(arxiv_feed.combine({TERM: arxiv_feed.parse(feed(entry(title="Unrelated")), TERM, 20)})[0])

    def test_page_identity_and_license_are_separate(self):
        self.assertTrue(arxiv_files.check_page(page().encode(), self.paper))
        for target in ("", RIGHTS + "?foo", "https://example.com/", RIGHTS.replace("/by/", "/by-nc/")):
            self.assertFalse(arxiv_files.check_page(page().replace(RIGHTS, target).encode(), self.paper))
        self.assertFalse(arxiv_files.check_page(page().replace("</body>", f'<a class="has_license" href="{RIGHTS}">'
                                                                          "</a></body>").encode(), self.paper))
        for before, after in (("2023/05/23", "2023/05/24"), ("Lee, John", "Lin, John"), ("Kim, Mei", "Mei, Kim"),
                              (PAGE, PAGE + "2"), (TITLE, TITLE + "+"), ("/pdf/" + IDENT, "/pdf/2305.12345v1"),
                              ("CC BY", "Withdrawn"), ("</head>", '<meta name="citation_doi" content="10.1234/x">')):
            with self.subTest(after=after), self.assertRaises(AccessIssue):
                arxiv_files.check_page(page().replace(before, after).encode(), self.paper)

    def test_initials_need_multiple_distinct_ordered_full_name_lines_before_abstract(self):
        from dataclasses import replace

        p = replace(self.paper, authors=("M. Kim", "J. Lee"))
        def sample(lines, end="Abstract"):
            return "\n".join([TITLE, *lines, end, "Mei Kim", "John Lee", "arXiv:" + IDENT])
        authors = ["Mei Kim", "Applied Physics Laboratory", "John Lee", "Laboratory for Materials"]
        self.assertTrue(arxiv_files._heading(sample(authors), p))
        for lines in (["Mei Kim", "Andrew Lee"], ["Mei Kim", "John In Lee"], ["Mei Kim", "John Li"],
                      ["Mei Kim", "John Lee", "James Lee"], ["Mei Kim", "John Lee Jr."],
                      ["John Lee", "Mei Kim"], ["Mei Kim, John Lee"], ["Mei Kim", "Jane White", "John Lee"],
                      ["Mei Kim", "Abstract", "John Lee"], ["Mei Kim", "J Lee"], ["Mei Kim", "John Lee2"],
                      ["Mei Kim", "John Lee", "John Lee"], ["Mei Kim", "john.lee@example.org"],
                      ["Mei Kim", "Jane J. White", "John Lee"], ["Mei Kim", "John Lee", "Elena Von Smith"],
                      ["Mei Kim", "other@example.com", "John Lee"], ["Mei Kim", "John Lee", "Ph.D. Jane X"]):
            with self.subTest(lines=lines):
                self.assertFalse(arxiv_files._heading(sample(lines), p))
        for names in (("M. Kim",), ("M. Kim", "J. Kim"), ("M. J. Kim", "J. Lee"), ("M. Kim", "John Lee"),
                      ("Max Kim", "J. Lee"), ("M. Kim", "J. Lee", "S. Wang")):
            self.assertFalse(arxiv_files._heading(sample(authors), replace(p, authors=names)))
        self.assertFalse(arxiv_files._heading(sample(authors, end=""), p))

    def test_no_publication_doi_required_for_an_independent_authors_copy(self):
        self.assertEqual(arxiv_files.check_pdf(pdf(), self.paper), 2)
        for options in ({"key": "2305.12345v1"}, {"title": "Not " + TITLE}, {"names": "John Lee   Mei Kim"},
                        {"names": "Mei Kim"}, {"other": "arXiv:" + IDENT}, {"other": "arXiv:2305.12345v1"},
                        {"other": "RETRACTED"}, {"other": "doi:10.1234/something"}, {"short": True}):
            with self.subTest(options=options), self.assertRaises(AccessIssue):
                arxiv_files.check_pdf(pdf(**options), self.paper)
        self.assertFalse(self.paper.version.doi_matched)


class AuthorWorkflowTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.query = arxiv_search.prepare(TERM)
        self.url = arxiv_feed.url(TERM, 20)
        self.calls = []
        self.replies = {self.url: feed(entry()), PAGE: page().encode(), PDF: pdf()}
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(network_blocked())
        stack.enter_context(patch.object(net.HttpClient, "request", side_effect=self.send))
        stack.enter_context(patch.object(access_transport, "_ARXIV_NEXT", {}))
        stack.enter_context(patch.object(access_transport, "_ARXIV_LOCK", contextlib.nullcontext()))
        stack.enter_context(patch.object(Event, "wait", lambda obj, timeout=None: obj.is_set()))

    def send(self, url, **kwargs):
        self.calls.append(url)
        self.assertNotIn("data", kwargs)
        answer = self.replies[url]
        if isinstance(answer, Exception):
            raise answer
        return net.Response(answer, "text/plain", url, 200) if isinstance(answer, bytes) else answer

    def start(self):
        return arxiv_search.run(self.query, self.root, online=True)

    def test_only_the_query_is_sent_and_preview_is_offline(self):
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(search_assistant.main(["--arxiv", TERM]), 0)
        with self.assertRaises(ValueError):
            arxiv_search.run(self.query, self.root)
        local_path = str(PureWindowsPath("C:", r"\notes"))
        for value in ("x@y.test", "a:b", 'x" OR id:1234', "https://example.org", local_path, "t\u200b"):
            with self.subTest(term=value), self.assertRaises(ValueError):
                arxiv_search.prepare(value)
        self.assertFalse(self.calls)
        self.assertFalse(list(self.root.iterdir()))
        self.assertIn("ti%3A%22visual+learning%22", self.url)
        r = self.start()
        self.assertEqual(self.calls, [self.url])
        self.assertEqual((r.checked, r.total, r.network), (1, 1, 1))
        self.assertIn(PAGE, r.report.read_text(encoding="utf8"))
        self.assertFalse(list(r.directory.glob("*.pdf")))

    def test_replay_after_csv_edits_does_not_trust_saved_decisions(self):
        d = self.start().directory
        (d / "authors.csv").write_text("approved", encoding="utf8")
        catalog = arxiv_search.catalog(d)
        self.assertEqual(catalog.rows[0][0].title, TITLE)
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(search_assistant.main(["--arxiv-run", str(d)]), 0)
            self.assertEqual(search_assistant.main(["--arxiv-run", str(d), "--select", "1", "--with-pdf"]), 0)
        self.assertEqual(self.calls, [self.url])
        for values in ([], [True], [2], [1, 1], [0], ["1"]):
            with self.subTest(values=values), self.assertRaises(ValueError):
                catalog.select(values, pdf=True)
        sel = catalog.select([1], pdf=True)
        forged = replace(sel, selected=((1, replace(catalog.rows[0][0], title="Other")),))
        with self.assertRaises(ValueError):
            arxiv_search.run(forged, self.root, online=True)
        with self.assertRaises(ValueError):
            arxiv_search.run(sel, d, online=True)
        (d / "response-1.xml").write_bytes(feed(entry("2305.12346v1")))
        with self.assertRaises(ValueError):
            arxiv_search.run(sel, self.root, online=True)
        self.assertEqual(self.calls, [self.url])

    def test_offline_capture_numbers_and_response_paths_cannot_be_redirected(self):
        d = self.start().directory
        path = d / "arxiv-search.json"
        original = json.loads(path.read_bytes())
        for changes in ({"size": True}, {"terms": []}, {"responses": [{"file": "../other"}]},
                        {"responses": [{"error": "spoofed"}]}, {"terms": ["other"]},
                        {"format": "other"}, {"terms": ["hello\nthere"]}):
            path.write_text(json.dumps({**original, **changes}), encoding="utf8")
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                arxiv_search.catalog(d)
        self.assertEqual(self.calls, [self.url])

    def test_notice_and_tampered_or_unlicensed_pages_never_trigger_a_pdf_request(self):
        d = self.start().directory
        sel = arxiv_search.catalog(d).select([1], pdf=True)
        for value in (page().replace(RIGHTS, "unknown"), page().replace("Lee, John", "Other"),
                      page() + "withdrawn", page().replace("v2", "v3")):
            self.replies[PAGE] = value.encode()
            r = arxiv_search.run(sel, self.root, online=True)
            self.assertEqual((r.checked, r.network), (0, 1))
            self.assertFalse(list(r.directory.glob("*.pdf")))
        self.assertNotIn(PDF, self.calls)

    def test_consent_for_page_is_not_consent_for_file_and_result_is_pending(self):
        d = self.start().directory
        catalog = arxiv_search.catalog(d)
        only = arxiv_search.run(catalog.select([1], pdf=False), self.root, online=True)
        self.assertEqual((only.checked, only.network), (1, 1))
        self.assertEqual(self.calls, [self.url, PAGE])
        result = arxiv_search.run(catalog.select([1], pdf=True), self.root, online=True)
        self.assertEqual((result.checked, result.network), (1, 2))
        self.assertEqual(self.calls[-2:], [PAGE, PDF])
        check, = json.loads((result.directory / "version-checks.json").read_bytes())["checks"]
        self.assertEqual((check["status"], check["pages"]), ("manuscript_pending_review", 2))
        self.assertIsNone(check["human_review"])
        self.assertEqual((result.directory / check["file"]).read_bytes(), self.replies[PDF])
        self.assertFalse(list(self.root.rglob("*review_ready*")))
        self.assertFalse(list(self.root.rglob("literature_records.json")))

    def test_initials_in_a_version_record_stay_visible_in_receipt_and_report(self):
        self.replies[self.url] = feed(entry().replace("Mei Kim", "M. Kim").replace("John Lee", "J. Lee"))
        self.replies[PAGE] = page().replace("Kim, Mei", "Kim, M.").replace("Lee, John", "Lee, J.").encode()
        self.replies[PDF] = pdf(names="Mei Kim", byline=("University of Science", "John Lee"))
        selection = arxiv_search.catalog(self.start().directory).select([1], pdf=True)
        result = arxiv_search.run(selection, self.root, online=True)
        check, = json.loads((result.directory / "version-checks.json").read_bytes())["checks"]
        self.assertEqual(check["status"], "manuscript_pending_review")
        note, = check["identity_notes"]
        self.assertIn("首字母", note)
        self.assertIn(note, result.report.read_text(encoding="utf-8"))
        self.assertIsNone(check["human_review"])
        self.replies[PDF] = pdf(names="Mei Kim", byline=("Jane J. White", "John Lee"))
        blocked = arxiv_search.run(selection, self.root, online=True)
        check, = json.loads((blocked.directory / "version-checks.json").read_bytes())["checks"]
        self.assertNotIn("identity_notes", check)
        self.assertNotIn("file", check)

    def test_cc0_requires_a_single_exact_article_declaration_and_keeps_its_own_credit(self):
        folder = self.start().directory
        catalog = arxiv_search.catalog(folder)
        link = "https://creativecommons.org/publicdomain/zero/1.0/"
        source = page().replace(RIGHTS, link.replace("https:", "http:")).replace("CC BY", "CC0")
        self.replies[PAGE] = source.encode()
        page_result = arxiv_search.run(catalog.select([1], pdf=False), self.root, online=True)
        self.assertEqual(self.calls, [self.url, PAGE])
        self.assertTrue(page_result.report.is_file())
        request = catalog.select([1], pdf=True)
        self.assertIn("CC0 1.0", request.preview())
        result = arxiv_search.run(request, self.root, online=True)
        self.assertEqual(self.calls[-2:], [PAGE, PDF])
        check, = json.loads((result.directory / "version-checks.json").read_bytes())["checks"]
        self.assertEqual((check["license"], check["status"]), ("CC0 1.0", "manuscript_pending_review"))
        self.assertEqual((result.directory / check["file"]).read_bytes(), self.replies[PDF])
        self.assertIsNone(check["human_review"])
        self.assertIn(f'href="{link}">CC0 1.0</a>', result.report.read_text("utf-8"))
        self.assertNotIn(RIGHTS, result.report.read_text("utf-8"))
        for other in (link + "?x", link + "#extra", link.replace(".org", ".org.example.com"),
                      link.replace("zero", "mark"), "http://arxiv.org/licenses/nonexclusive-distrib/1.0/"):
            self.replies[PAGE] = page().replace(RIGHTS, other).encode()
            blocked = arxiv_search.run(request, self.root, online=True)
            self.assertEqual((blocked.checked, blocked.network, self.calls[-1]), (0, 1, PAGE))
        for other in (source.replace('class="has_license"', 'class="metadata_license"'),
                      source + f'<a class="has_license" href="{RIGHTS}">License</a>',
                      source.replace("Lee, John", "Kim, Mei")):
            self.replies[PAGE] = other.encode()
            blocked = arxiv_search.run(request, self.root, online=True)
            self.assertEqual((blocked.checked, blocked.network, self.calls[-1]), (0, 1, PAGE))

    def test_template_doi_is_held_locally_even_when_printed_twice(self):
        initial = self.start().directory
        selection = arxiv_search.catalog(initial).select([1], pdf=True, check_doi=True)
        resolver = "https://doi.org/10.1145/nnnnnnn.nnnnnnn"
        for second in ("", resolver):
            self.replies[PDF] = pdf(other=resolver, repeat=second)
            result = arxiv_search.run(selection, self.root, online=True)
            check, = json.loads((result.directory / "version-checks.json").read_bytes())["checks"]
            self.assertEqual((check["status"], check["page_verified"]), ("placeholder_doi", True))
            self.assertNotIn("printed_doi", check)
            self.assertFalse(list(result.directory.glob("*.pdf")))
            self.assertIn("模板占位", result.report.read_text(encoding="utf8"))
            self.assertEqual(result.network, 2)
        self.assertEqual(self.calls, [self.url, PAGE, PDF, PAGE, PDF])

    def test_printed_doi_requires_opt_in_and_corroboration_before_saving(self):
        d = self.start().directory
        key = "10.1234/demo.12"
        resolver = "https://doi.org/" + key
        registry = "https://api.crossref.org/works/" + key
        rec = dict(DOI=key, prefix="10.1234", title=[TITLE], URL=resolver, source="Crossref", member="123",
                   type="proceedings-article", author=[{"family": "Kim", "given": "Mei"},
                                                       {"family": "Lee", "given": "John"}])
        self.replies[PDF] = pdf(names="Mei Kim  John Lee", other=resolver)
        catalog = arxiv_search.catalog(d)
        with self.assertRaises(ValueError):
            catalog.select([1], pdf=False, check_doi=True)
        explicit = catalog.select([1], pdf=True, check_doi=True)
        self.assertIn("Crossref", explicit.preview())
        no_doi = arxiv_search.run(explicit, self.root, online=True)
        self.assertEqual((no_doi.checked, no_doi.network), (0, 2))
        self.replies[PDF] = pdf(other=resolver, repeat=resolver)
        held = arxiv_search.run(catalog.select([1], pdf=True), self.root, online=True)
        self.assertEqual((held.checked, held.network), (0, 2))
        self.assertNotIn(registry, self.calls)
        self.assertIn("Crossref", held.report.read_text(encoding="utf8"))
        self.assertFalse(list(held.directory.glob("*.pdf")))
        for patchwork in ({"title": ["Other"]}, {"author": rec["author"][::-1]}, {"updated-by": []},
                          {"type": "book"}, {"DOI": "10.1234/no"}, {"relation": {"is-version-of": []}}, {}):
            with self.subTest(changes=patchwork):
                work = {"status": "ok", "message-type": "work", "message": {**rec, **patchwork}}
                self.replies[registry] = json.dumps(work).encode()
                result = arxiv_search.run(explicit, self.root, online=True)
                self.assertEqual(self.calls[-3:], [PAGE, PDF, registry])
                self.assertEqual(result.network, 3)
                self.assertEqual(bool(result.checked), not patchwork)
                self.assertEqual(bool(list(result.directory.glob("*.pdf"))), not patchwork)
                if not patchwork:
                    row, = json.loads((result.directory / "version-checks.json").read_bytes())["checks"]
                    self.assertEqual((row["printed_doi"], row["status"]), (key, "manuscript_pending_review"))
                    self.assertEqual(row["science_approval"], "none")

    def test_no_registration_request_for_ambiguous_or_unverified_files(self):
        d = self.start().directory
        sel = arxiv_search.catalog(d).select([1], pdf=True, check_doi=True)
        link = "https://doi.org/10.1234/demo.12"
        for changes in ({"other": link + "9"}, {"other": link + "?cookie=1"}, {"title": "Different"},
                        {"other": "doi:10.1234/demo.12"}, {"names": "Mei Lin"}, {"key": "2305.12345v3"},
                        {"short": True}):
            with self.subTest(changes=changes):
                self.replies[PDF] = pdf(**{"other": link, "repeat": link, **changes})
                r = arxiv_search.run(sel, self.root, online=True)
                self.assertEqual((r.checked, r.network), (0, 2))
                self.assertFalse(list(r.directory.glob("*.pdf")))

    def test_failure_or_redirect_is_not_a_completed_query_and_refusal_stops_followups(self):
        self.replies[self.url] = net.Response(feed(entry()), "text/html", "https://example.org/", 200)
        self.assertEqual(self.start().checked, 0)
        self.replies[self.url] = net.NetworkError("slow", status=429, category="http")
        q = arxiv_search.prepare(TERM + "\nother")
        result = arxiv_search.run(q, self.root, online=True)
        self.assertEqual((result.checked, result.total, result.network), (0, 2, 1))
        self.assertEqual(len(arxiv_search.catalog(result.directory).failures), 2)
        stop = Event()
        stop.set()
        self.assertEqual(arxiv_search.run(q, self.root, online=True, cancelled=stop).network, 0)

    def test_untrusted_label_cannot_create_an_html_link_or_csv_formula(self):
        self.replies[self.url] = feed(entry(title='=Visual learning <a href="file:///x">'))
        result = self.start()
        self.assertNotIn('<a href="file:', result.report.read_text(encoding="utf8"))
        with (result.directory / "authors.csv").open(encoding="utf-8-sig") as stream:
            row, = csv.DictReader(stream)
        self.assertTrue(row["题名"].startswith("'="))
