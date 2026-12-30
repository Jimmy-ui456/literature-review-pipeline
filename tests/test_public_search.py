"""Consent, recovery and offline screening for the public keyword window."""
from __future__ import annotations

import contextlib
import csv
import hashlib
import io
import json
import sys
from pathlib import Path, PureWindowsPath
import tempfile
import unittest
from threading import Event
from unittest.mock import MagicMock, patch
from urllib.parse import parse_qs, urlsplit

from litsearch import discovery, public_search as search, search_assistant as window
from litsearch.net import NetworkError
from scripts.run_synthetic_demo import network_blocked
from tests.test_discovery import FakeClient, article, crossref_article, crossref_page, page


def read(path):
    return json.loads(path.read_bytes())


def hits(url):
    parts = urlsplit(url)
    params = parse_qs(parts.query)
    term = params["query"][0].removeprefix('TITLE_ABS:"').removesuffix('"')
    sample = "2" if term == "photonic fibre" else "1"
    if parts.hostname == "www.ebi.ac.uk":
        return page(rows=[article("10" + sample, term + " paper", abstractText=term)])
    return crossref_page([dict(crossref_article("case" + sample, term + " trial"), type="journal-article")])


def long_search(url):
    """Only two of four routes have a second page. One of those has a third."""
    p = parse_qs(urlsplit(url).query)
    if "fibre" in p["query"][0]:
        return hits(url)
    if "cursorMark" in p:
        start = {"*": 0, "A+/8==": 20}[p["cursorMark"][0]]
        return page(rows=[article(str(i + 1000), f"Photonic fiber paper {i}") for i in range(start, min(23, start + 20))],
                    count=23, cursor="A+/8==")
    start, size = int(p["offset"][0]), int(p["rows"][0])
    return crossref_page([dict(crossref_article(f"test{i}", f"Photonic fiber study {i}"), type="journal-article")
                          for i in range(start, start + size)], count=71)


class PublicSearchTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.parent = Path(temp.name).resolve()
        self.terms = "Photonic Fiber\nphotonic fibre\n PHOTONIC FIBER "
        self.query = search.prepare(self.terms, journal_only=True)

    def run_with(self, request, handler=hits, **opts):
        client = FakeClient(handler)
        with network_blocked(), patch.object(search, "HttpClient", return_value=client) as make, \
                patch.object(search, "MIN_INTERVAL", 0):
            result = search.run(request, self.parent, online=True, **opts)
        make.assert_called_once_with(email="", retries=0, allow_redirects=False)
        return result, client.urls

    def test_open_pass_keeps_all_regular_searches_first_and_seals_the_filter(self):
        extra = search.prepare(self.terms, journal_only=True, europepmc_open_extra=True)
        urls = list(extra.outgoing())
        self.assertEqual(urls[:4], list(self.query.outgoing()))
        self.assertEqual(len(urls), 6)
        self.assertEqual([parse_qs(urlsplit(url).query)["query"][0] for url in urls[4:]], [
            f'TITLE_ABS:"{term}" AND OPEN_ACCESS:y AND IN_EPMC:y' for term in extra.terms])
        self.assertIn("最多发送 6 次", extra.preview())
        self.assertIn("补查开放全文", extra.preview())
        self.assertNotIn("补查开放全文", self.query.preview())
        self.assertEqual(extra.plan()["budgets"]["records"], 120)
        for invalid in (1, "yes", None):
            with self.assertRaises(ValueError):
                search.prepare(self.terms, europepmc_open_extra=invalid)
        with self.assertRaises(ValueError):
            search.prepare(self.terms, europepmc=False, europepmc_open_extra=True)
        from litsearch.discovery import validate_plan
        for key in ("queries", "europepmc_open_extra"):
            plan = extra.plan()
            if key == "queries":
                plan[key][-1] = plan[key][-1].replace("IN_EPMC:y", "IN_EPMC:n")
            else:
                plan[key] = "OPEN_ACCESS:y"
            with self.assertRaises(ValueError):
                validate_plan(plan)

    def test_open_pass_counts_overlap_once_and_restores_the_correct_term_offline(self):
        query = search.prepare("machine learning\ncomputer vision", crossref=False, europepmc_open_extra=True)

        def handler(url):
            if "computer vision" in parse_qs(urlsplit(url).query)["query"][0]:
                return page()
            rows = [article("101", "Machine learning for classification", doi="10.1234/one")]
            if "OPEN_ACCESS" in url:
                rows.append(article("102", "Machine learning in data mining", doi="10.1234/two"))
            return page(rows=rows)

        result, sent = self.run_with(query, handler)
        self.assertEqual(sent, list(query.outgoing()))
        self.assertEqual(result.retained, 2)
        coverage = read(result.report.parent / "run_manifest.json")["query_coverage"]
        self.assertEqual([r["matched"] for r in coverage["routes"]], [1, 0, 2, 0])
        self.assertEqual([r["term"] for r in coverage["routes"]], list(query.terms) * 2)
        self.assertEqual(coverage["routes"][2]["exclusive"], 1)
        self.assertTrue(coverage["routes"][2]["open_extra"])
        self.assertEqual(coverage["contributions"]["by_term"][0]["exclusive"], 2)
        for path in (result.report, result.report.parent / "query_coverage.csv",
                     result.report.parent / "query_unique.csv"):
            self.assertIn("补查开放全文", path.read_text(encoding="utf-8-sig"))
        with network_blocked():
            saved = search.from_folder(result.directory)
            self.assertTrue(saved.europepmc_open_extra)
            self.assertEqual(saved.plan(), query.plan())
            replay = search.run(saved, self.parent)
            self.assertEqual(replay.retained, 2)
            self.assertEqual(read(replay.report.parent / "run_manifest.json")["query_coverage"], coverage)

    def test_reading_suggestions_keep_original_route_ranks_despite_merging_and_screen_sort(self):
        from litsearch.access_batch import catalog
        query = search.prepare("machine learning", crossref=False, europepmc_open_extra=True)
        first, second = [9, 3, 7, 5, 8, 1, 6], [3, 5, 2, 6, 4, 1, 10]

        def handler(url):
            order = second if "OPEN_ACCESS" in url else first
            return page(rows=[article(str(100+i), f"Machine learning study {i}", doi=f"10.1234/{i}",
                                      pubYear=str(2000+i)) for i in order])

        result, _ = self.run_with(query, handler)
        with network_blocked():
            for run in (result, search.run(search.from_folder(result.directory), self.parent)):
                local = catalog(run.directory)
                doi = {c.number: c.doi for c in local.choices}
                self.assertEqual([[doi[n] for n in row] for row in local.routes],
                                 [[f"10.1234/{i}" for i in order] for order in (first, second)])
                self.assertEqual([doi[n] for n in local.suggest(6)],
                                 [f"10.1234/{i}" for i in (9, 3, 7, 5, 2, 6)])

    def test_open_pass_retries_only_the_missing_query(self):
        query = search.prepare("machine learning", crossref=False, europepmc_open_extra=True)
        def partial(url):
            if "OPEN_ACCESS" in url:
                return NetworkError("offline", category="timeout")
            return page(rows=[article("101", "Machine learning and classification")])

        result, sent = self.run_with(query, partial)
        retry = search.from_folder(result.directory)
        self.assertEqual(list(retry.outgoing()), sent[1:])
        self.assertIn("补查开放全文", retry.preview())
        completed, actual = self.run_with(retry, lambda _: page())
        self.assertEqual(actual, sent[1:])
        self.assertEqual(completed.retained, 1)
        self.assertFalse(search.from_folder(completed.directory).failures)

    def test_open_pass_has_its_own_cursor_and_does_not_submit_filter_as_search_term(self):
        query = search.prepare("machine learning", crossref=False, europepmc_open_extra=True)
        def handler(url):
            params = parse_qs(urlsplit(url).query)
            filtered = "OPEN_ACCESS" in params["query"][0]
            index = 20 if params["cursorMark"][0] != "*" else 0
            base = 1000 if filtered else 2000
            rows = [article(str(base + i), f"Machine learning example {base + i}")
                    for i in range(index, min(21, index + 20))]
            return page(rows=rows, count=21, cursor="extra+==" if filtered else "regular==")

        first, _ = self.run_with(query, handler)
        more = search.next_page(first.directory)
        self.assertEqual([p.term for p in more.more], ["machine learning"] * 2)
        self.assertEqual([p.cursor for p in more.more], ["regular==", "extra+=="])
        self.assertIn("补查开放全文", more.preview())
        self.assertNotIn("OPEN_ACCESS", more.preview())
        second, actual = self.run_with(more, handler)
        self.assertEqual(actual, list(more.outgoing()))
        self.assertEqual(second.retained, 42)
        self.assertTrue(search.from_folder(second.directory).europepmc_open_extra)
        with self.assertRaises(ValueError):
            search.next_page(second.directory)

    def test_default_cannot_issue_requests_or_create_an_empty_run(self):
        with network_blocked(), patch.object(search, "HttpClient", side_effect=AssertionError):
            with self.assertRaises(ValueError):
                search.run(self.query, self.parent)
            with self.assertRaises(ValueError):
                search.run(self.query, self.parent, online="false")
        self.assertFalse(list(self.parent.iterdir()))
        summary = self.query.preview()
        self.assertIn("photonic fiber", summary)
        self.assertIn("photonic fibre", summary)
        self.assertIn("www.ebi.ac.uk", summary)
        self.assertIn("api.crossref.org", summary)
        self.assertIn("期刊", summary)
        self.assertEqual(self.query.terms, ("photonic fiber", "photonic fibre"))
        self.assertIn("4 次", summary)

    def test_help_and_optional_window_import_do_not_require_tk_or_network(self):
        with network_blocked(), patch.dict(sys.modules, {"tkinter": None}):
            with self.assertRaises(SystemExit) as quit_help, contextlib.redirect_stdout(io.StringIO()):
                window.main(["--help"])
            self.assertEqual(quit_help.exception.code, 0)
            with contextlib.redirect_stderr(io.StringIO()) as err:
                self.assertEqual(window.main([]), 2)
            self.assertIn("literature-discover", err.getvalue())

    def test_snapshot_replay_is_explicit_offline_and_cancellable(self):
        form = MagicMock(job=None)
        gui = MagicMock()
        source, prior = self.parent / "replay", self.parent / "verify"
        with network_blocked(), patch.dict(sys.modules, {"tkinter": gui}):
            for answers in ([""], [str(source), ""]):
                gui.filedialog.askdirectory.side_effect = answers
                window.SearchWindow._saved(form, False, snapshots=True)
                form._submit.assert_not_called()
                form.worker.submit.assert_not_called()
            gui.filedialog.askdirectory.side_effect = [str(source), str(prior)]
            window.SearchWindow._saved(form, False, snapshots=True)
            replay = search.SnapshotReplay(source, prior)
            form._submit.assert_called_once_with(replay, False)
            form.parent.get.return_value = str(self.parent)
            with patch.object(window, "_confirm", side_effect=AssertionError("no network prompt")):
                window.SearchWindow._submit(form, replay, False)
            args, options = form.worker.submit.call_args
            self.assertEqual(args, (search.run, replay, self.parent))
            self.assertIs(options["online"], False)
            form.worker.submit.reset_mock()
            form._submit.reset_mock()
            gui.filedialog.askdirectory.side_effect = [""]
            window.SearchWindow._saved(form, False)
            form._submit.assert_not_called()
            gui.filedialog.askdirectory.side_effect = [str(source)]
            window.SearchWindow._saved(form, False)
            form._submit.assert_called_once_with(search.LocalReplay(source), False)
            form.worker.submit.assert_not_called()
            gui.filedialog.askdirectory.side_effect = [str(source)]
            window.SearchWindow._saved(form, True)
            form.worker.submit.assert_called_once_with(search.from_folder, source)
            form.worker.submit.reset_mock()
            gui.filedialog.askdirectory.side_effect = [str(source)]
            window.SearchWindow._saved(form, True, advance=True)
            form.worker.submit.assert_called_once_with(search.next_page, source, keep_failures=True)

    def test_local_replay_loads_once_without_skipping_preview_or_scope_checks(self):
        first, _ = self.run_with(self.query, long_search)
        second, _ = self.run_with(search.next_page(first.directory), long_search)
        with network_blocked(), patch.object(search, "HttpClient", side_effect=AssertionError):
            for saved in (first, second):
                with self.subTest(folder=saved.directory.name):
                    request = search.LocalReplay(saved.directory)
                    with patch.object(search, "from_folder", wraps=search.from_folder) as load:
                        for online in (True, None, 0):
                            with self.assertRaises(ValueError):
                                search.run(request, self.parent, online=online)
                        load.assert_not_called()
                        result = search.run(request, self.parent)
                        load.assert_called_once_with(saved.directory)
                    self.assertEqual((result.network, result.retained), (0, saved.retained))
                    for name in ("raw_records.json", "review_queue.csv", "evidence_cards.json", "review_ready.json"):
                        self.assertEqual((result.report.parent / name).read_bytes(), (saved.report.parent / name).read_bytes())
                    with self.assertRaises(ValueError):
                        search.run(request, saved.directory)
                    # A separately constructed request still needs a fresh comparison.
                    preview = search.from_folder(saved.directory)
                    index = saved.directory / "capture" / "responses.json"
                    index.write_bytes(index.read_bytes() + b"\n")
                    with self.assertRaises(ValueError):
                        search.run(preview, self.parent)

    def test_declining_the_confirmation_cannot_queue_a_background_job(self):
        form = MagicMock()
        form.job = None
        form.parent.get.return_value = str(self.parent)
        with network_blocked(), patch.object(window, "_confirm", return_value=False) as confirm:
            window.SearchWindow._submit(form, self.query, True)
        confirm.assert_called_once_with(form.root, self.query)
        form.worker.submit.assert_not_called()
        self.assertFalse(list(self.parent.iterdir()))

    def test_preparation_preserves_specialized_phrases_and_rejects_hidden_or_private_input(self):
        request = search.prepare("β-熊果苷\n2-hydroxybenzoic acid\nLiFePO4", europepmc=False)
        self.assertEqual(request.terms, ("β-熊果苷", "2-hydroxybenzoic acid", "lifepo4"))
        self.assertNotIn("www.ebi.ac.uk", request.preview())
        self.assertIn("3 次", request.preview())
        windows_path = str(PureWindowsPath("C:", "/", "Users", "test"))
        for text in (" ", "a@example.com", windows_path, "x\u202ey", "https://example.invalid",
                     "A\u200bB", "\n".join(str(i) for i in range(7)), "a" * 121, '"query"'):
            with self.subTest(text=text), self.assertRaises(ValueError):
                search.prepare(text)
        with self.assertRaises(ValueError):
            search.prepare("test", europepmc=False, crossref=False)
        with self.assertRaises(ValueError):
            search.prepare("test", crossref=False, journal_only=True)

    def test_larger_page_is_explicit_and_preserved_for_replay_and_retry(self):
        self.assertIn("宽泛词", search.prepare("β-arbutin\narbutin").preview())
        self.assertNotIn("宽泛词", search.prepare("β-arbutin\nbeta-arbutin").preview())
        self.assertIn("前 20 条", self.query.preview())
        for invalid in (True, "50", 50.0, 10, 21, 100, None):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                search.prepare("fiber", page_size=invalid)
        query = search.prepare(self.terms, page_size=50)
        self.assertIn("前 50 条", query.preview())
        self.assertEqual(query.plan()["budgets"], {"requests": 4, "records": 200, "pages": 4,
                                                   "depth": 0, "page_size": 50})

        def handler(url):
            return NetworkError("offline") if "crossref" in url and "fibre" in url else hits(url)
        initial, urls = self.run_with(query, handler)
        self.assertEqual(len(urls), 4)
        for url in urls:
            params = parse_qs(urlsplit(url).query)
            self.assertEqual(params.get("pageSize", params.get("rows")), ["50"])
        captured = search.from_folder(initial.directory)
        self.assertEqual(captured.page_size, 50)
        with network_blocked():
            replay = search.run(captured, self.parent)
        retry = search.from_folder(replay.directory)
        self.assertIn("前 50 条", retry.preview())
        result, sent = self.run_with(retry)
        self.assertEqual(sent, [u for u in urls if "crossref" in u and "fibre" in u])
        self.assertEqual((result.checked, result.retained), (4, 4))

    def test_unapproved_page_size_rejected_even_for_an_otherwise_valid_plan(self):
        from litsearch import discovery
        from litsearch.topics import keyword_topic

        plan = discovery.build_plan(keyword_topic(["test"]), [], [], discovery.Budgets(1, 1, 25, 0, 25))
        discovery.execute(plan, self.parent / "capture", online=True, client=FakeClient())
        with network_blocked(), self.assertRaises(ValueError):
            search.from_folder(self.parent)

    def test_next_page_reuses_confirmed_snapshots_and_skips_complete_routes(self):
        first, initial = self.run_with(self.query, long_search)
        before = {f: f.read_bytes() for f in first.directory.rglob("*") if f.is_file()}
        with network_blocked():
            more = search.next_page(first.directory)
            self.assertIn("第 2 页", more.preview())
            self.assertIn("2 次", more.preview())
            self.assertIn("A+/8==", more.preview())
            self.assertNotIn("fibre", more.preview())
            with self.assertRaises(ValueError):
                search.run(more, self.parent)
        second, sent = self.run_with(more, long_search)
        self.assertEqual((second.network, second.checked, second.retained), (2, 4, 65))
        self.assertEqual(set(sent), set(more.outgoing()))
        self.assertFalse(set(initial) & set(sent))
        self.assertIn("cursorMark=A%2B%2F8%3D%3D", sent[0])
        self.assertIn("rows=40&offset=0", sent[1])
        self.assertIn("前 40 条", more.preview())
        self.assertIn("filter=type%3Ajournal-article", sent[1])
        self.assertEqual([r["origin"] for r in read(second.directory / "capture/responses.json")],
                         ["snapshot"] * 4 + ["network"] * 2)
        delta = read(second.report.parent / "run_manifest.json")["page_changes"]
        self.assertEqual((delta["page"], delta["previous"], delta["current"]), (2, 42, 65))
        self.assertEqual((delta["counts"]["仅第二轮"], delta["counts"]["仅第一轮"]), (23, 0))
        self.assertIn("page_changes.csv", second.report.read_text(encoding="utf8"))
        with network_blocked():
            replay = search.run(search.from_folder(second.directory), self.parent)
            self.assertEqual((replay.network, replay.retained), (0, 65))
            self.assertEqual((replay.report.parent / "page_changes.csv").read_bytes(),
                             (second.report.parent / "page_changes.csv").read_bytes())
            self.assertEqual((replay.report.parent / "raw_records.json").read_bytes(),
                             (second.report.parent / "raw_records.json").read_bytes())
            last = search.next_page(replay.directory / "capture")
            self.assertIn("第 3 页", last.preview())
            self.assertNotIn("Europe PMC", last.preview())
        third, again = self.run_with(last, long_search)
        self.assertEqual((len(again), third.retained), (1, 85))
        delta = read(third.report.parent / "run_manifest.json")["page_changes"]
        self.assertEqual((delta["page"], delta["previous"], delta["current"]), (3, 65, 85))
        self.assertIn("rows=60&offset=0", again[0])
        with self.assertRaisesRegex(ValueError, "最多.*3 页"):
            search.next_page(third.directory)
        self.assertEqual(before, {f: f.read_bytes() for f in first.directory.rglob("*") if f.is_file()})

    def test_delta_rebuilds_previous_candidates_locally_and_explains_new_conflicts(self):
        def handler(url):
            data = long_search(url)
            if "cursorMark=%2A" in url and "fiber" in url:
                data["resultList"]["result"][0].update(doi="10.1234/test20", pubYear="2015")
            if "rows=40" in url:
                data["message"]["items"][20].update(title=["Different photonic fiber title"],
                                                      issued={"date-parts": [[2025]]})
            return data
        initial, _ = self.run_with(self.query, handler)
        (initial.report.parent / "literature_records.json").write_text("[]", encoding="utf8")
        result, _ = self.run_with(search.next_page(initial.directory), handler)
        delta = read(result.report.parent / "run_manifest.json")["page_changes"]
        self.assertEqual((delta["previous"], delta["current"]), (42, 63))
        self.assertEqual((delta["counts"]["仅第二轮"], delta["counts"]["仅第一轮"]), (22, 1))
        with (result.report.parent / delta["file"]).open(encoding="utf-8-sig", newline="") as f:
            missing = [r for r in csv.DictReader(f) if r["变化"] == "仅第一轮"]
        self.assertEqual([r["第一轮DOI"] for r in missing], ["10.1234/test20"])
        self.assertIn("书目信息冲突", missing[0]["核对原因"])
        self.assertIn("import_issues.csv", missing[0]["核对原因"])
        self.assertIn("未继续保留 1", result.report.read_text(encoding="utf8"))

    def test_keep_failure_and_advance_independent_provider_then_recover_only_missing_page(self):
        from dataclasses import replace
        first, orig = self.run_with(self.query, long_search)
        partial, before = self.run_with(search.next_page(first.directory),
                                        lambda u: NetworkError("slow", category="timeout")
                                        if "cursorMark" in u else long_search(u))
        pending = search.next_page(partial.directory, keep_failures=True)
        self.assertIn("暂停翻页", pending.preview())
        self.assertIn("Europe PMC", pending.preview())
        self.assertNotIn("www.ebi.ac.uk", pending.preview())
        self.assertNotIn("A+/8==", pending.preview())
        self.assertEqual(pending.plan()["paused_sources"], {"europepmc": 2})
        with network_blocked(), self.assertRaises(ValueError):
            search.run(replace(pending, paused_sources=(("europepmc", 1),)), self.parent, online=True)
        further, sent = self.run_with(pending, long_search)
        self.assertEqual((further.network, further.checked, further.retryable, further.retained), (1, 3, 1, 82))
        self.assertIn("rows=60", sent[0])
        self.assertFalse(set(sent) & set(orig + before))
        manifest = read(further.report.parent / "run_manifest.json")
        self.assertEqual((manifest["page_changes"]["previous"], manifest["page_changes"]["current"]), (62, 82))
        # The first validated page remains useful for reading suggestions, with its gap visible.
        from litsearch import access_batch
        partial_route, = [r for r in manifest["query_coverage"]["routes"] if r["status"] == "partial"]
        self.assertEqual((partial_route["validated_prefix"], partial_route["checked"]), (1, 20))
        catalog = access_batch.catalog(further.directory)
        self.assertIn(tuple(partial_route["candidate_numbers"]), catalog.routes)
        # These synthetic Europe PMC rows have only PMIDs. A valid page cannot waive the DOI rule.
        self.assertFalse(any(c.number in partial_route["candidate_numbers"] for c in catalog.choices))
        self.assertEqual(len(partial_route["candidate_numbers"]), 20)
        self.assertIn("暂停翻页", further.report.read_text(encoding="utf8"))
        self.assertEqual(manifest["counts"]["review_ready"], 0)
        with network_blocked():
            local = search.run(search.from_folder(further.directory), self.parent)
        self.assertEqual((local.network, local.retained, local.retryable), (0, 82, 1))
        full, sent = self.run_with(search.from_folder(local.directory).retry((1,)), long_search)
        self.assertEqual(sent, before[:1])
        self.assertEqual((full.network, full.retained, full.retryable), (1, 85, 0))
        self.assertEqual(search.from_folder(full.directory).outgoing(), {})

    def test_early_pause_cannot_shift_round_robin_order_when_a_retry_unlocks_more_pages(self):
        query = search.prepare("photonic fiber", journal_only=True, europepmc_open_extra=True)
        def start(url):
            if "OPEN_ACCESS" in url:
                return NetworkError("limited", status=429, category="http")
            return long_search(url)
        first, _ = self.run_with(query, start)
        # The other Europe PMC route is healthy but still belongs to the rate-limited service.
        second, urls = self.run_with(search.next_page(first.directory, keep_failures=True), long_search)
        self.assertTrue(all("api.crossref.org" in u for u in urls))
        self.assertEqual((second.network, second.retryable), (1, 1))
        third, more = self.run_with(search.next_page(second.directory, keep_failures=True), long_search)
        self.assertEqual((len(more), third.network, third.retryable), (1, 1, 1))
        self.assertIn("rows=60", more[0])
        done, retry = self.run_with(search.from_folder(third.directory), long_search)
        self.assertEqual((len(retry), done.retryable, done.retained), (1, 0, 80))
        self.assertIn("OPEN_ACCESS", retry[0])
        self.assertFalse(search.from_folder(done.directory).outgoing())
        events = read(done.directory / "capture/responses.json")
        self.assertEqual([r["origin"] for r in events], ["snapshot", "snapshot", "network", "snapshot", "snapshot"])
        self.assertEqual([r["route"]["page"] for r in events], [1, 1, 1, 2, 3])

    def test_keep_failures_does_not_turn_invalid_data_or_modified_limits_into_new_requests(self):
        query = search.prepare("photonic fiber", journal_only=True)
        invalid, _ = self.run_with(query, lambda url: {"bad": True} if "ebi.ac.uk" in url else long_search(url))
        for bad in ({"europepmc": True}, {"europepmc": 1.0}, {"europepmc": 0}, {"other": 1},
                    {"crossref": 3}, {"crossref": 1, "europepmc": 1}, []):
            with self.assertRaises(ValueError):
                discovery.validate_plan(dict(query.plan(), paused_sources=bad))
        with network_blocked(), self.assertRaises(ValueError):
            search.next_page(invalid.directory, keep_failures=True)
        failed, _ = self.run_with(query, lambda url: NetworkError("temporary"))
        with network_blocked(), self.assertRaisesRegex(ValueError, "补查"):
            search.next_page(failed.directory, keep_failures=True)

    def test_failed_later_page_can_only_retry_that_page_and_keeps_previous_rows(self):
        first, _ = self.run_with(self.query, long_search)
        pending = search.next_page(first.directory)
        partial, sent = self.run_with(pending, lambda u: NetworkError("test") if "cursorMark" in u else long_search(u))
        self.assertEqual((partial.checked, partial.retryable, partial.retained), (3, 1, 62))
        with network_blocked(), self.assertRaisesRegex(ValueError, "补查"):
            search.next_page(partial.directory)
        replay = search.run(search.from_folder(partial.directory), self.parent)
        retry = search.from_folder(replay.directory)
        self.assertIn("第 2 页", retry.preview())
        self.assertNotIn("Crossref", retry.preview())
        result, retried = self.run_with(retry, long_search)
        self.assertEqual(retried, sent[:1])
        self.assertEqual((result.retained, result.retryable, result.checked), (65, 0, 4))
        self.assertEqual(len(search.next_page(result.directory).outgoing()), 1)

    def test_partial_second_page_keeps_valid_old_page_even_when_no_route_finished(self):
        first, _ = self.run_with(search.prepare("photonic fiber", europepmc=False), long_search)
        second, _ = self.run_with(search.next_page(first.directory), lambda u: NetworkError("test"))
        self.assertEqual((second.checked, second.retryable, second.retained), (0, 1, 20))
        self.assertIn("待复核 20 条", second.message)
        with self.assertRaisesRegex(ValueError, "补查"):
            search.next_page(second.directory)

    def test_complete_or_malformed_response_cannot_be_extended(self):
        finished, _ = self.run_with(self.query)
        with network_blocked(), self.assertRaisesRegex(ValueError, "没有.*下一页"):
            search.next_page(finished.directory)
        for cursor in ("https://bad.invalid/private", "abc&token=123", "bad\nkey", "a" * 513):
            first, _ = self.run_with(search.prepare("photonic fiber", crossref=False),
                                     lambda u: dict(long_search(u), nextCursorMark=cursor))
            with network_blocked(), self.subTest(cursor=cursor), self.assertRaises(ValueError):
                search.next_page(first.directory)
        original, _ = self.run_with(self.query, long_search)
        drifted, _ = self.run_with(search.next_page(original.directory),
                                    lambda u: dict(long_search(u), hitCount=22) if "cursorMark=" in u else long_search(u))
        self.assertEqual((drifted.checked, drifted.retryable, drifted.retained), (3, 0, 62))
        with self.assertRaisesRegex(ValueError, "重新检索"):
            search.next_page(drifted.directory)

    def test_crossref_original_title_only_is_held_without_discarding_its_neighbours(self):
        query = search.prepare("photonic fiber", journal_only=True)
        blank = {**crossref_article("blank", ""), "type": "journal-article", "original-title": ["原文題名"],
                 "source": "Crossref", "container-title": ["Example"], "issued": {"date-parts": [[1960]]}}
        safe = dict(crossref_article("ok", "Photonic fiber optics"), type="journal-article")
        def fetch(url):
            return page() if "ebi.ac.uk" in url else crossref_page([blank, safe])
        result, _ = self.run_with(query, fetch)
        self.assertEqual((result.checked, result.retained), (2, 1))
        report = result.report.parent
        self.assertEqual(read(report / "literature_records.json")[0]["doi"], safe["DOI"])
        self.assertIn("论文题名缺失", (report / "import_issues.csv").read_text(encoding="utf-8-sig"))
        match = article("123", "Photonic fiber", doi=blank["DOI"])
        again, _ = self.run_with(query, lambda u: page(rows=[match]) if "ebi.ac.uk" in u else fetch(u))
        self.assertEqual([r["doi"] for r in read(again.report.parent / "literature_records.json")], [safe["DOI"]])
        for changes in ({"original-title": [" "]}, {"title": []}, {"updated-by": []},
                        {"source": "untrusted"}, {"issued": {"date-parts": [[False]]}}, {"doi": "10.1234/other"}):
            with self.subTest(changes=changes):
                bad, _ = self.run_with(query, lambda u: page() if "ebi.ac.uk" in u else
                                       crossref_page([{**blank, **changes}, safe]))
                self.assertEqual((bad.checked, bad.retained), (1, 0))

    def test_unstable_later_page_is_excluded_without_stalling_other_sources(self):
        first, _ = self.run_with(self.query, long_search)
        drifted, _ = self.run_with(search.next_page(first.directory),
                                   lambda u: dict(long_search(u), hitCount=24) if "cursorMark=" in u else long_search(u))
        later = search.next_page(drifted.directory, keep_failures=True)
        self.assertEqual(later.paused_sources, (("europepmc", 2),))
        self.assertIn("重新检索", later.preview())
        more, urls = self.run_with(later, long_search)
        self.assertEqual((len(urls), more.retryable, more.retained), (1, 0, 82))
        self.assertIn("api.crossref.org", urls[0])
        saved = search.from_folder(more.directory)
        self.assertFalse(saved.outgoing())
        replay = search.run(saved, self.parent)
        self.assertEqual((replay.retained, replay.network), (82, 0))
        self.assertIn("total_changed", (replay.directory / "capture/discovery.json").read_text(encoding="utf8"))
        # Unrelated payload errors must not be mistaken for pagination drift.
        malformed, _ = self.run_with(search.next_page(first.directory),
                                     lambda u: {} if "cursorMark=" in u else long_search(u))
        with network_blocked(), self.assertRaises(ValueError):
            search.next_page(malformed.directory, keep_failures=True)

    def test_changed_continuation_or_incomplete_round_cannot_expand_an_approved_request(self):
        first, _ = self.run_with(self.query, long_search)
        pending = search.next_page(first.directory)
        result, _ = self.run_with(pending, long_search)
        prefix = first.directory / "capture"
        payload = prefix / "response_0001.json"
        payload.write_text(json.dumps(dict(read(payload), nextCursorMark="Changed")), encoding="utf8")
        index = prefix / "responses.json"
        rows = read(index)
        rows[0].update(bytes=payload.stat().st_size, sha256=hashlib.sha256(payload.read_bytes()).hexdigest())
        index.write_text(json.dumps(rows), encoding="utf8")
        with network_blocked(), patch.object(search, "HttpClient", side_effect=AssertionError):
            with self.assertRaises(ValueError):
                search.run(pending, self.parent, online=True)
            index = result.directory / "capture/responses.json"
            rows = read(index)
            modified = read(index)
            modified[-1].update(status="failed", url=rows[-1]["url"].replace("offset=0", "offset=21"))
            index.write_text(json.dumps(modified), encoding="utf8")
            with self.assertRaises(ValueError):
                search.from_folder(result.directory)
            index.write_text(json.dumps(rows[:-1]), encoding="utf8")
            path = result.directory / "capture/plan.json"
            plan = read(path)
            plan["budgets"].update(pages=5, requests=5, records=100)
            path.write_text(json.dumps(plan), encoding="utf8")
            with self.assertRaises(ValueError):
                search.from_folder(result.directory)
        self.assertEqual(len(list(self.parent.iterdir())), 2)

    def test_crossref_rechecks_old_dois_even_if_rank_and_total_change(self):
        def changed(url):
            data = long_search(url)
            message = data["message"]
            message["total-results"] += 5
            message["items"].reverse()
            for item in message["items"]:
                item["score"] = 54.1
            return data

        first, _ = self.run_with(search.prepare("photonic fiber", europepmc=False), long_search)
        followup, sent = self.run_with(search.next_page(first.directory), changed)
        self.assertEqual((followup.retained, followup.checked, len(sent)), (40, 1, 1))
        src = followup.directory / "capture"
        self.assertEqual(read(src / "plan.json")["crossref_window_from"], 2)
        route, = read(src / "discovery.json")["coverage"]
        self.assertEqual((route["returned"], route["reported_total"], route["term_matches"]["checked"]),
                         (40, 76, 40))
        self.assertEqual(route["pages"][1]["verified_previous"], 20)
        self.assertEqual(route["pages"][1]["response_rows"], 40)
        self.assertEqual(route["pages"][1]["request_offset"], 0)
        self.assertIn("已核对旧记录", followup.report.read_text(encoding="utf-8"))
        with network_blocked():
            replay = search.run(search.from_folder(src), self.parent)
            self.assertEqual((replay.network, replay.retained), (0, 40))
        plan = read(src / "plan.json")
        for value in (False, 2.0, 1, 4, "2", 3, None):
            (src / "plan.json").write_text(json.dumps(dict(plan, crossref_window_from=value)), encoding="utf8")
            with self.subTest(value=value), self.assertRaises(ValueError):
                search.from_folder(src)

    def test_crossref_missing_or_changed_history_is_not_folded_into_validated_pages(self):
        first, _ = self.run_with(search.prepare("photonic fiber", europepmc=False), long_search)
        pending = search.next_page(first.directory)
        for change, problem, expected in (
                ({"DOI": "10.1234/other"}, "prior_missing", "缺少旧记录"),
                ({"title": ["Changed"]}, "prior_changed", "旧记录内容变化"),
                ({"updated-by": [{"type": "retraction"}]}, "prior_changed", "旧记录内容变化"),
                ({"DOI": "10.1234/test21"}, "repeated_id", "编号重复")):
            def handler(url):
                data = long_search(url)
                data["message"]["items"][0].update(change)
                return data

            with self.subTest(change=change):
                result, _ = self.run_with(pending, handler)
                self.assertEqual((result.checked, result.retryable, result.retained), (0, 0, 20))
                audit, = read(result.directory / "capture/discovery.json")["coverage"]
                self.assertEqual((audit["status"], audit["page_issue"]), ("partial", problem))
                self.assertIn(expected, result.report.read_text(encoding="utf-8"))
                self.assertIn(expected, (result.report.parent / "query_coverage.csv").read_text(encoding="utf-8-sig"))
                self.assertEqual(read(result.report.parent / "review_ready.json"), [])
                with self.assertRaisesRegex(ValueError, "重新检索"):
                    search.next_page(result.directory)

    def test_grant_without_article_title_is_accounted_for_outside_the_paper_list(self):
        grant = {"type": "grant", "DOI": "10.1234/grant", "source": "Crossref", "award": "1234",
                 "project": [{"project-title": [{"title": "Photonic fiber project"}]}]}
        article_row = dict(crossref_article("regular", "Photonic fiber trial"), type="journal-article")
        query = search.prepare("photonic fiber", europepmc=False)
        result, _ = self.run_with(query, lambda u: crossref_page([article_row, grant]))
        self.assertEqual((result.checked, result.retained), (1, 1))
        self.assertEqual(read(result.report.parent / "raw_records.json")[0]["doi"], "10.1234/regular")
        self.assertIn("资助项目", (result.report.parent / "import_issues.csv").read_text(encoding="utf-8-sig"))
        report = read(result.directory / "capture/discovery.json")
        self.assertEqual(report["unresolved_references"][0]["payload"], grant)
        for invalid in ({"type": "journal-article"}, {"title": []}, {"DOI": ""}, {"award": ""},
                        {"project": [{}]}, {"project": [{"project-title": [{"title": " "}]}]},
                        {"update-to": []}, {"updated-by": [{"type": "retraction"}]}, {"doi": "10.1234/other"}):
            with self.subTest(invalid=invalid):
                bad, _ = self.run_with(query, lambda u: crossref_page([article_row, {**grant, **invalid}]))
                self.assertEqual((bad.checked, bad.retained, bad.retryable), (0, 0, 0))

    def test_new_search_reuses_screening_and_preserves_untouched_history_on_replay(self):
        seen = []
        result, urls = self.run_with(self.query, progress=seen.append)
        self.assertEqual((len(set(urls)), len(urls)), (4, 4))
        self.assertTrue(seen)
        for url in urls:
            params = parse_qs(urlsplit(url).query)
            self.assertIn(params["query"][0].removeprefix('TITLE_ABS:"').removesuffix('"'), self.query.terms)
            if "api.crossref.org" in url:
                self.assertEqual(params["filter"], ["type:journal-article"])
                self.assertEqual(params["rows"], ["20"])
            else:
                self.assertEqual(params["pageSize"], ["20"])
        self.assertEqual((result.checked, result.total, result.retained, result.retryable), (4, 4, 4, 0))
        self.assertTrue(result.report.is_file())
        old = {p: p.read_bytes() for p in result.directory.rglob("*") if p.is_file()}
        capture = result.directory / "capture"
        saved = search.from_folder(result.directory)
        self.assertEqual(saved, search.from_folder(capture))
        with network_blocked(), patch.object(search, "HttpClient", side_effect=AssertionError):
            with self.assertRaises(ValueError):
                search.run(saved, self.parent, online=True)
            replay = search.run(saved, self.parent)
        self.assertNotEqual(replay.directory, result.directory)
        self.assertEqual(replay.retained, result.retained)
        self.assertEqual(replay.network, 0)
        for path, content in old.items():
            self.assertEqual(content, path.read_bytes())
        for outcome in (result, replay):
            screen = outcome.report.parent
            self.assertTrue((screen / "query_unique.csv").is_file())
            self.assertEqual(read(screen / "review_ready.json"), [])
            self.assertEqual({r["review_status"] for r in read(screen / "literature_records.json")}, {"pending"})
            self.assertEqual({r["identity_status"] for r in read(screen / "literature_records.json")}, {"unverified"})
            self.assertFalse(any(p.suffix == ".pdf" for p in outcome.directory.rglob("*")))

    def test_one_transfer_failed_retry_sends_only_the_displayed_term_to_its_own_host(self):
        def handler(url):
            if "api.crossref.org" in url and "photonic+fibre" in url:
                return NetworkError("private metadata", category="timeout")
            return hits(url)
        failed, urls = self.run_with(self.query, handler)
        self.assertEqual((failed.checked, failed.total, failed.retryable), (3, 4, 1))
        self.assertIn("超时", failed.message)
        self.assertNotIn("private metadata", failed.message)
        self.assertFalse((failed.report.parent / "query_unique.csv").exists())
        remaining = search.from_folder(failed.directory)
        self.assertIn("photonic fibre", remaining.preview())
        self.assertNotIn("photonic fiber", remaining.preview())
        self.assertNotIn("www.ebi.ac.uk", remaining.preview())
        self.assertIn("1 次", remaining.preview())
        result, new = self.run_with(remaining)
        self.assertEqual(new, [u for u in urls if "api.crossref.org" in u and "photonic+fibre" in u])
        self.assertEqual((result.checked, result.retryable, result.retained, result.network), (4, 0, 4, 1))
        self.assertEqual(result.directory.parent, failed.directory.parent)
        with network_blocked(), patch.object(search, "HttpClient", side_effect=AssertionError):
            local = search.run(remaining, self.parent)
        self.assertEqual((local.network, local.retryable), (0, 1))
        self.assertEqual(search.from_folder(local.directory).preview(), remaining.preview())
        self.assertIn("部分查询失败", local.report.read_text(encoding="utf8"))

    def test_valid_zero_failed_transfer_and_bad_content_have_distinct_outcomes(self):
        request = search.prepare("test", crossref=False)
        for answer, expected, text in (
            (page(), (1, 0), "返回零条"),
            (NetworkError("sensitive", category="dns"), (0, 1), "域名"),
            ({"hitCount": "bad"}, (0, 0), "重新检索"),
            (b"not JSON", (0, 0), "重新检索"),
        ):
            with self.subTest(answer=answer):
                result, _ = self.run_with(request, lambda url: answer)
                self.assertEqual((result.checked, result.retryable), expected)
                self.assertIn(text, result.message)
                self.assertEqual(result.retained, 0)
                if expected[0] == 0:
                    self.assertNotIn("返回零条", result.message)
                    self.assertIn("不能判断", result.message)
                    self.assertIn("不能判断", result.report.read_text(encoding="utf8"))
                else:
                    self.assertIn("均返回零条", result.report.read_text(encoding="utf8"))
                if not expected[1]:
                    with self.assertRaises(ValueError):
                        search.run(search.from_folder(result.directory), self.parent, online=True)

    def test_stop_after_in_flight_request_keeps_only_actual_network_attempts(self):
        stop = Event()

        def handler(url):
            stop.set()
            return hits(url)
        result, urls = self.run_with(self.query, handler, cancelled=stop)
        self.assertEqual((len(urls), result.network, result.checked, result.retryable), (1, 1, 1, 3))
        self.assertIn("停止", result.message)
        rows = read(result.directory / "capture" / "responses.json")
        self.assertEqual([s["origin"] for s in rows], ["network", "missing", "missing", "missing"])
        new_result, more = self.run_with(search.from_folder(result.directory))
        self.assertEqual(len(more), 3)
        self.assertNotIn(urls[0], more)
        self.assertEqual(new_result.retained, 4)

    def test_interactive_check_is_not_a_keyword_page_or_a_suggested_retry(self):
        page_body = b"<html><title>Verify you are human</title>private-challenge-state</html>"
        result, sent = self.run_with(self.query, lambda u: page_body if "api.crossref.org" in u else hits(u))
        self.assertEqual(sum("api.crossref.org" in url for url in sent), 1)
        self.assertEqual(result.checked, 2)
        self.assertIn("访问验证", result.message)
        self.assertNotIn("连续三次", result.message)
        opts = search.from_folder(result.directory).retry_options()
        self.assertEqual(len(opts), 2)
        self.assertFalse(any(o.suggested for o in opts))
        for file in (result.directory / "capture").glob("*.json"):
            self.assertNotIn(b"private-challenge-state", file.read_bytes())

    def test_rate_limit_stops_that_provider_but_does_not_block_the_other(self):
        def handler(url):
            return NetworkError("wait", status=429, category="http") if "api.crossref.org" in url else hits(url)
        result, urls = self.run_with(self.query, handler)
        self.assertEqual(sum("api.crossref.org" in url for url in urls), 1)
        self.assertEqual((result.checked, result.retryable, result.network), (2, 2, 3))
        self.assertIn("限流", result.message)

    def test_retry_subset_preserves_other_failures_and_keeps_rate_limited_provider_unselected(self):
        def failure(url):
            if "api.crossref.org" in url:
                return NetworkError("private", status=429, category="http")
            return NetworkError("private", category="timeout")

        failed, _ = self.run_with(self.query, failure)
        original = search.from_folder(failed.directory)
        options = original.retry_options()
        self.assertEqual(len(options), 4)
        self.assertEqual([opt.number for opt in options if opt.suggested], [1, 3])
        self.assertTrue(all("限流" in opt.reason for opt in options[1::2]))
        selection = original.retry((3,))
        self.assertEqual(list(selection.outgoing()), [list(original.outgoing())[2]])
        self.assertNotIn("api.crossref.org", selection.preview())
        self.assertNotIn("Photonic Fiber\n", selection.preview())
        self.assertIn("45 秒", selection.preview())
        self.assertIn("另外 3 项", selection.preview())
        first, urls = self.run_with(selection)
        self.assertEqual((first.network, first.retryable, first.retained), (1, 3, 1))
        self.assertEqual(urls, list(selection.outgoing()))
        replay = search.run(search.from_folder(first.directory), self.parent)
        remaining = search.from_folder(replay.directory)
        self.assertEqual([opt.number for opt in remaining.retry_options() if opt.suggested], [1])
        self.assertIn("超时", remaining.retry_options()[0].reason)
        self.assertNotIn("private", repr(remaining))
        second, more = self.run_with(remaining.retry((1,)))
        self.assertEqual((second.network, second.retryable, second.retained), (1, 2, 2))
        self.assertFalse(set(more) & set(urls))
        final, retry = self.run_with(search.from_folder(second.directory))
        self.assertTrue(all("api.crossref.org" in url for url in retry))
        self.assertEqual((len(retry), final.retained), (2, 4))

    def test_selective_retry_cannot_add_a_page_or_use_stale_or_forged_input(self):
        from dataclasses import replace
        failed, _ = self.run_with(self.query, lambda _: NetworkError("temporary", category="dns"))
        prior = search.from_folder(failed.directory)
        for bad in [(), (0,), (1, 1), (True,), (1.0,), (5,), (-1,), ("1",)]:
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                prior.retry(bad)
        with self.assertRaises(ValueError):
            self.query.retry((1,))
        proposed = prior.retry((1,))
        with network_blocked(), patch.object(search, "HttpClient", side_effect=AssertionError):
            with self.assertRaises(ValueError):
                search.run(proposed, self.parent)
            with self.assertRaises(ValueError):
                search.run(replace(proposed, search=replace(prior, failures=prior.failures[::-1])),
                           self.parent, online=True)
            index = failed.directory / "capture/responses.json"
            index.write_bytes(index.read_bytes() + b"\n")
            with self.assertRaises(ValueError):
                search.run(proposed, self.parent, online=True)

    def test_persistent_service_failure_stops_only_that_host_and_preserves_retry(self):
        query = search.prepare("one\ntwo\nthree\nfour\nfive")
        errors = iter([NetworkError("service", status=503), NetworkError("dns", category="dns"),
                       NetworkError("slow", category="timeout")])

        def handler(url):
            return next(errors) if "api.crossref.org" in url else page()

        result, sent = self.run_with(query, handler)
        self.assertEqual((len(sent), result.network, result.checked, result.retryable), (8, 8, 5, 5))
        self.assertIn("连续三次", result.message)
        received = read(result.directory / "capture" / "responses.json")
        self.assertEqual(sum(e["origin"] == "missing" for e in received), 2)
        retried, urls = self.run_with(search.from_folder(result.directory), lambda _: crossref_page([]))
        self.assertEqual((len(urls), retried.checked, retried.retryable), (5, 10, 0))
        self.assertTrue(all("api.crossref.org" in url for url in urls))

    def test_success_resets_the_failure_streak_for_search_and_selected_checks(self):
        query = search.prepare("one\ntwo\nthree\nfour\nfive\nsix", crossref=False)
        slow = NetworkError("timeout", category="timeout")
        events = iter([slow, slow, page(), slow, slow, page()])
        result, sent = self.run_with(query, lambda _: next(events))
        self.assertEqual((len(sent), result.network, result.checked), (6, 6, 2))
        with patch.object(search, "MIN_INTERVAL", 0), patch.object(search, "HttpClient") as make:
            client = search.ConfirmedClient(query.outgoing(), Event(), lambda _: None)
            make.return_value.get_json.side_effect = [slow, {}, slow, slow, slow]
            for i, url in enumerate(query.outgoing()):
                if i == 1:
                    self.assertEqual(client.get_json(url), {})
                else:
                    with self.assertRaises(NetworkError) as caught:
                        client.get_json(url)
                    self.assertEqual(caught.exception.category, "provider_paused" if i == 5 else "timeout")
            self.assertEqual(client.attempts, 5)

    def test_changed_snapshot_or_index_cannot_increase_a_confirmed_retry(self):
        failed, _ = self.run_with(self.query, lambda url: NetworkError("test") if "crossref" in url else hits(url))
        original = search.from_folder(failed.directory)
        folder = failed.directory / "capture"
        index = folder / "responses.json"
        meta = read(index)
        old = index.read_bytes()
        entry = next(r for r in meta if r["status"] == "received")
        path = folder / entry["file"]
        for wrong in ("https://example.org/?q=secret", meta[-1]["url"] + "&private_key=1"):
            modified = read(index)
            modified[-1]["url"] = wrong
            index.write_text(json.dumps(modified), encoding="utf8")
            with self.assertRaises(ValueError):
                search.from_folder(folder)
            index.write_bytes(old)
        with network_blocked(), patch.object(search, "HttpClient", side_effect=AssertionError):
            entry.update(status="failed")
            index.write_text(json.dumps(meta), encoding="utf8")
            with self.assertRaises(ValueError):
                search.run(original, self.parent, online=True)
            index.write_bytes(old)
            path.write_text("{}", encoding="utf8")
            with self.assertRaises(ValueError):
                search.run(original, self.parent, online=True)
        self.assertEqual(list(self.parent.iterdir()), [failed.directory])

    def test_replay_and_retry_use_the_index_checked_before_dispatch(self):
        def partial(url):
            return NetworkError("test") if "crossref" in url else hits(url)

        execute = discovery.execute
        for online in (False, True):
            with self.subTest(online=online):
                first, _ = self.run_with(self.query, partial)
                saved = search.from_folder(first.directory)
                index = saved.capture / "responses.json"
                client = FakeClient(hits)

                def replace_capture(*args, **kwargs):
                    rows = read(index)
                    entry = next(row for row in rows if row["status"] == "received")
                    path = index.parent / entry["file"]
                    original = path.read_bytes()
                    changed = original.replace(b"fiber paper", b"fiber other")
                    self.assertNotEqual(original, changed)
                    self.assertEqual(len(changed), entry["bytes"])
                    path.write_bytes(changed)
                    entry["sha256"] = hashlib.sha256(changed).hexdigest()
                    index.write_text(json.dumps(rows), encoding="utf8")
                    return execute(*args, **kwargs)

                with network_blocked(), patch.object(search, "HttpClient", return_value=client), \
                        patch.object(search, "MIN_INTERVAL", 0), \
                        patch.object(discovery, "execute", side_effect=replace_capture) as dispatch, \
                        patch.object(search, "_screen", wraps=search._screen) as screen:
                    with self.assertRaises(ValueError):
                        search.run(saved, self.parent, online=online)
                    dispatch.assert_called_once()
                    screen.assert_not_called()
                    self.assertEqual(client.urls, [])

    def test_never_write_a_replay_inside_its_original_and_reject_nonstandard_plans(self):
        first, _ = self.run_with(self.query)
        source = first.directory / "capture"
        saved = search.from_folder(source)
        with self.assertRaises(ValueError):
            search.run(saved, source)
        plan = read(source / "plan.json")
        plan["budgets"]["requests"] += 1
        (source / "plan.json").write_text(json.dumps(plan), encoding="utf8")
        with self.assertRaises(ValueError):
            search.from_folder(source)

    def test_cancellation_before_dispatch_still_allows_later_explicit_retry(self):
        stop = Event()
        stop.set()
        first, sent = self.run_with(self.query, cancelled=stop)
        self.assertEqual((sent, first.network, first.retryable), ([], 0, 4))
        corrected, retried = self.run_with(search.from_folder(first.directory))
        self.assertEqual((len(retried), corrected.retained), (4, 4))
