"""Synthetic, offline adversarial coverage for recovery and citation graphs."""
from __future__ import annotations

import copy
import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from litsearch.discovery import Budgets, build_plan, execute, main, validate_aliases, validate_plan, validate_seeds
from litsearch.discovery_bridge import convert_discovery
from litsearch.net import Response
from litsearch.topics import load_topic


def article(identifier: str, title: str | None = None, **kwargs: object) -> dict:
    return {"source": "MED", "id": identifier, "title": title or "Synthetic article " + identifier, **kwargs}


def page(kind: str = "search", rows: list | None = None, count: int | None = None, cursor: str = "next") -> dict:
    rows = [] if rows is None else rows
    container, field = {"search": ("resultList", "result"), "references": ("referenceList", "reference"),
                        "citations": ("citationList", "citation")}[kind]
    return {"hitCount": len(rows) if count is None else count, container: {field: rows}, "nextCursorMark": cursor}


def crossref_page(rows=None, count=None, cursor="next", query=None):
    rows = [] if rows is None else rows
    message = {"total-results": len(rows) if count is None else count, "items": rows, "next-cursor": cursor}
    if query is not None:
        message["query"] = {"search-terms": query}
    return {"status": "ok", "message": message}


def crossref_article(identifier, title="Synthetic indexed work"):
    return {"DOI": "10.1234/" + identifier, "title": [title]}


class FakeClient:
    def __init__(self, handler=None):
        self.handler = handler or (lambda _: page())
        self.urls: list[str] = []

    def request(self, url: str, **kwargs: object) -> Response:
        self.urls.append(url)
        value = self.handler(url)
        if isinstance(value, Exception):
            raise value
        body = value if isinstance(value, bytes) else json.dumps(value).encode()
        return Response(body, "application/json", url, 200)


class DiscoveryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.addCleanup(self.tmp.cleanup)

    def plan(self, seeds=None, aliases=None, sources=None, **budgets):
        return build_plan(load_topic("pantothenate"), aliases or [], seeds or [], Budgets(page_size=2, **budgets),
                          sources=sources)

    def run_discovery(self, handler, plan=None):
        fake = FakeClient(handler)
        out = self.root / "result"
        result = execute(plan or self.plan(), out, online=True, client=fake)
        return result, fake, out

    def test_bounded_json_checks_open_file_length_and_limit(self):
        from litsearch import discovery
        path = self.root / "test.json"
        path.write_bytes(b"{}")
        with patch.object(discovery, "MAX_JSON", 2):
            self.assertEqual(discovery._read_json(path), {})
            path.write_bytes(b"{} ")
            with self.assertRaisesRegex(ValueError, "exceeds"):
                discovery._read_json(path)
        with patch("litsearch.discovery.os.fstat") as stat:
            for size in (2, 4):
                stat.return_value.st_size = size
                with self.assertRaisesRegex(ValueError, "size changed"):
                    discovery._read_json(path)

    def test_discovery_uses_the_checked_topic_snapshot(self):
        from litsearch import discovery
        expected = load_topic()
        checked = json.loads(json.dumps(expected.to_dict()))
        with patch.object(discovery, "_read_json", return_value=checked) as read:
            self.assertEqual(discovery.load_discovery_topic("other"), expected)
        read.assert_called_once()

    def test_cancellation_keeps_replayable_pages_without_final_report(self):
        def handler(url):
            if len(client.urls) > 1:
                raise KeyboardInterrupt
            return page(rows=[article("1"), article("2")], count=3)

        client = FakeClient(handler)
        plan, out = self.plan(), self.root / "cancelled"
        with self.assertRaises(KeyboardInterrupt):
            execute(plan, out, online=True, client=client)
        self.assertFalse((out / "discovery.json").exists())
        log = json.loads((out / "responses.json").read_bytes())
        self.assertEqual([row["status"] for row in log], ["received", "interrupted"])
        report = execute(plan, self.root / "offline", replay_dir=out)
        self.assertEqual(report["status"], "partial")
        self.assertEqual(report["counts"]["candidates"], 2)

    def test_retry_uses_only_saved_failed_requests_without_spending_successes_twice(self):
        plan = self.plan(aliases=["extra term"])
        out = self.root / "initial"
        original = FakeClient(lambda url: TimeoutError("private text") if "extra+term" in url else page())
        first = execute(plan, out, online=True, client=original)
        self.assertEqual(first["status"], "partial")
        saved = {p.name: p.read_bytes() for p in out.iterdir()}
        self.assertNotIn(b"private text", saved["responses.json"])
        failed = [row for row in json.loads(saved["responses.json"]) if row["status"] == "failed"]
        self.assertGreater(len(failed), 0)
        self.assertLess(len(failed), len(original.urls))
        second = self.root / "retry"
        more = FakeClient(lambda _: page(rows=[article("9")]))
        report = execute(plan, second, online=True, client=more, retry_failed_dir=out)
        self.assertEqual(more.urls, [item["url"] for item in failed])
        self.assertEqual(report["status"], "bounded_retrieval_finished")
        index = json.loads((second / "responses.json").read_bytes())
        self.assertEqual([row["url"] for row in index if row["origin"] == "network"], more.urls)
        self.assertTrue(any(row["origin"] == "snapshot" for row in index))
        self.assertEqual(saved, {p.name: p.read_bytes() for p in out.iterdir()})
        self.assertEqual(report, execute(plan, self.root / "replayed", replay_dir=second))

    def test_retry_never_automatically_contacts_a_new_page_or_a_saved_arbitrary_url(self):
        src = self.root / "failed"
        plan = self.plan()
        execute(plan, src, online=True, client=FakeClient(lambda _: TimeoutError()))
        bad_url = "https://api.crossref.org/works/10.1234/other"
        index = src / "responses.json"
        log = json.loads(index.read_bytes())
        first_url = log[0]["url"]
        log.append({"url": bad_url, "request_id": 2, "status": "failed"})
        index.write_text(json.dumps(log), encoding="utf-8")
        fake = FakeClient(lambda _: page(rows=[article("1"), article("2")], count=3))
        dest = self.root / "retry"
        report = execute(plan, dest, online=True, client=fake, retry_failed_dir=src)
        self.assertEqual(fake.urls, [first_url])
        self.assertEqual(report["status"], "partial")
        self.assertEqual(report["counts"]["candidates"], 2)
        self.assertEqual(json.loads((dest / "responses.json").read_bytes())[1]["status"], "unavailable")
        # A replay miss is not a new failed live request. Repeated retries cannot crawl further.
        fake = FakeClient()
        again = execute(plan, self.root / "again", online=True, client=fake, retry_failed_dir=dest)
        self.assertEqual(fake.urls, [])
        self.assertEqual(again["status"], "partial")

    def test_retry_requires_online_and_a_valid_immutable_snapshot(self):
        src = self.root / "source"
        plan = self.plan(aliases=["extra term"])
        execute(plan, src, online=True, client=FakeClient(lambda url: page() if "extra+term" in url else TimeoutError()))
        fake = FakeClient()
        with self.assertRaises(ValueError):
            execute(plan, self.root / "accidental-online", retry_failed_dir=src, client=fake)
        with self.assertRaises(ValueError):
            execute(self.plan(), self.root / "changed", retry_failed_dir=src, client=fake, online=True)
        with self.assertRaises(SystemExit):
            main(["--retry-failed", str(src), "--out-dir", str(self.root / "implicit")])
        with self.assertRaises(SystemExit):
            main(["--replay", str(src), "--max-pages", "1", "--out-dir", str(self.root / "override")])
        next(src.glob("response_*.json")).write_bytes(b"{}")
        with self.assertRaisesRegex(ValueError, "digest"):
            execute(plan, self.root / "tampered", retry_failed_dir=src, online=True, client=fake)
        self.assertFalse((self.root / "tampered").exists())
        self.assertEqual(fake.urls, [])

    def test_service_error_inside_a_page_cannot_establish_zero_or_end_of_search(self):
        cases = [
            ("crossref", {**crossref_page(), "items": [crossref_article("misplaced")]}),
            ("crossref", {"status": "ok", "message": {"total-results": 0, "items": [], "errors": ["busy"]}}),
            ("crossref", crossref_page([{**crossref_article("bad"), "error": "busy"}])),
            ("europepmc", {**page(), "result": [article("69")]}),
            ("europepmc", {"hitCount": 0, "resultList": {"result": [], "errorMessage": "busy"}}),
            ("europepmc", page(rows=[article("19", errorCode="busy")])),
        ]
        for pos, (source, data) in enumerate(cases):
            with self.subTest(source=source, pos=pos):
                plan = self.plan(sources=[source])
                out = self.root / str(pos)
                report = execute(plan, out, online=True, client=FakeClient(lambda _: data))
                self.assertEqual(report["status"], "partial")
                self.assertEqual(report["coverage"][0]["status"], "failed")
                self.assertEqual(report["candidates"], [])
                self.assertNotIn("busy", str(report["errors"]))
                # Retain the raw response. Offline replay must make the same decision.
                self.assertEqual(execute(plan, self.root / f"replay-{pos}", replay_dir=out), report)

    def test_nested_error_in_references_or_citations_is_not_a_clean_empty_page(self):
        def request(url):
            for kind in ("references", "citations"):
                if f"/{kind}?" in url:
                    data = page(kind)
                    data[kind[:-1] + "List"]["status"] = "failed"
                    return data
            return page()

        report, _, _ = self.run_discovery(request, self.plan(seeds=[{"source": "MED", "id": "1"}]))
        states = {item["route"]["kind"]: item["status"] for item in report["coverage"]}
        self.assertEqual((states["references"], states["citations"]), ("failed", "failed"))
        self.assertEqual(states["query"], "zero_hit")

    def test_retry_does_not_refetch_malformed_responses_or_hide_errors(self):
        plan = self.plan()
        src = self.root / "malformed"
        original = execute(plan, src, online=True, client=FakeClient(lambda _: page(count=3)))
        client = FakeClient()
        retry = execute(plan, self.root / "refused", online=True, client=client, retry_failed_dir=src)
        self.assertEqual(client.urls, [])
        self.assertEqual(retry, original)
        self.assertEqual(retry["status"], "partial")
        with patch("builtins.print") as output:
            code = main(["--replay", str(src), "--out-dir", str(self.root / "cli-bad")])
        self.assertEqual(code, 2)
        summary = json.loads(output.call_args.args[0])
        self.assertEqual(summary["recovery"], {"new_search": len(original["errors"])})
        self.assertEqual(summary["request_usage"]["network"], 0)

    def test_local_save_failure_is_not_a_retryable_network_failure(self):
        def obstruct_save(_):
            (self.root / "local" / "response_0001.json").mkdir()
            return page()
        plan = self.plan(requests=1)
        report = execute(plan, self.root / "local", online=True, client=FakeClient(obstruct_save))
        self.assertEqual(report["coverage"][0]["recovery"], "check_local")
        self.assertEqual(report["coverage"][0]["status"], "failed")
        self.assertEqual(report["counts"]["requests"], 1)

    def test_default_plan_is_offline_and_preserves_protocol(self):
        fake = FakeClient(lambda _: self.fail("offline contacted network"))
        plan = self.plan(aliases=["synthetic additional alias"])
        result = execute(plan, self.root / "plan", client=fake)
        self.assertEqual(result["status"], "offline_plan")
        self.assertEqual(result["schema_version"], 2)
        self.assertFalse(fake.urls)
        saved = json.loads((self.root / "plan" / "plan.json").read_text(encoding="utf-8"))
        self.assertEqual(saved, plan)
        self.assertEqual(saved["topic_fingerprint"], load_topic().fingerprint)
        self.assertIn('TITLE_ABS:"synthetic additional alias"', saved["queries"][1])

    def test_alias_and_seed_reject_query_or_url_injection(self):
        for alias in ['x" OR *', "x:evil", "x\nquery", "(foo)", "OR", "", 123]:
            with self.subTest(alias=alias), self.assertRaises(ValueError):
                validate_aliases([alias])
        for seed in [{"source": "MED", "id": "../9"}, {"source": "evil", "id": "1"},
                     {"source": "MED", "id": "1", "url": "http://localhost"}, {"doi": "invented"}]:
            with self.subTest(seed=seed), self.assertRaises(ValueError):
                validate_seeds([seed])
        self.assertEqual(validate_seeds([{"source": "pmc", "id": "pmc12"}]), [{"source": "PMC", "id": "PMC12"}])

    def test_search_cursor_pagination(self):
        def handler(url):
            cursor = parse_qs(urlsplit(url).query)["cursorMark"][0]
            return page(rows=[article("1"), article("2")], count=3) if cursor == "*" else page(rows=[article("3")], count=3)
        report, fake, out = self.run_discovery(handler)
        self.assertEqual(report["counts"]["candidates"], 3)
        self.assertEqual(report["schema_version"], 2)
        self.assertEqual(len(fake.urls), 2)
        self.assertEqual(report["status"], "bounded_retrieval_finished")
        self.assertEqual(report["counts"]["requests"], 2)
        self.assertEqual(report["counts"]["page_attempts"], 2)
        self.assertEqual(report["counts"]["pages"], 2)
        self.assertEqual(report["coverage"][0]["status"], "api_reported_end")
        for row in json.loads((out / "responses.json").read_text()):
            self.assertEqual(hashlib.sha256((out / row["file"]).read_bytes()).hexdigest(), row["sha256"])

    def test_literal_aliases_reject_wildcard_operators(self):
        for alias in ("*", "foo*", "foo?", "foo~", "foo^2"):
            with self.subTest(alias=alias), self.assertRaises(ValueError):
                validate_aliases([alias])

    def test_doi_seed_rejects_control_characters(self):
        for control in ("\x00", "\x01", "\x1f", "\x7f"):
            with self.subTest(control=repr(control)), self.assertRaises(ValueError):
                validate_seeds([{"doi": "10.1234/foo" + control + "bar"}])

    def test_seed_decodes_url_path_before_checking_query_restrictions(self):
        seeds = validate_seeds([{"doi": value} for value in (
            "https://doi.org/10.1234/M%2523%CE%94?ref=p#one", "10.1234/m%23Δ",
            "https://doi.org/10.1234/M%23%CE%94", "10.1234/m#Δ", "10.1234/m#δ")])
        self.assertEqual(seeds, [{"doi": "10.1234/m%23Δ"}, {"doi": "10.1234/m#Δ"},
                                 {"doi": "10.1234/m#δ"}])
        self.assertEqual(validate_seeds(seeds), seeds)
        for escape in ("%22", "%5C", "%00", "%0A", "%9B", "%"):
            with self.subTest(escape=escape), self.assertRaises(ValueError):
                validate_seeds([{"doi": "https://doi.org/10.1234/test" + escape}])

    def test_link_seed_survives_search_replay_conversion_and_merge(self):
        from litsearch.core import merge_records
        from litsearch.models import Record
        from litsearch.topics import keyword_topic
        title = "Optical detector sampling"
        name = "10.1234/Δ%23r?piece#1"
        link = "https://doi.org/10.1234/%CE%94%2523R%3Fpiece%231?ref=outer#other"

        def handler(url):
            if urlsplit(url).netloc == "api.crossref.org":
                return crossref_page([{**crossref_article("x", title), "DOI": link}])
            return page(rows=[article("1", title, doi=name)])

        topic = keyword_topic(["optical detector"])
        plan = build_plan(topic, [], [{"doi": link}], Budgets(page_size=2, depth=0),
                          sources=["europepmc", "crossref"])
        report, client, folder = self.run_discovery(handler, plan)
        queries = [parse_qs(urlsplit(u).query)["query"][0] for u in client.urls]
        self.assertIn(f'DOI:"{name}"', queries)
        candidate, = report["candidates"]
        self.assertEqual(candidate["identifiers"], ["doi:" + name, "epmc:MED:1"])
        fake = FakeClient(lambda _: self.fail("offline replay must not contact a service"))
        replay = self.root / "replayed"
        self.assertEqual(execute(plan, replay, replay_dir=folder, client=fake), report)
        raw, provenance = convert_discovery(replay / "discovery.json")
        self.assertFalse(provenance["candidates"][0]["withheld"])
        self.assertEqual(len(raw), 3)
        self.assertEqual({(r["doi"], r["url"]) for r in raw},
                         {(name, "https://doi.org/10.1234/%CE%94%2523r%3Fpiece%231")})
        merged, = merge_records([Record.from_dict(row) for row in raw], topic)
        self.assertEqual(merged.doi, name)

    def test_legacy_angle_delimited_dois_do_not_discard_the_entire_crossref_page(self):
        from litsearch.topics import keyword_topic
        from litsearch.core import norm_doi
        first = "10.1234/(SICI)0000-0000(199911)2:3<123::AID-TEST>3.0.CO;2-Z"
        second = first.replace("3.0.CO;2-Z", "3.3.CO;2-A")
        third = "10.1234/ordinary"
        works = [dict(crossref_article("placeholder", "Optical sensors and detectors"),
                      DOI=doi, type="journal-article") for doi in (first, second, third)]
        plan = build_plan(keyword_topic(["optical sensors"]), [], [], Budgets(page_size=3, depth=0),
                          sources=["crossref"], crossref_journal_only=True)
        report, _, folder = self.run_discovery(lambda url: crossref_page(works), plan)
        self.assertEqual(report["errors"], [])
        self.assertEqual(len(report["candidates"]), 3)
        replay = self.root / "again"
        self.assertEqual(execute(plan, replay, replay_dir=folder), report)
        raw, _ = convert_discovery(replay / "discovery.json")
        self.assertEqual({row["doi"] for row in raw}, {first.lower(), second.lower(), third})
        for row in raw:
            self.assertNotRegex(row["url"], "[<>]")
            self.assertEqual(norm_doi(row["url"]), row["doi"])
        self.assertEqual(len(validate_seeds([{"doi": r["url"]} for r in raw])), 3)

    def test_bad_brackets_and_quoted_delimiters_are_not_legacy_doi_fields(self):
        for tail in ("<garbage>", "<a:b", "a:b>", "<<a:b>>", "<a:b><c:d>", '<a:"b>', "<12:ab\\cd>"):
            with self.subTest(tail=tail), self.assertRaises(ValueError):
                validate_seeds([{"doi": "10.1234/sample" + tail}])

    def test_exact_replay_is_network_free_and_deterministic(self):
        plan = self.plan(seeds=[{"source": "MED", "id": "1"}])
        def handler(url):
            kind = urlsplit(url).path.rsplit("/", 1)[1]
            return page(kind=kind, rows=[article("2")]) if kind in {"references", "citations"} else page()
        report, _, out = self.run_discovery(handler, plan)
        fake = FakeClient(lambda _: self.fail("replay contacted network"))
        replay = execute(plan, self.root / "replay", replay_dir=out, client=fake)
        self.assertEqual(report, replay)
        self.assertFalse(fake.urls)
        with patch("builtins.print") as output:
            main(["--replay", str(out), "--out-dir", str(self.root / "cli-replay")])
        summary = json.loads(output.call_args.args[0])
        self.assertEqual(summary["mode"], "replay")
        self.assertEqual(summary["counts"], report["counts"])
        self.assertEqual(sum(summary["coverage"].values()), len(report["coverage"]))
        self.assertEqual(summary["errors"], len(report["errors"]))

    def test_plan_tampering_is_rejected(self):
        plan = self.plan()
        plan["queries"] = ['* OR private:everything']
        with self.assertRaises(ValueError):
            validate_plan(plan)
        with self.assertRaises(ValueError):
            execute(plan, self.root / "bad")
        self.assertFalse((self.root / "bad").exists())

    def test_equal_numeric_values_do_not_hide_plan_type_changes(self):
        from litsearch.discovery import load_discovery_topic
        plan = build_plan(load_discovery_topic("wet_etch"), [], [], Budgets())
        for version in (True, 1.0):
            with self.assertRaises(ValueError):
                validate_plan(dict(plan, schema_version=version))
        saved = copy.deepcopy(plan)
        saved["budgets"]["depth"] = 1.0
        (self.root / "plan.json").write_text(json.dumps(saved), encoding="utf-8")
        (self.root / "responses.json").write_text("[]", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "integers"):
            execute(plan, self.root / "out", replay_dir=self.root)

    def test_schema_zero_and_malformed_are_distinct(self):
        for bad in [{}, {"hitCount": False, "resultList": {"result": []}},
                    {**page(), "errorCode": "overloaded"}, {**page(), "status": "failed"},
                    {**page(), "errorMessage": "temporary error"},
                    {"hitCount": 1, "resultList": {"result": []}},
                    {"hitCount": 0, "resultList": {"result": [article("1")]}},
                    page(rows=[{"source": "MED", "id": "1"}])]:
            out = self.root / ("bad" + str(len(list(self.root.iterdir()))))
            report = execute(self.plan(), out, online=True, client=FakeClient(lambda _, value=bad: value))
            self.assertEqual(report["status"], "partial")
            self.assertTrue(report["errors"])
        report, _, _ = self.run_discovery(lambda _: {"hitCount": 0})
        self.assertEqual(report["status"], "bounded_retrieval_finished")
        self.assertEqual(report["counts"]["candidates"], 0)

    def test_repeated_cursor_retains_first_page(self):
        report, fake, _ = self.run_discovery(lambda _: page(rows=[article("1"), article("2")], count=4, cursor="*"))
        self.assertEqual(report["status"], "partial")
        self.assertEqual(report["counts"]["candidates"], 2)
        self.assertEqual(len(fake.urls), 1)

    def test_repeated_page_and_changing_count_are_errors(self):
        for change in (False, True):
            calls = []
            def handler(url):
                calls.append(url)
                return page(rows=[article("1"), article("2")], count=5 if change and len(calls) == 2 else 4)
            report = execute(self.plan(), self.root / str(change), online=True, client=FakeClient(handler))
            self.assertEqual(report["status"], "partial")
            self.assertEqual(report["counts"]["candidates"], 2)

    def test_search_recovers_boundary_overlaps_over_sixty_pages(self):
        responses = []
        next_id = 1
        for index in range(60):
            overlap = 0 if not responses else 1 + index % 2
            prefix = responses[-1][-overlap:] if overlap else []
            new_count = 1 if index == 59 else 4 - overlap
            responses.append([*prefix, *(article(str(i)) for i in range(next_id, next_id + new_count))])
            next_id += new_count
        total = next_id - 1

        def handler(url):
            cursor = parse_qs(urlsplit(url).query)["cursorMark"][0]
            index = 0 if cursor == "*" else int(cursor)
            return page(rows=responses[index], count=total, cursor=str(index + 1))

        plan = build_plan(load_topic(), [], [], Budgets(requests=60, pages=60, records=240, page_size=4))
        report, fake, _ = self.run_discovery(handler, plan)
        self.assertEqual(len(fake.urls), 60)
        self.assertEqual(report["status"], "bounded_retrieval_finished")
        self.assertFalse(report["errors"])
        self.assertEqual(report["counts"]["pages"], 60)
        self.assertEqual(report["counts"]["candidates"], total)
        self.assertEqual(report["counts"]["observations"], total)
        coverage = report["coverage"][0]
        self.assertEqual(coverage["status"], "api_reported_end")
        self.assertEqual(coverage["returned"], total)
        self.assertEqual(sum(p.get("boundary_duplicates_skipped", 0) for p in coverage["pages"]),
                         sum(len(rows) for rows in responses) - total)

    def test_search_rejects_duplicates_outside_an_identical_boundary(self):
        for index, second in enumerate(([article("1"), article("3")],
                                        [article("2", "Changed title"), article("3")])):
            def handler(url):
                cursor = parse_qs(urlsplit(url).query)["cursorMark"][0]
                rows = [article("1"), article("2")] if cursor == "*" else second
                return page(rows=rows, count=4)

            report = execute(self.plan(), self.root / f"duplicate-{index}", online=True, client=FakeClient(handler))
            self.assertEqual(report["status"], "partial")
            self.assertEqual(report["counts"]["candidates"], 2)
            self.assertEqual(report["counts"]["pages"], 1)
            self.assertEqual(report["errors"][0]["reason"], "malformed_or_repeated_page")

    def test_request_page_and_record_limits_are_explicit(self):
        for key in ("requests", "pages", "records"):
            plan = self.plan(**{key: 1})
            report = execute(plan, self.root / key, online=True,
                             client=FakeClient(lambda _: page(rows=[article("1"), article("2")], count=4)))
            self.assertEqual(report["status"], "partial")
            self.assertEqual(report["truncations"][0]["reason"], key[:-1] + "_budget" if key != "pages" else "page_budget")
            self.assertLessEqual(report["counts"]["requests"], plan["budgets"]["requests"])
            self.assertLessEqual(report["counts"]["observations"], plan["budgets"]["records"])

    def test_backward_forward_pagination_and_cycle(self):
        plan = self.plan(seeds=[{"source": "MED", "id": "1"}], depth=3)
        def handler(url):
            path = urlsplit(url).path
            kind = path.rsplit("/", 1)[1]
            if kind == "search":
                return page()
            parent = path.split("/")[-2]
            number = int(parse_qs(urlsplit(url).query)["page"][0])
            if parent == "1" and kind == "references":
                return page(kind, [article("2"), article("3")] if number == 1 else [article("4")], 3)
            if parent == "2" and kind == "references":
                return page(kind, [article("1")])
            if parent == "1" and kind == "citations":
                return page(kind, [article("5")])
            return page(kind)
        report, fake, _ = self.run_discovery(handler, plan)
        self.assertEqual(report["counts"]["candidates"], 5)
        edges = {(e["from"], e["to"]) for e in report["edges"]}
        self.assertIn(("epmc:MED:1", "epmc:MED:2"), edges)
        self.assertIn(("epmc:MED:5", "epmc:MED:1"), edges)
        self.assertIn(("epmc:MED:2", "epmc:MED:1"), edges)
        self.assertEqual(sum("/MED/1/references?" in url and "page=1" in url for url in fake.urls), 1)

    def test_late_bridge_keeps_first_identity_and_new_aliases_resolve_to_it(self):
        plan = self.plan(aliases=["new alias"])
        batches = iter([[article("1"), article("2", doi="10.1234/b")],
                        [article("2", doi="10.1234/a"), article("1", doi="10.1234/b")],
                        [article("3", doi="10.1234/a")]])
        result, _, _ = self.run_discovery(lambda url: page(rows=next(batches)), plan)
        self.assertFalse(result["errors"])
        self.assertEqual(len(result["candidates"]), 1)
        only = result["candidates"][0]
        self.assertEqual(only["candidate_id"], "epmc:MED:1")
        self.assertEqual(len(only["observations"]), 5)
        self.assertEqual(only["conflicts"]["doi"], ["10.1234/b", "10.1234/a"])

    def test_identity_dedup_preserves_conflicting_metadata_and_routes(self):
        calls = []
        def handler(url):
            calls.append(url)
            title = "Title A" if len(calls) == 1 else "Title B"
            return page(rows=[article("1", title, doi="10.1234/synthetic")])
        report, _, _ = self.run_discovery(handler, self.plan(aliases=["extra term"]))
        self.assertEqual(report["counts"]["candidates"], 1)
        candidate = report["candidates"][0]
        self.assertEqual(candidate["conflicts"]["title"], ["Title A", "Title B"])
        self.assertEqual(len(candidate["observations"]), 3)
        self.assertIn("user_alias", {obs["route"].get("route_class") for obs in candidate["observations"]})
        self.assertEqual(candidate["status"], "unreviewed")
        self.assertIsNone(candidate["approval"])

    def test_title_only_references_remain_unresolved(self):
        def handler(url):
            kind = urlsplit(url).path.rsplit("/", 1)[1]
            return page(kind, [{"title": "Same name", "unstructured": "10.9999/not-an-explicit-doi"}]) if kind == "references" else page(kind)
        report, _, _ = self.run_discovery(handler, self.plan(seeds=[{"source": "MED", "id": "1"}]))
        self.assertEqual(report["counts"]["unresolved"], 1)
        self.assertEqual(report["counts"]["candidates"], 1)
        self.assertFalse(report["edges"])

    def test_bridge_merge_during_citation_queue_preserves_closed_graph(self):
        plan = self.plan(seeds=[{"source": "MED", "id": "1"}], depth=3)
        def handler(url):
            kind = urlsplit(url).path.rsplit("/", 1)[1]
            parent = urlsplit(url).path.split("/")[-2]
            if kind == "search":
                return page(rows=[article("2"), article("3", doi="10.1234/bridge")])
            if parent == "1" and kind == "references":
                return page(kind, [article("3"), article("2", doi="10.1234/bridge")])
            if parent == "3" and kind == "references":
                return page(kind, [article("4")])
            return page(kind)
        report, _, _ = self.run_discovery(handler, plan)
        identities = {row["candidate_id"] for row in report["candidates"]}
        self.assertTrue(report["identity_redirects"])
        for edge in report["edges"]:
            self.assertIn(edge["from"], identities)
            self.assertIn(edge["to"], identities)

    def test_crossref_fallback_retains_unresolved_and_forward_unknown(self):
        def handler(url):
            if url.startswith("https://api.crossref.org/"):
                return {"status": "ok", "message": {"DOI": "10.1234/seed", "reference-count": 2,
                        "reference": [{"DOI": "10.1234/child"}, {"unstructured": "Unknown paper"}]}}
            return page()
        report, _, _ = self.run_discovery(handler, self.plan(seeds=[{"doi": "10.1234/seed"}]))
        self.assertEqual(report["counts"]["candidates"], 2)
        self.assertEqual(report["counts"]["unresolved"], 1)
        self.assertEqual(report["seed_routes"][0]["registration"]["status"], "registered")
        self.assertEqual(report["seed_routes"][0]["doi_resolution"]["status"], "zero_hit")
        self.assertEqual(report["seed_routes"][0]["forward_citations"]["status"], "unavailable")
        self.assertIn("no_forward_endpoint", report["seed_routes"][0]["forward_citations"]["reason"])
        self.assertFalse(report["exhaustive_recall"])

    def test_seed_summary_keeps_fallback_route_when_record_budget_runs_out(self):
        plan = self.plan(seeds=[{"doi": "10.1234/seed"}], pages=4, records=1)

        def handler(url):
            if urlsplit(url).netloc == "api.crossref.org":
                return {"status": "ok", "message": {"DOI": "10.1234/seed", "reference-count": 1,
                        "reference": [{"DOI": "10.1234/child"}]}}
            return page()

        report, fake, _ = self.run_discovery(handler, plan)
        self.assertEqual(urlsplit(fake.urls[-1]).netloc, "api.crossref.org")
        backward = report["seed_routes"][0]["backward_citations"]
        self.assertEqual(backward["route"]["provider"], "crossref")
        self.assertEqual(backward["status"], "budget_truncated")
        self.assertEqual(backward["reason"], "record_budget")
        audit = next(row for row in report["coverage"] if row["route"] == backward["route"])
        self.assertEqual(audit["page_attempts"], 1)
        self.assertEqual(audit["status"], backward["status"])

    def test_budget_marks_every_started_route_with_unread_pages(self):
        plan = self.plan(aliases=["specific term"], pages=2)
        report, _, _ = self.run_discovery(
            lambda _: page(rows=[article("1"), article("2")], count=3), plan)
        attempted = [row for row in report["coverage"] if row["page_attempts"]]
        self.assertEqual(len(attempted), 2)
        self.assertTrue(all(row["status"] == "budget_truncated" and row["reason"] == "page_budget"
                            for row in attempted))

    def test_network_error_keeps_specific_reason_and_single_request_diagnostic(self):
        report, _, _ = self.run_discovery(lambda _: RuntimeError("network unavailable"),
                                          self.plan(requests=1))
        first = next(row for row in report["coverage"] if row["page_attempts"])
        self.assertEqual(first["reason"], "request_or_response_failure")
        self.assertEqual(first["status"], "failed")
        self.assertEqual(len(report["errors"]), 1)
        self.assertEqual(report["errors"][0]["request_id"], 1)

    def test_partial_http_json_cannot_be_recorded_as_zero_hits_or_reused(self):
        client = FakeClient()
        client.request = lambda url, **_: Response(json.dumps(page()).encode(), "application/json", url, 206)
        out = self.root / "partial-http"
        report = execute(self.plan(requests=1), out, online=True, client=client)
        self.assertEqual(report["counts"]["pages"], 0)
        self.assertEqual(report["counts"]["candidates"], 0)
        self.assertEqual(report["coverage"][0]["status"], "failed")
        entry, = json.loads((out / "responses.json").read_bytes())
        self.assertEqual(entry["status"], "failed")
        self.assertEqual(entry["http_status"], 206)
        self.assertEqual(entry["failure_category"], "incomplete_response")
        self.assertEqual(report["errors"][0]["failure_category"], "incomplete_response")
        self.assertNotIn("file", entry)
        self.assertFalse((out / "response_0001.json").exists())

    def test_doi_fallback_gets_budget_before_keyword_continuations(self):
        plan = self.plan(seeds=[{"doi": "10.1234/seed"}], pages=5)
        def handler(url):
            if url.startswith("https://api.crossref.org/works/10.1234%2Fseed"):
                return {"status": "ok", "message": {"DOI": "10.1234/seed",
                        "reference-count": 0, "reference": []}}
            params = parse_qs(urlsplit(url).query)
            if params.get("query") == ['DOI:"10.1234/seed"']:
                return page()
            cursor = params.get("cursorMark", ["*"])[0]
            offset = 0 if cursor == "*" else int(cursor.split("-")[-1]) * 2
            next_cursor = "cursor-1" if cursor == "*" else "cursor-" + str(int(cursor.split("-")[-1]) + 1)
            return page(rows=[article(str(100 + offset)), article(str(101 + offset))],
                        count=100, cursor=next_cursor)
        report, fake, _ = self.run_discovery(handler, plan)
        crossref_url = next(i for i, url in enumerate(fake.urls)
                            if url.startswith("https://api.crossref.org/works/10.1234%2Fseed"))
        continuation_urls = [i for i, url in enumerate(fake.urls)
                             if parse_qs(urlsplit(url).query).get("cursorMark", ["*"])[0] != "*"]
        self.assertTrue(continuation_urls, (report["counts"], report["truncations"], report["coverage"], fake.urls))
        self.assertLess(crossref_url, min(continuation_urls))
        crossref_routes = [row for row in report["coverage"]
                           if row["route"].get("provider") == "crossref"
                           and row["route"].get("seed") == {"doi": "10.1234/seed"}
                           and row["route"].get("direction") == "backward"]
        self.assertEqual(len(crossref_routes), 1)
        self.assertEqual(crossref_routes[0]["status"], "api_reported_end")
        seed_route = report["seed_routes"][0]["backward_citations"]
        self.assertEqual(seed_route["route"], crossref_routes[0]["route"])
        self.assertEqual(seed_route["status"], crossref_routes[0]["status"])
        self.assertLessEqual(report["counts"]["pages"], plan["budgets"]["pages"])

    def test_doi_resolver_pagination_completes_before_crossref_fallback(self):
        plan = self.plan(seeds=[{"doi": "10.1234/seed"}], aliases=["specific alias"], pages=8)
        doi_calls = 0

        def handler(url):
            nonlocal doi_calls
            parts = urlsplit(url)
            if parts.netloc == "api.crossref.org":
                self.fail("Crossref fallback must wait for the paginating DOI resolver")
            if parts.path.endswith("/references") or parts.path.endswith("/citations"):
                return page(parts.path.rsplit("/", 1)[1])
            query = parse_qs(parts.query).get("query", [""])[0]
            if query == 'DOI:"10.1234/seed"':
                doi_calls += 1
                cursor = parse_qs(parts.query).get("cursorMark", ["*"])[0]
                if cursor == "*":
                    return page(rows=[article("50", doi="10.1234/seed"),
                                      article("51", doi="10.1234/seed")], count=3,
                                cursor="resolver-next")
                return page(rows=[article("52", doi="10.1234/seed")], count=3,
                            cursor="resolver-finished")
            return page()

        report, fake, _ = self.run_discovery(handler, plan)
        self.assertEqual(doi_calls, 2)
        self.assertFalse(any(urlsplit(url).netloc == "api.crossref.org" for url in fake.urls))
        seed_route = report["seed_routes"][0]
        self.assertEqual(seed_route["doi_resolution"]["status"], "api_reported_end")
        self.assertEqual(seed_route["backward_citations"]["status"], "zero_hit")
        self.assertEqual(seed_route["forward_citations"]["status"], "zero_hit")
        for field, direction in (("backward_citations", "backward"),
                                 ("forward_citations", "forward")):
            audit = [row for row in report["coverage"]
                     if row["route"].get("seed") == {"doi": "10.1234/seed"}
                     and row["route"].get("direction") == direction
                     and row["route"].get("provider") == "europepmc"]
            self.assertEqual(len(audit), 1, field)
            self.assertEqual(seed_route[field]["route"], audit[0]["route"])

    def test_depth_zero_registers_seed_without_neighbor_requests(self):
        plan = self.plan(seeds=[{"source": "MED", "id": "1"}], depth=0)
        report, fake, _ = self.run_discovery(lambda _: page(), plan)
        paths = [urlsplit(url).path for url in fake.urls]
        self.assertFalse(any(path.endswith("/references") or path.endswith("/citations") for path in paths))
        self.assertEqual(report["counts"]["candidates"], 1)
        for field in ("backward_citations", "forward_citations"):
            detail = report["seed_routes"][0][field]
            self.assertEqual(detail["status"], "budget_truncated")
            self.assertEqual(detail["reason"], "depth_budget")
        self.assertFalse(report["edges"])

    def test_depth_one_fetches_seed_neighbors_but_does_not_expand_them(self):
        plan = self.plan(seeds=[{"source": "MED", "id": "1"}], depth=1)
        def handler(url):
            path = urlsplit(url).path
            if path.endswith("/references"):
                parent = path.split("/")[-2]
                return page("references", [article("2")]) if parent == "1" else page("references")
            if path.endswith("/citations"):
                parent = path.split("/")[-2]
                return page("citations", [article("3")]) if parent == "1" else page("citations")
            return page("search")
        report, fake, _ = self.run_discovery(handler, plan)
        paths = [urlsplit(url).path for url in fake.urls]
        self.assertIn("/europepmc/webservices/rest/MED/1/references", paths)
        self.assertIn("/europepmc/webservices/rest/MED/1/citations", paths)
        self.assertFalse(any("/MED/2/" in path or "/MED/3/" in path for path in paths))
        self.assertTrue(any(row["reason"] == "depth_budget" for row in report["truncations"]))

    def test_alias_and_seed_get_first_pages_before_broad_query_continuations(self):
        plan = self.plan(seeds=[{"source": "MED", "id": "1"}], aliases=["specific alias"], pages=6)
        def handler(url):
            parts = urlsplit(url)
            params = parse_qs(parts.query)
            if parts.path.endswith("/references") or parts.path.endswith("/citations"):
                kind = parts.path.rsplit("/", 1)[1]
                return page(kind)
            query = params["query"][0]
            if query == 'TITLE_ABS:"specific alias"':
                return page()
            cursor = params["cursorMark"][0]
            ids = (1, 2) if cursor == "*" else (3, 4)
            return page(rows=[article(str(i)) for i in ids], count=6,
                        cursor="next" if cursor == "*" else "next2")
        report, client, _ = self.run_discovery(handler, plan)
        parsed = [(urlsplit(url).path, parse_qs(urlsplit(url).query)) for url in client.urls]
        self.assertIn('TITLE_ABS:"specific alias"', parsed[0][1].get("query", []))
        self.assertTrue(any(path.endswith("/MED/1/references") for path, _ in parsed[:5]))
        self.assertTrue(any(path.endswith("/MED/1/citations") for path, _ in parsed[:5]))
        self.assertEqual(parsed[5][1]["query"], [plan["queries"][0]])
        self.assertEqual(parsed[5][1]["cursorMark"], ["next"])
        self.assertEqual(report["counts"]["page_attempts"], 6)
        self.assertEqual(report["counts"]["pages"], 6)
        term_route = next(row for row in report["coverage"]
                          if row["route"].get("route_class") == "topic_terms")
        alias_route = next(row for row in report["coverage"]
                           if row["route"].get("route_class") == "user_alias")
        seed_route = next(row for row in report["coverage"]
                          if row["route"].get("provider") == "europepmc"
                          and row["route"].get("direction") == "backward")
        source_route = next(row for row in report["coverage"]
                            if row["route"].get("route_class") == "source_baseline")
        self.assertEqual([alias_route["priority_order"], seed_route["priority_order"],
                          source_route["priority_order"], term_route["priority_order"]], [1, 2, 3, 4])
        self.assertEqual(term_route["status"], "budget_truncated")
        self.assertEqual(term_route["pages_validated"], 1)
        self.assertFalse(report["exhaustive_recall"])

    def test_failed_and_unattempted_routes_are_distinct_and_failures_are_not_pages(self):
        plan = self.plan(seeds=[{"source": "MED", "id": "1"}], aliases=["fragile alias"], requests=1)
        def handler(url):
            if parse_qs(urlsplit(url).query).get("query") == ['TITLE_ABS:"fragile alias"']:
                return RuntimeError("network error")
            return page()
        report, client, _ = self.run_discovery(handler, plan)
        self.assertEqual(len(client.urls), 1)
        self.assertEqual(report["counts"]["requests"], 1)
        self.assertEqual(report["counts"]["page_attempts"], 1)
        self.assertEqual(report["counts"]["pages"], 0)
        alias_route = next(row for row in report["coverage"]
                           if row["route"].get("route_class") == "user_alias")
        source_route = next(row for row in report["coverage"]
                            if row["route"].get("route_class") == "source_baseline")
        self.assertEqual(alias_route["status"], "failed")
        self.assertEqual(alias_route["priority_order"], 1)
        self.assertEqual(source_route["status"], "unattempted")
        self.assertEqual(source_route["priority_order"], 3)
        self.assertTrue(source_route["reason"] in (None, "request_budget"))

    def test_seed_record_budget_keeps_all_routes_and_marks_uncovered_work(self):
        plan = self.plan(seeds=[{"source": "MED", "id": "1"}, {"source": "MED", "id": "2"}],
                         aliases=["specific alias"], records=1)
        report, client, _ = self.run_discovery(
            lambda _: self.fail("record-budget stop must happen before network requests"), plan)
        self.assertFalse(client.urls)
        self.assertEqual(report["counts"]["observations"], 1)
        self.assertEqual(len(report["seed_routes"]), 2)
        self.assertEqual(report["seed_routes"][0]["registration"]["status"], "registered")
        self.assertEqual(report["seed_routes"][1]["registration"]["status"], "budget_truncated")
        for seed_route in report["seed_routes"]:
            self.assertEqual(seed_route["backward_citations"]["status"], "budget_truncated")
            self.assertEqual(seed_route["forward_citations"]["status"], "budget_truncated")
        alias_route = next(row for row in report["coverage"]
                           if row["route"].get("route_class") == "user_alias")
        self.assertEqual(alias_route["status"], "budget_truncated")
        self.assertEqual(alias_route["reason"], "record_budget")

    def test_partial_failure_keeps_work_and_does_not_echo_exception(self):
        sentinel = "private" + "_credential_" + "marker"
        def handler(url):
            kind = urlsplit(url).path.rsplit("/", 1)[1]
            if kind == "references":
                return RuntimeError(sentinel)
            return page(kind, [article("2")]) if kind == "citations" else page(kind)
        report, fake, out = self.run_discovery(handler, self.plan(seeds=[{"source": "MED", "id": "1"}]))
        self.assertEqual(report["status"], "partial")
        self.assertEqual(report["counts"]["candidates"], 2)
        self.assertTrue(any("/citations?" in url for url in fake.urls))
        self.assertNotIn(sentinel, (out / "discovery.json").read_text())

    def test_outputs_refuse_overwrite_and_replay_tampering(self):
        plan = self.plan()
        report, _, out = self.run_discovery(lambda _: page(), plan)
        before = (out / "discovery.json").read_bytes()
        with self.assertRaises(ValueError):
            execute(plan, out)
        self.assertEqual(before, (out / "discovery.json").read_bytes())
        (out / "response_0001.json").write_bytes(b"{}")
        with self.assertRaisesRegex(ValueError, "digest"):
            execute(plan, self.root / "replay", replay_dir=out)
        self.assertFalse((self.root / "replay").exists())

    def test_replay_checks_declared_request_number_and_size(self):
        plan = self.plan(sources=["crossref"], pages=1)
        report, _, out = self.run_discovery(lambda _: crossref_page([crossref_article("1")]), plan)
        index = out / "responses.json"
        row, = json.loads(index.read_bytes())
        for update in ({"bytes": row["bytes"] + 1}, {"request_id": 2}, {"request_id": True}):
            index.write_text(json.dumps([row | update]), encoding="utf-8")
            with self.subTest(update=update), self.assertRaisesRegex(ValueError, "replay"):
                execute(plan, self.root / "offline", replay_dir=out)
            self.assertFalse((self.root / "offline").exists())
        index.write_text(json.dumps([{k: v for k, v in row.items() if k not in ("request_id", "bytes")}]), encoding="utf-8")
        self.assertEqual(execute(plan, self.root / "offline", replay_dir=out), report)

    def test_cli_inputs_strict_json_and_offline_default(self):
        seeds = self.root / "seeds.json"
        seeds.write_text('[{"doi":"10.1234/test","doi":"10.1234/other"}]')
        self.assertEqual(main(["--out-dir", str(self.root / "bad"), "--seeds-json", str(seeds)]), 1)
        self.assertFalse((self.root / "bad").exists())
        self.assertEqual(main(["--out-dir", str(self.root / "ok")]), 0)

    def test_epmc_repeated_id_changed_title_is_not_complete(self):
        calls = []
        def handler(url):
            calls.append(url)
            return page(rows=[article("1"), article("2")], count=4) if len(calls) == 1 else page(
                rows=[article("1", "Changed title"), article("3")], count=4)
        report, _, _ = self.run_discovery(handler)
        self.assertEqual(report["status"], "partial")
        self.assertEqual(report["counts"]["candidates"], 2)

    def test_crossref_offline_plan_stores_individual_literal_queries(self):
        plan = self.plan(aliases=["additional alias"], sources=["crossref"])
        execute(plan, self.root / "crossref")
        self.assertEqual(plan["sources"], ["crossref"])
        self.assertEqual(plan["queries"], [])
        self.assertIn("additional alias", plan["crossref_queries"])
        self.assertTrue(all("TITLE_ABS" not in query for query in plan["crossref_queries"]))
        self.assertEqual(main(["--topic", "wet_etch", "--source", "crossref", "--out-dir", str(self.root / "cli")]), 0)

    def test_crossref_single_page_requests_score_and_replays_older_snapshots(self):
        plan = self.plan(sources=["crossref"], pages=1)
        report, fake, out = self.run_discovery(lambda _: crossref_page([crossref_article("1")]), plan)
        self.assertEqual(len(fake.urls), 1)
        suffix = "&sort=score&order=desc"
        self.assertTrue(fake.urls[0].endswith(suffix))
        self.assertEqual(execute(plan, self.root / "ranked", replay_dir=out), report)
        index = out / "responses.json"
        rows = json.loads(index.read_bytes())
        rows[0]["url"] = rows[0]["url"].removesuffix(suffix)
        index.write_text(json.dumps(rows), encoding="utf-8")
        self.assertEqual(execute(plan, self.root / "legacy", replay_dir=out), report)

    def test_crossref_two_pages_alias_routes_replay(self):
        plan = self.plan(aliases=["additional alias"], sources=["crossref"])
        first_query = plan["crossref_queries"][0]
        def handler(url):
            params = parse_qs(urlsplit(url).query)
            self.assertNotIn("sort", params)
            query, cursor = params["query"][0], params["cursor"][0]
            if query == first_query:
                rows = [crossref_article("1"), crossref_article("2")] if cursor == "*" else [crossref_article("3")]
                return crossref_page(rows, count=3, query=query)
            return crossref_page([crossref_article("1")], query=query)
        report, fake, out = self.run_discovery(handler, plan)
        self.assertEqual(report["status"], "bounded_retrieval_finished")
        self.assertEqual(report["counts"]["candidates"], 3)
        candidate = report["candidates"][0]
        self.assertEqual(len(candidate["observations"]), len(plan["crossref_queries"]))
        self.assertEqual(len(fake.urls), len(plan["crossref_queries"]) + 1)
        self.assertEqual(execute(plan, self.root / "replay", replay_dir=out), report)

    def test_crossref_malformed_totals_cursor_and_duplicates_are_partial(self):
        for label in ("total", "cursor", "duplicate", "query"):
            calls = []
            def handler(url):
                query = parse_qs(urlsplit(url).query)["query"][0]
                calls.append(url)
                if label == "total":
                    return crossref_page([], count="0")
                if label == "query":
                    return crossref_page([], query="wrong query")
                if len(calls) == 1:
                    return crossref_page([crossref_article("1"), crossref_article("2")], count=4,
                                         cursor="*" if label == "cursor" else "next")
                return crossref_page([crossref_article("1", "changed title"), crossref_article("3")], count=4)
            report = execute(self.plan(sources=["crossref"]), self.root / label, online=True, client=FakeClient(handler))
            self.assertEqual(report["status"], "partial")
            self.assertTrue(report["errors"])

    def test_mixed_provider_identity_merge_preserves_native_payloads(self):
        plan = self.plan(sources=["europepmc", "crossref"])
        def handler(url):
            if urlsplit(url).netloc == "api.crossref.org":
                return crossref_page([crossref_article("same", "Publisher title")])
            return page(rows=[article("1", "Index title", doi="10.1234/same")])
        report, _, _ = self.run_discovery(handler, plan)
        self.assertEqual(report["counts"]["candidates"], 1)
        candidate = report["candidates"][0]
        self.assertEqual(set(candidate["identifiers"]), {"epmc:MED:1", "doi:10.1234/same"})
        self.assertEqual({obs["route"]["provider"] for obs in candidate["observations"]}, {"europepmc", "crossref"})
        self.assertIn("title", candidate["conflicts"])

    def test_same_title_mixed_provider_candidate_reaches_bridge(self):
        title = "Synthetic shared title"
        epmc = article("1", title, doi="10.1234/same")
        crossref = crossref_article("same", title)

        def handler(url):
            if urlsplit(url).netloc == "api.crossref.org":
                return crossref_page([crossref])
            return page(rows=[epmc])

        report, _, out = self.run_discovery(handler, self.plan(sources=["europepmc", "crossref"]))
        candidate = report["candidates"][0]
        self.assertEqual(candidate["conflicts"], {})
        path = out / "discovery.json"
        rows, provenance = convert_discovery(path)
        self.assertEqual(len(rows), len(candidate["observations"]))
        self.assertFalse(provenance["candidates"][0]["withheld"])
        for observation in candidate["observations"]:
            expected = epmc if observation["route"]["provider"] == "europepmc" else crossref
            self.assertEqual(observation["payload"], expected)
        self.assertEqual(candidate["status"], "unreviewed")
        self.assertIsNone(candidate["approval"])

        for declared, withheld in [
            ({"title": [title, [title]]}, False),
            ({"title": [title, [title]], "unknown": ["value"]}, True),
            ({"title": [title, ["Unobserved title"]]}, True),
        ]:
            with self.subTest(declared=declared):
                candidate["conflicts"] = declared
                path.write_text(json.dumps(report), encoding="utf-8")
                rows, provenance = convert_discovery(path)
                saved = provenance["candidates"][0]
                self.assertEqual(saved["withheld"], withheld)
                self.assertEqual(saved["conflicts"], declared)
                self.assertEqual(len(rows), 0 if withheld else len(candidate["observations"]))

        candidate["conflicts"] = {"title": [title, [title]]}
        for change in [{"DOI": "10.1234/different"}, {"author": "invalid"}, {"title": [title.upper()]}]:
            with self.subTest(change=change):
                for observation in candidate["observations"]:
                    if observation["route"]["provider"] == "crossref":
                        observation["payload"] = {**crossref, **change}
                path.write_text(json.dumps(report), encoding="utf-8")
                rows, provenance = convert_discovery(path)
                self.assertEqual(rows, [])
                self.assertTrue(provenance["candidates"][0]["withheld"])

    def test_equivalent_title_formats_with_invalid_observation_are_withheld(self):
        title = "Synthetic shared title"
        for invalid_provider in ("europepmc", "crossref"):
            with self.subTest(invalid_provider=invalid_provider):
                epmc = article("1", title, doi="10.1234/same")
                crossref = crossref_article("same", title)
                if invalid_provider == "europepmc":
                    epmc["authorList"] = "invalid"
                else:
                    crossref["author"] = "invalid"

                def handler(url):
                    return (crossref_page([crossref]) if urlsplit(url).netloc == "api.crossref.org"
                            else page(rows=[epmc]))

                out = self.root / invalid_provider
                report = execute(self.plan(sources=["europepmc", "crossref"]), out,
                                 online=True, client=FakeClient(handler))
                candidate = report["candidates"][0]
                self.assertEqual(candidate["conflicts"], {})
                path = out / "discovery.json"
                for declared in ({}, {"title": [title, [title]]}):
                    with self.subTest(declared=declared):
                        candidate["conflicts"] = declared
                        path.write_text(json.dumps(report), encoding="utf-8")
                        rows, provenance = convert_discovery(path)
                        self.assertEqual(rows, [])
                        self.assertTrue(provenance["candidates"][0]["withheld"])
                        links = provenance["observations"]
                        self.assertTrue(all(link["unresolved_reason"] == "withheld_conflicting_candidate"
                                            for link in links))
                        self.assertTrue(any("normalization_error" in link for link in links))
                        self.assertEqual([link["observation"] for link in links], candidate["observations"])

    def test_invalid_observation_with_doi_seed_retains_original_provenance(self):
        title = "Synthetic shared title"
        doi = "10.1234/same"
        def handler(url):
            if urlsplit(url).netloc == "api.crossref.org":
                return crossref_page([{**crossref_article("same", title), "author": "invalid"}])
            return page(rows=[article("1", title, doi=doi)])
        report, _, out = self.run_discovery(
            handler, self.plan(sources=["europepmc", "crossref"], seeds=[{"doi": doi}], depth=0))
        candidate = report["candidates"][0]
        original_seed = {"payload": {"doi": doi}, "route": {"kind": "seed"}, "request_id": None}
        self.assertEqual(candidate["observations"][0], original_seed)
        self.assertEqual(candidate["conflicts"], {})
        for declared in ({}, {"title": [title, [title]]}):
            with self.subTest(declared=declared):
                candidate["conflicts"] = declared
                path = out / "discovery.json"
                path.write_text(json.dumps(report), encoding="utf-8")
                rows, provenance = convert_discovery(path)
                self.assertEqual(rows, [])
                self.assertTrue(provenance["candidates"][0]["withheld"])
                seed_link = provenance["observations"][0]
                self.assertEqual(seed_link["observation"], original_seed)
                self.assertEqual(seed_link["normalization_error"], "Unsupported or missing stable source identifier")

    def test_ordinary_incomplete_candidate_is_not_withheld(self):
        title = "Synthetic shared title"
        first = crossref_article("same", title)
        invalid = {**first, "author": "invalid"}
        calls = []
        def handler(url):
            calls.append(url)
            return crossref_page([first if len(calls) == 1 else invalid])
        report, _, out = self.run_discovery(handler, self.plan(sources=["crossref"]))
        candidate = report["candidates"][0]
        self.assertEqual(candidate["conflicts"], {})
        rows, provenance = convert_discovery(out / "discovery.json")
        self.assertFalse(provenance["candidates"][0]["withheld"])
        self.assertGreater(len(rows), 0)
        self.assertTrue(any("Invalid Crossref authors" == link.get("unresolved_reason")
                            for link in provenance["observations"]))

    def test_doi_seed_spelling_conflicts_require_complete_matching_evidence(self):
        title = "Synthetic shared title"
        doi = "10.1234/same"
        epmc_doi = "https://doi.org/10.1234/SAME"
        crossref_doi = "https://dx.doi.org/10.1234/SAME"
        def handler(url):
            if urlsplit(url).netloc == "api.crossref.org":
                return crossref_page([{**crossref_article("same", title), "DOI": crossref_doi}])
            return page(rows=[article("1", title, doi=epmc_doi)])
        report, _, out = self.run_discovery(
            handler, self.plan(sources=["europepmc", "crossref"], seeds=[{"doi": doi}], depth=0))
        original = report["candidates"][0]
        self.assertEqual(set(original["conflicts"]["doi"]), {doi, epmc_doi})
        path = out / "discovery.json"

        def check(candidate, withheld):
            report["candidates"] = [candidate]
            path.write_text(json.dumps(report), encoding="utf-8")
            rows, provenance = convert_discovery(path)
            self.assertEqual(provenance["candidates"][0]["withheld"], withheld)
            self.assertEqual(provenance["candidates"][0]["conflicts"], candidate["conflicts"])
            self.assertEqual([link["observation"] for link in provenance["observations"]],
                             candidate["observations"])
            self.assertEqual(bool(rows), not withheld)
            return provenance

        for old_title in (False, True):
            with self.subTest(old_title=old_title):
                candidate = copy.deepcopy(original)
                if old_title:
                    candidate["conflicts"]["title"] = [title, [title]]
                provenance = check(candidate, False)
                self.assertEqual(provenance["observations"][0]["observation"], original["observations"][0])
                self.assertIsNone(provenance["observations"][0]["record_index"])

        # A second Crossref spelling can also produce an uppercase DOI declaration.
        candidate = copy.deepcopy(original)
        crossref = next(obs for obs in candidate["observations"] if "DOI" in obs["payload"])
        extra = copy.deepcopy(crossref)
        extra["payload"]["DOI"] = "10.1234/same"
        candidate["observations"].append(extra)
        candidate["conflicts"]["DOI"] = [crossref_doi, doi]
        check(candidate, False)
        for declaration in ([crossref_doi, "10.1234/unobserved"],
                            [crossref_doi, doi, "10.1234/unobserved"],
                            [crossref_doi, doi, doi]):
            changed = copy.deepcopy(candidate)
            changed["conflicts"]["DOI"] = declaration
            with self.subTest(declaration=declaration):
                check(changed, True)

        for case in ("different_doi", "contradictory_fields", "invalid_provider", "invalid_seed",
                     "no_seed", "extra_declaration", "other_conflict", "candidate_doi",
                     "computed_candidate_conflict", "title_conflict", "extra_malformed", "missing_doi"):
            changed = copy.deepcopy(original)
            epmc = next(obs for obs in changed["observations"] if "source" in obs["payload"])
            if case == "different_doi":
                epmc["payload"]["doi"] = "10.1234/different"
            elif case == "contradictory_fields":
                epmc["payload"]["DOI"] = "10.1234/different"
            elif case == "invalid_provider":
                epmc["payload"]["authorList"] = "invalid"
            elif case == "invalid_seed":
                changed["observations"][0]["route"] = {"kind": "query"}
            elif case == "no_seed":
                changed["observations"].pop(0)
            elif case == "extra_declaration":
                changed["conflicts"]["doi"].append("10.1234/unobserved")
            elif case == "other_conflict":
                changed["conflicts"]["year"] = ["2020", "2021"]
            elif case == "candidate_doi":
                changed["identifiers"].append("doi:10.1234/different")
            elif case == "computed_candidate_conflict":
                changed["identifiers"].append("doi:10.1234/SAME")
            elif case == "title_conflict":
                changed["conflicts"]["title"] = [title, ["Different title"]]
            elif case == "extra_malformed":
                changed["observations"].append({"payload": {"doi": doi},
                                                "route": {"kind": "query"}, "request_id": None})
            elif case == "missing_doi":
                extra = copy.deepcopy(epmc)
                del extra["payload"]["doi"]
                changed["observations"].append(extra)
            with self.subTest(case=case):
                check(changed, True)

    def test_doi_seed_does_not_block_matching_provider_titles(self):
        title = "Synthetic shared title"
        doi = "10.1234/same"
        seed = {"payload": {"doi": doi}, "route": {"kind": "seed"}, "request_id": None}

        def handler(url):
            parts = urlsplit(url)
            if parts.netloc == "api.crossref.org":
                return crossref_page([crossref_article("same", title)])
            return page(rows=[article("1", title, doi=doi)])

        plan = self.plan(sources=["europepmc", "crossref"], seeds=[seed["payload"]], depth=0)
        report, _, out = self.run_discovery(handler, plan)
        self.assertEqual(len(report["candidates"]), 1)
        candidate = report["candidates"][0]
        self.assertEqual(candidate["observations"][0], seed)
        self.assertEqual(candidate["conflicts"], {})
        expected_records = len(candidate["observations"]) - 1
        self.assertGreaterEqual(expected_records, 2)
        path = out / "discovery.json"

        for declared in ({}, {"title": [title, [title]]}):
            with self.subTest(declared=declared):
                candidate["conflicts"] = declared
                path.write_text(json.dumps(report), encoding="utf-8")
                rows, provenance = convert_discovery(path)
                self.assertEqual(len(rows), expected_records)
                self.assertEqual(provenance["candidates"][0]["conflicts"], declared)
                seed_link = provenance["observations"][0]
                self.assertEqual(seed_link["observation"], seed)
                self.assertIsNone(seed_link["record_index"])
                self.assertEqual(seed_link["unresolved_reason"], "Unsupported or missing stable source identifier")

        for invalid_seed in (
            {**seed, "route": {"kind": "query"}},
            {**seed, "route": {"kind": "seed", "provider": "crossref"}},
            {**seed, "request_id": 0},
            {"payload": seed["payload"], "route": seed["route"]},
            {**seed, "payload": {"doi": doi, "year": 2025}},
            {**seed, "payload": {"doi": "10.1234/different"}},
        ):
            with self.subTest(invalid_seed=invalid_seed):
                candidate["observations"][0] = invalid_seed
                path.write_text(json.dumps(report), encoding="utf-8")
                rows, provenance = convert_discovery(path)
                self.assertEqual(rows, [])
                self.assertTrue(provenance["candidates"][0]["withheld"])

        candidate["observations"][0] = seed
        for observation in candidate["observations"][1:]:
            if observation["route"]["provider"] == "crossref":
                observation["payload"]["title"] = ["Different title"]
        candidate["conflicts"] = {"title": [title, ["Different title"]]}
        path.write_text(json.dumps(report), encoding="utf-8")
        rows, provenance = convert_discovery(path)
        self.assertEqual(rows, [])
        self.assertTrue(provenance["candidates"][0]["withheld"])

    def test_crossref_existing_keyword_candidate_still_expands_from_seed(self):
        plan = self.plan(sources=["crossref"], seeds=[{"doi": "10.1234/seed"}], depth=2)
        def handler(url):
            parts = urlsplit(url)
            if parts.netloc == "www.ebi.ac.uk":
                return page()
            if parts.path == "/works":
                return crossref_page([crossref_article("child")])
            doi = parts.path.rsplit("/", 1)[1]
            parent = "10.1234/seed" if doi.endswith("seed") else "10.1234/child"
            return {"status": "ok", "message": {"DOI": parent, "reference-count": 1,
                    "reference": [{"DOI": "10.1234/child" if parent.endswith("seed") else "10.1234/grandchild"}]}}
        report, fake, _ = self.run_discovery(handler, plan)
        self.assertTrue(any("/works/10.1234%2Fchild" in url for url in fake.urls))
        self.assertIn("doi:10.1234/grandchild", {row["candidate_id"] for row in report["candidates"]})

    def test_crossref_budget_cutoff_retains_partial_candidates(self):
        plan = self.plan(sources=["crossref"], records=1)
        report, fake, _ = self.run_discovery(lambda _: crossref_page(
            [crossref_article("1"), crossref_article("2")], count=5), plan)
        self.assertEqual(report["status"], "partial")
        self.assertEqual(report["counts"]["observations"], 1)
        self.assertEqual(report["counts"]["candidates"], 1)
        self.assertEqual(len(fake.urls), 1)
        self.assertEqual(report["truncations"][0]["reason"], "record_budget")


if __name__ == "__main__":
    unittest.main()
