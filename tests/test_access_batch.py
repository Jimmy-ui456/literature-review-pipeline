"""A local selection must be sealed, previewed, cancellable and independently inspectable."""
from __future__ import annotations

import csv
import hashlib
import io
import json
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
from html.parser import HTMLParser
from pathlib import Path
from threading import Event
from unittest.mock import Mock, patch

from litsearch import access_batch
from litsearch.models import Record
from litsearch.net import NetworkError
from litsearch.open_access import main
from tests.test_access_integrity import object_url, response
from tests.test_open_access import DOI, PMC, TITLE, XML, manifest


def save(folder, rows):
    folder.mkdir(exist_ok=True, parents=True)
    output = folder / "literature_records.json"
    output.write_bytes(json.dumps(rows, ensure_ascii=False).encode())
    index = dict(counts={"retained": len(rows)}, record_files_sha256={
        output.name: hashlib.sha256(output.read_bytes()).hexdigest()})
    (folder / "run_manifest.json").write_bytes(json.dumps(index).encode())


def records():
    return [Record("No identifier").to_dict(), Record(TITLE, doi=DOI, pmcid=PMC).to_dict(),
            Record("=1+1 <script>bad()</script> & others", doi="10.5555/test", pmcid="PMC222").to_dict(),
            Record("Third article to check", doi="10.5555/three", pmcid="PMC333").to_dict(),
            Record("Preprint", doi="10.5555/four", publication_types=["Preprint"]).to_dict()]


class Links(HTMLParser):
    def __init__(self):
        super().__init__()
        self.tags = []
        self.links = []

    def handle_starttag(self, tag, attrs):
        self.tags.append(tag)
        if tag == "a":
            self.links.append(dict(attrs)["href"])


class AccessBatchTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.parent = Path(tmp.name)
        self.run = self.parent / "search"
        self.screen = self.run / "screen"
        save(self.screen, records())

    def batch(self, numbers=(2, 3), **kwargs):
        return access_batch.catalog(self.run).select(numbers, **kwargs)

    def test_untrusted_screen_keeps_original_numbers_and_excludes_conflicts(self):
        catalog = access_batch.catalog(self.run)
        self.assertEqual(catalog, access_batch.catalog(self.screen))
        self.assertEqual([c.number for c in catalog.choices], [2, 3, 4])
        self.assertEqual(catalog.excluded, 2)
        for numbers in ([], [2, 2], [True], [1], [4, 5], [99999999], ["2"]):
            with self.subTest(numbers=numbers), self.assertRaises(ValueError):
                catalog.select(numbers)
        bad = records() + [dict(records()[1], title="Different title")]
        save(self.screen, bad)
        self.assertNotIn(DOI, {c.doi for c in access_batch.catalog(self.screen).choices})

    def test_suggestions_share_slots_backfill_overlap_and_keep_manual_choices(self):
        cat = access_batch.catalog(self.run)
        choices = tuple(replace(cat.choices[0], number=i, doi=f"10.1234/{i}") for i in range(1, 18))
        cat = replace(cat, choices=choices, routes=(tuple(range(1, 13)), (1, 3, 4, 13, 7, 14, 8, 15, 16)))
        self.assertEqual(cat.suggest(), (1, 2, 3, 4, 5, 13, 7, 14, 8, 15))
        self.assertEqual(cat.suggest(4, keep=(16, 17), visible=(3, 4, 5, 6)), (16, 17, 3, 4))
        self.assertEqual(cat.suggest(4, keep=(1,), visible=()), (1,))
        self.assertEqual(cat.suggest(4, visible=(1, 2, 16, 17)), (1, 2, 16, 17))
        for limit in (0, 11, True, 1.0):
            with self.assertRaises(ValueError):
                cat.suggest(limit)
        with self.assertRaises(ValueError):
            cat.suggest(1, keep=(2, 3))

    def test_reading_hints_are_limited_to_visible_candidates_and_kept_platforms(self):
        base = access_batch.catalog(self.run)
        choices = tuple(replace(base.choices[0], number=n, doi=f"10.1234/{n}",
                                manual=n == 3) for n in range(1, 18))
        cat = replace(base, choices=choices)
        original = access_batch.Choice.reading_hint
        calls = []

        def counted(choice, include_pdf=False):
            calls.append(choice.number)
            return original(choice, include_pdf)

        with patch.object(access_batch.Choice, "reading_hint", counted):
            cat.suggest(2, visible=(1, 2), prefer_open=True)
        self.assertEqual(calls, [1, 2])

        def spread_hint(choice, include_pdf=False):
            calls.append(choice.number)
            label = "PMC 编号" if choice.number in (1, 3, 17) else "Frontiers"
            return access_batch.ReadingHint(1, label)

        calls.clear()
        with patch.object(access_batch.Choice, "reading_hint", spread_hint):
            self.assertEqual(cat.suggest(4, keep=(3, 17), visible=(1, 2),
                                         history=access_batch.History(published=frozenset((17,))),
                                         spread_platforms=True), (3, 17, 2, 1))
        self.assertEqual(calls, [1, 2, 3, 17])

        calls.clear()
        with patch.object(access_batch.Choice, "reading_hint", counted):
            cat.suggest(2, visible=(1, 2))
            self.assertEqual(cat.suggest(2, keep=(3, 17), spread_platforms=True), (3, 17))
            self.assertEqual(cat.suggest(2, visible=(), prefer_open=True), ())
        self.assertEqual(calls, [])

    def test_platform_mix_shares_terms_then_balances_distinct_full_text_routes(self):
        cat = access_batch.catalog(self.run)
        choices = []
        # Two search terms each returned many PLOS articles before other platforms.
        for n, doi in enumerate(("10.1371/journal.pone.1234567", "10.1371/journal.pone.1234568",
                                 "10.3389/fcomp.2025.12345", "10.3389/fcomp.2025.12346",
                                 "10.1371/journal.pone.1234569", "10.1371/journal.pone.1234570",
                                 "10.21105/joss.01234", "10.1590/1234-567920201234",
                                 "10.18653/v1/2022.example-main.123", "10.1234/fallback"), 1):
            choices.append(replace(cat.choices[0], number=n, doi=doi, manual=n == 9, pmid="", pmcid="",
                                   open_index=False))
        full = replace(cat, choices=tuple(choices), routes=((1, 2, 3, 4), (5, 6, 7, 8, 9, 10)),
                       route_terms=("first", "second"))
        self.assertEqual(full.suggest(4, prefer_open=True, include_pdf=True), (1, 2, 5, 6))
        self.assertEqual(full.suggest(4, spread_platforms=True, include_pdf=True), (1, 3, 7, 8))
        self.assertEqual(full.suggest(4, spread_platforms=True), (1, 3, 8, 5))
        proposed = full.suggest(6, spread_platforms=True, keep=(1, 9), include_pdf=True)
        self.assertEqual(proposed[:2], (1, 9))
        self.assertEqual(len(set(proposed)), 6)
        self.assertTrue({3, 7, 8}.issubset(proposed))
        history = access_batch.History(attempted=frozenset((7,)), published=frozenset((4, 5)),
                                       missing_pdf=frozenset((4,)))
        picked = full.suggest(spread_platforms=True, history=history, visible=range(2, 11), include_pdf=True)
        self.assertEqual(set(picked), {2, 3, 6, 8, 10})
        self.assertEqual(full.suggest(spread_platforms=True, history=history, missing_pdf=True), (4,))
        fallback = replace(full, routes=())
        self.assertEqual(fallback.suggest(4, spread_platforms=True, include_pdf=True), (1, 3, 7, 8))
        self.assertEqual(fallback.suggest(3, spread_platforms=True, keep=(2,), include_pdf=True), (2, 3, 7))
        self.assertEqual(fallback.suggest(1, spread_platforms=True, keep=(3,), visible=()), (3,))
        with self.assertRaises(ValueError):
            full.suggest(2, spread_platforms=1)

    def test_platform_mix_is_local_only_and_both_pmc_hints_share_one_platform(self):
        rows = [Record(f"Item {n}", doi=doi, pmcid=f"PMC{n}" if n < 3 else "").to_dict()
                for n, doi in enumerate(("10.1234/a", "10.1234/b", "10.3389/fcomp.2025.12345"), 1)]
        save(self.screen, rows)
        cat = access_batch.catalog(self.run)
        full = replace(cat, choices=(replace(cat.choices[0], open_index=True), *cat.choices[1:]))
        self.assertEqual(full.suggest(2, spread_platforms=True), (1, 3))
        with patch.object(access_batch, "ReadingClient") as make, redirect_stdout(io.StringIO()) as out:
            args = ["--list", "--spread-platforms", "--run", str(self.run)]
            self.assertEqual(main(args), 0)
            self.assertIn("2 个平台", out.getvalue())
            self.assertIn("--numbers 1,3,2", out.getvalue())
            for bad in (args + ["--online"], args[1:] + ["--numbers", "1,2", "--online"]):
                with self.assertRaises(SystemExit), redirect_stderr(io.StringIO()):
                    main(bad)
            make.assert_not_called()

    def test_many_sources_cannot_take_every_slot_away_from_the_last_search_terms(self):
        cat = access_batch.catalog(self.run)
        choices = tuple(replace(cat.choices[0], number=n, doi=f"10.1234/{n}") for n in range(1, 25))
        routes = tuple((c.number,) for c in choices)
        terms = tuple(f"term {n // 4}" for n in range(24))
        full = replace(cat, choices=choices, routes=routes, route_terms=terms)
        for priority in (True, False):
            proposed = full.suggest(prefer_open=priority)
            self.assertEqual(len(set(proposed)), 10)
            self.assertEqual({terms[n - 1] for n in proposed}, set(terms))
            self.assertEqual(full.suggest(6, prefer_open=priority), (1, 5, 9, 13, 17, 21))
        overlap = replace(full, routes=((1,),) * 4 + routes[4:])
        self.assertEqual(len(set(overlap.suggest())), 10)

    def test_prefer_open_reserves_editorial_notices_and_non_papers_for_manual_selection(self):
        titles = ["Editorial Note: A paper", "EDITOR’S NOTE：About a study", "Comment on: Results",
                  "A book chapter", "Editorial practices in medicine", "Notes on interpreting data"]
        save(self.screen, [Record(title, doi=f"10.1234/{n}", pmcid=f"PMC{n}",
                                  publication_types=["book-chapter" if n == 4 else "journal-article"]).to_dict()
                           for n, title in enumerate(titles, 1)])
        cat = access_batch.catalog(self.run)
        self.assertEqual(cat.suggest(), (1, 2, 3, 4, 5, 6))
        self.assertEqual(cat.suggest(prefer_open=True), (5, 6))
        self.assertEqual(cat.suggest(prefer_open=True, keep=(1,)), (1, 5, 6))
        self.assertEqual(cat.select((3,)).choices[0].title, titles[2])

    def test_open_hints_are_local_and_keep_manual_choices_and_original_numbers(self):
        row = lambda number: Record(f"Study {number}", doi=f"10.1234/{number}",
                                    pmcid=f"PMC{number}" if number in (2, 3, 5) else "",
                                    publication_types=["Letter"] if number == 3 else []).to_dict()
        save(self.screen, [row(i) for i in range(1, 7)])
        path = self.screen / "run_manifest.json"
        info = json.loads(path.read_bytes())
        route = dict(status="api_reported_end", provider="europepmc", term="one")
        info["query_coverage"] = {"routes": [
            dict(route, retained=6, candidate_numbers=[1, 2, 3, 4, 5, 6]),
            dict(route, retained=2, candidate_numbers=[3, 5], open_extra=True),
            dict(route, provider="openalex", retained=1, candidate_numbers=[6])]}
        path.write_text(json.dumps(info), encoding="utf-8")
        cat = access_batch.catalog(self.run)
        self.assertEqual(cat.suggest(3, prefer_open=True), (5, 2, 6))
        self.assertEqual(cat.suggest(3, keep=(3,), visible=[1, 6, 4], prefer_open=True), (3, 6, 1))
        self.assertEqual(cat.suggest(3, visible=(3,), prefer_open=True), ())
        self.assertTrue(cat.select((3,)).choices[0].manual)
        self.assertEqual(len(cat.suggest(prefer_open=True)), 5)
        with patch.object(access_batch, "ReadingClient") as make, redirect_stdout(io.StringIO()) as out:
            self.assertEqual(main(["--run", str(self.run), "--list", "--prefer-open"]), 0)
            self.assertIn("--numbers 5,2,6,1,4", out.getvalue())
            with self.assertRaises(SystemExit):
                main(["--prefer-open", "--run", str(self.run), "--numbers", "1,2", "--online"])
            make.assert_not_called()

    def test_open_suggestions_include_only_applicable_pdf_paths(self):
        row = lambda n, doi: Record(f"Study {n}", doi=doi).to_dict()
        save(self.screen, [row(1, "10.1234/one"), row(2, "10.21105/joss.01234"),
                           row(3, "10.18653/v1/2022.example-main.123"), row(4, "10.3389/fcomp.2025.12345"),
                           row(5, "10.1590/1234-567920201234"), row(6, "10.1371/journal.pone.1234567")])
        cat = access_batch.catalog(self.run)
        self.assertEqual(cat.suggest(2, prefer_open=True), (6, 4))
        self.assertEqual(cat.suggest(5, prefer_open=True, include_pdf=True), (6, 2, 3, 4, 5))
        self.assertEqual(cat.suggest(3, include_pdf=True), cat.suggest(3))
        self.assertEqual(cat.choices[1].reading_hint(True).label, "JOSS PDF")
        self.assertEqual(replace(cat.choices[1], pmid="1234").reading_hint(True).label, "")
        self.assertEqual(replace(cat.choices[2], pmcid="PMC123").reading_hint(True).label, "PMC 编号")
        with self.assertRaises(ValueError):
            cat.suggest(2, prefer_open=True, include_pdf=1)
        with patch.object(access_batch, "ReadingClient") as make, redirect_stdout(io.StringIO()) as out:
            args = ["--list", "--prefer-open", "--with-pdf", "--run", str(self.run)]
            self.assertEqual(main(args), 0)
            show = out.getvalue()
            self.assertIn("--numbers 6,2,3,4,5,1 --with-pdf", show)
            self.assertIn("JOSS PDF", show)
            self.assertIn("ACL Anthology PDF", show)
            with self.assertRaises(SystemExit):
                main([*args, "--online"])
            make.assert_not_called()

    def test_candidate_sources_are_local_distinct_and_separate_from_file_results(self):
        path = self.screen / "run_manifest.json"
        manifest = json.loads(path.read_bytes())
        row = dict(status="budget_truncated", retained=1, candidate_numbers=[2])
        manifest["query_coverage"] = {"routes": [
            dict(row, provider="crossref"), dict(row, provider="doaj", status="failed"),
            dict(row, provider="europepmc"), dict(row, provider="europepmc", open_extra=True),
            dict(row, provider="openaire"), dict(row, provider="openalex", candidate_numbers=[3]),
            dict(row, provider="doaj", status="partial", candidate_numbers=[3],
                 validated_prefix=1, checked=20, recovery="retry_failed"),
            dict(row, provider="doaj", status="partial", candidate_numbers=[4],
                 validated_prefix=False, checked=20, recovery="retry_failed"),
            dict(row, provider=["bad"]),
            dict(row, provider="bad\nhttps://example.org/")]}
        path.write_bytes(json.dumps(manifest).encode())
        with patch("litsearch.access_batch.ReadingClient") as client, redirect_stdout(io.StringIO()) as out:
            choices = {c.number: c for c in access_batch.catalog(self.run).choices}
            self.assertEqual(choices[2].origins, ("Europe PMC", "Crossref", "OpenAIRE Graph"))
            self.assertEqual(choices[3].origins, ("OpenAlex", "DOAJ"))
            self.assertEqual(choices[4].origins, ())
            self.assertTrue(choices[2].open_index)
            self.assertEqual(main(["--run", str(self.run), "--list"]), 0)
            client.assert_not_called()
        self.assertIn("题录来源  Europe PMC、Crossref、OpenAIRE Graph", out.getvalue())
        self.assertNotIn("example.org", out.getvalue())
        self.assertNotIn("已取得全文", out.getvalue())

    def test_untrusted_rankings_never_include_unsafe_numbers_or_create_requests(self):
        path = self.screen / "run_manifest.json"
        info = json.loads(path.read_bytes())
        good = dict(status="api_reported_end", candidate_numbers=[5, 1, 4, 3, 2], retained=5)
        info["query_coverage"] = {"routes": [None, dict(good, status="failed"), good,
            dict(good, candidate_numbers=[4, 3, 3, 1, 2]), dict(good, candidate_numbers=[5, True, 4, 3, 2]),
            dict(good, retained=False), dict(good, candidate_numbers=[6, 4, 3, 2, 1])]}
        path.write_bytes(json.dumps(info).encode())
        cat = access_batch.catalog(self.run)
        self.assertEqual(cat.suggest(), (4, 3, 2))
        self.assertEqual(len(cat.routes), 1)
        with patch("litsearch.open_access.ReadingClient") as one, patch.object(access_batch, "ReadingClient") as many:
            with redirect_stdout(io.StringIO()) as out:
                self.assertEqual(main(["--run", str(self.run), "--list"]), 0)
                self.assertIn("--numbers 4,3,2", out.getvalue())
                self.assertNotIn("10.5555/four", out.getvalue())
                self.assertEqual(main(["--run", str(self.run), "--numbers", "2,3"]), 0)
            for args in (["--list", "--online"], ["--number", "2", "--online"],
                         ["--number", "2", "--online", "--out-dir", str(self.run / "new")]):
                with self.assertRaises(SystemExit):
                    main(["--run", str(self.run), *args])
            one.assert_not_called()
            many.assert_not_called()
        self.assertFalse((self.run / "new").exists())

    def test_single_choice_obeys_same_repeated_doi_and_manifest_checks_as_batch(self):
        save(self.screen, records() + [dict(records()[1], title="Another version")])
        with self.assertRaises(ValueError):
            access_batch.selected_record(self.screen, 2)
        self.assertEqual(access_batch.selected_record(self.run, 4).doi, "10.5555/three")
        (self.screen / "literature_records.json").write_bytes(b"[]")
        with self.assertRaises(ValueError):
            access_batch.selected_record(self.run, 4)

    def test_redirected_or_obstructed_output_parent_prevents_any_network_request(self):
        from litsearch.open_access import retrieve
        rec = Record(TITLE, doi=DOI, pmcid=PMC)
        client = Mock()
        parent = self.parent / "redirect"
        with patch("litsearch.discovery_bridge._redirected", side_effect=lambda p: p == parent):
            with self.assertRaises(ValueError):
                retrieve(rec, client, parent / "child" / "new")
        parent.write_text("occupied", encoding="utf-8")
        with self.assertRaises((ValueError, OSError)):
            retrieve(rec, client, parent / "new")
        self.assertFalse(client.mock_calls)

    def test_pdf_only_routes_need_consent_before_preview_or_fetch(self):
        for route in ("publisher", "scielo"):
            with self.subTest(route=route):
                with self.assertRaisesRegex(ValueError, "PDF"):
                    self.batch(provider=route)
                errors = io.StringIO()
                with patch("litsearch.open_access.ReadingClient") as client, redirect_stderr(errors):
                    with self.assertRaises(SystemExit) as error:
                        main(["--doi", DOI, "--title", TITLE, "--via", route, "--online",
                              "--out-dir", str(self.parent / "output")])
                    self.assertEqual(error.exception.code, 2)
                    self.assertIn("--with-pdf", errors.getvalue().splitlines()[-1])
                    client.assert_not_called()
                self.assertFalse((self.parent / "output").exists())

    def test_offline_preview_is_bounded_without_opening_a_network_client(self):
        plan = self.batch(include_pdf=True)
        text = plan.preview()
        self.assertIn("24", text)
        self.assertIn("PDF", text)
        self.assertIn(DOI, text)
        self.assertIn(PMC, text)
        self.assertIn("pmc-oa-opendata.s3.amazonaws.com", text)
        self.assertNotIn("bad()", text)
        before = set(self.parent.iterdir())
        with patch("litsearch.access_batch.ReadingClient") as make:
            with self.assertRaises(ValueError):
                access_batch.run(plan, self.parent)
            with self.assertRaises(ValueError):
                access_batch.run(plan, self.parent, online=1)
            with redirect_stdout(io.StringIO()) as stream:
                self.assertEqual(main(["--run", str(self.run), "--numbers", "2,3", "--out-dir",
                                       str(self.parent / "output"), "--with-pdf"]), 0)
            self.assertIn("24", stream.getvalue())
            self.assertIn("未联网", stream.getvalue())
            make.assert_not_called()
        self.assertEqual(set(self.parent.iterdir()), before)

    def test_forged_selections_changed_rows_or_redirected_paths_are_never_sent(self):
        selection = self.batch()
        with patch("litsearch.access_batch.ReadingClient") as make:
            choice = replace(selection.choices[0], doi="10.5555/forged")
            for plan in (replace(selection, choices=(choice,)), replace(selection, source_sha256="other"),
                         replace(selection, include_pdf="yes")):
                with self.assertRaises(ValueError):
                    access_batch.run(plan, self.parent, online=True)
            with self.assertRaises(ValueError):
                access_batch.run(selection, self.screen, online=True)
            with patch("litsearch.access_batch._redirected", return_value=True):
                with self.assertRaises(ValueError):
                    access_batch.run(selection, self.parent, online=True)
            rows = records()
            rows[1]["pmcid"] = "PMC999"
            save(self.screen, rows)
            with self.assertRaises(ValueError):
                access_batch.run(selection, self.parent, online=True)
            (self.screen / "literature_records.json").write_bytes(b"[]")
            with self.assertRaises(ValueError):
                self.batch()
            make.assert_not_called()

    def test_per_item_failures_and_html_and_workbook_output_are_safe(self):
        before = {p.name: p.read_bytes() for p in self.screen.iterdir()}
        client = Mock()
        client.get_json.side_effect = [dict(manifest(), xml_url=object_url("xml", XML)),
                                       NetworkError("private: token=secret", status=403)]
        client.request.return_value = response(XML)
        with patch("litsearch.access_batch.ReadingClient", return_value=client):
            result = access_batch.run(self.batch(), self.parent, online=True)
        self.assertEqual((result.checked, result.total), (1, 2))
        self.assertEqual({p.name: p.read_bytes() for p in self.screen.iterdir()}, before)
        d = result.directory
        report = result.report.read_text(encoding="utf-8")
        parser = Links()
        parser.feed(report)
        self.assertNotIn("script", parser.tags)
        self.assertNotIn("private:", report)
        self.assertIn("article.xml", report)
        self.assertIn("reading.txt", report)
        self.assertIn("拒绝", report)
        self.assertIn("人工", report)
        self.assertNotIn("article.pdf", report)
        self.assertIn("https://pmc.ncbi.nlm.nih.gov/articles/PMC222/", parser.links)
        for link in parser.links:
            if link == "https://pmc.ncbi.nlm.nih.gov/articles/PMC222/":
                continue
            if not link.startswith(("https://doi.org/", "#")):
                self.assertTrue((d / link).is_file(), link)
                self.assertTrue((d / link).resolve().is_relative_to(d))
        with (d / "access.csv").open("r", encoding="utf-8-sig", newline="") as f:
            entries = list(csv.DictReader(f))
        self.assertEqual(len(entries), 2)
        self.assertFalse(entries[1]["题名"].startswith("="))
        summary = json.loads((d / "summary.json").read_bytes())
        self.assertEqual(summary["counts"]["matched"], 1)
        self.assertEqual(summary["counts"]["pdf"], 0)
        self.assertEqual(summary["counts"]["selected"], 2)
        self.assertEqual([r["number"] for r in summary["items"]], [2, 3])
        self.assertNotIn(str(self.parent), json.dumps(summary))
        for row in summary["items"]:
            self.assertEqual(hashlib.sha256((d / row["receipt"]).read_bytes()).hexdigest(), row["receipt_sha256"])

    def test_paused_fallback_does_not_hide_an_unconfirmed_license(self):
        from litsearch.access_report import _card, _manual_links, _outcome, _table

        denied = {"platform": "Crossref", "stage": "publication_check",
                  "status": "unconfirmed", "reason": "license_unconfirmed"}
        paused = {"platform": "OpenAlex", "stage": "identifier",
                  "status": "unconfirmed", "reason": "provider_paused"}
        row = dict(number=1, title="Paper", year="2020", doi="10.1000/abc", files=[],
                   status="unavailable", receipt="paper-0001/access.json", reason="provider_paused",
                   attempts=[denied, denied, paused], pdf={"status": "unavailable"})
        note = _table(row)["说明"]
        self.assertIn(note, _card(row).split("<details>")[0])
        self.assertEqual(note.count("开放许可"), 1)
        self.assertIn("暂停", note)
        self.assertNotIn("开放许可", _outcome({**row, "attempts": [paused]})[1])
        self.assertNotIn("开放许可", _outcome({**row, "attempts": [dict(denied, stage="author_license")]})[1])
        self.assertNotIn("暂停", _outcome({**row, "reason": "license_unconfirmed"})[1])
        self.assertNotIn("开放许可", _outcome({**row, "status": "matched_pending_review",
                                            "pdf": {"status": "not_requested"}})[1])
        self.assertEqual(_manual_links(dict(pmcid="PMC5", pmid="12", reason="author_conflict")), [])

    def test_report_names_separate_providers_only_for_available_publication_files(self):
        from litsearch.access_report import _card, _table

        row = {"number": 3, "doi": "10.1234/test", "title": "Article", "year": 2025,
               "status": "matched_pending_review", "platform": "PMC Open Data",
               "files": ["article.xml", "article.pdf"],
               "pdf": {"platform": "Frontiers", "status": "matched_pending_review"}}
        self.assertEqual(_table(row)["出版版 XML 来源"], "PMC Open Data")
        self.assertEqual(_table(row)["出版版 PDF 来源"], "Frontiers")
        self.assertIn("XML 来自 PMC Open Data，PDF 来自 Frontiers", _card(row))
        self.assertNotIn("<script>", _card(dict(row, pdf=dict(row["pdf"], platform="<script>"))))
        alone = dict(row, files=["article.pdf"], platform="Frontiers")
        self.assertEqual(_table(alone)["出版版 XML 来源"], "")
        self.assertNotIn("XML 来自", _card(alone))
        for other in (dict(row, files=["article.xml", "archive.pdf"]),
                      dict(row, pdf=dict(row["pdf"], status="unavailable"))):
            self.assertEqual(_table(other)["出版版 PDF 来源"], "")
            self.assertNotIn("PDF 来自 Frontiers", _card(other))

    def test_platform_formats_require_matching_file_stage_and_final_provider(self):
        from litsearch.access_report import _platform_table, platform_results

        def step(host, stage):
            return {"platform": host, "stage": stage, "status": "matched"}

        one = {"number": 9, "status": "matched_pending_review", "files": ["article.xml", "article.pdf"],
               "platform": "PMC Open Data", "pdf": {"status": "matched_pending_review", "platform": "PLOS"},
               "attempts": [step("PMC Open Data", "article"), step("PLOS ONE", "publication_page"),
                            step("PLOS", "publisher_pdf"), step("PLOS", "publisher_pdf"),
                            step("Discarded", "article"), step("Discarded", "pdf")]}
        two = {"number": 2, "status": "matched_pending_review", "files": ["article.xml", "article.pdf"],
               "platform": "PLOS ONE", "pdf": {"status": "matched_pending_review", "platform": "PLOS ONE"},
               "attempts": [step("PLOS ONE", "article"), step("PLOS ONE", "publisher_pdf")]}
        three = dict(two, number=3, files=["article.xml"])
        four = dict(two, number=4, status="unavailable")
        five = dict(two, number=5, pdf={"status": "unavailable", "platform": "PLOS ONE"})
        parts = platform_results([one, two, three, four, five])
        by_host = {r["platform"]: r for r in parts}
        self.assertEqual(set(by_host), {"PLOS", "PMC Open Data", "Discarded"})
        self.assertEqual(by_host["PLOS"]["published"], [9, 2, 3, 5])
        self.assertEqual(by_host["PLOS"]["pdf"], [9, 2])
        self.assertEqual(by_host["PLOS"]["xml"], [2, 3, 5])
        self.assertEqual(by_host["PLOS"]["unconfirmed"], [4])
        self.assertEqual(by_host["PMC Open Data"]["xml"], [9])
        self.assertEqual(by_host["PMC Open Data"]["pdf"], [])
        self.assertEqual(by_host["Discarded"]["published"], [])
        self.assertEqual(by_host["Discarded"]["unconfirmed"], [9])
        html = _platform_table(parts)
        self.assertIn("<th>PDF</th>", html)
        self.assertIn("<th>XML</th>", html)
        self.assertIn("去重", html)
        self.assertIn("PLOS ONE", html)

    def test_platforms_do_not_count_metadata_redirects_or_two_formats_twice(self):
        from litsearch.access_report import _manual_links, _platform_table, platform_results

        def event(platform, stage, ok=True):
            return dict(platform=platform, stage=stage, status="matched" if ok else "unconfirmed")

        a = {"number": 5, "status": "matched_pending_review", "files": ["article.pdf", "article.xml"],
             "attempts": [event("PMC", "manifest"), event("PMC", "article"), event("PMC", "pdf"),
                          event("Index", "identifier")]}
        b = {"number": 6, "status": "unavailable", "files": ["archive.xml", "archive.pdf"],
             "attempts": [event("PMC", "manifest"), event("PMC", "article", False),
                          event("Archive", "archive_metadata"), event("Archive", "archive_xml"),
                          event("Archive", "archive_pdf"), event("<script>", "article", False)]}
        rows = platform_results([a, b, {"number": 7, "status": "not_started"}])
        parts = {r["platform"]: r for r in rows}
        self.assertEqual(parts["PMC"]["published"], [5])
        self.assertEqual(parts["PMC"]["information"], [6])
        self.assertEqual(parts["PMC"]["issues"], [6])
        self.assertEqual(parts["Archive"]["alternate"], [6])
        self.assertEqual(parts["Index"]["information"], [5])
        self.assertEqual(parts["<script>"]["unconfirmed"], [6])
        html = _platform_table(rows)
        self.assertIn('href="#n5"', html)
        self.assertNotIn("<script>", html)
        self.assertNotIn("#n7", html)
        self.assertEqual(_manual_links(dict(pmcid='PMC5/?id=bad', pmid='1"')), [])
        self.assertEqual(_manual_links(dict(pmcid="PMC5", pmid="12", reason="identifier_conflict")), [])
        self.assertEqual([k for k, v in _manual_links(dict(pmcid="PMC5", pmid="12"))],
                         ["PMC", "PubMed", "Europe PMC"])

    def test_stop_after_item_notice_leaves_entire_queue_unattempted(self):
        stop = Event()
        with patch("litsearch.access_batch.ReadingClient") as make:
            result = access_batch.run(self.batch(), self.parent, online=True, cancelled=stop,
                                      progress=lambda _: stop.set())
        make.return_value.get_json.assert_not_called()
        make.return_value.request.assert_not_called()
        summary = json.loads((result.directory / "summary.json").read_bytes())
        self.assertEqual(summary["counts"]["not_started"], 2)
        self.assertEqual(summary["counts"]["requests"], 0)
        self.assertIn("2 篇未开始", result.message)

    def test_cancelled_records_are_visible_and_never_fetched(self):
        stop = Event()

        def receive(*args, **kwargs):
            stop.set()
            return response(XML)

        client = Mock()
        client.get_json.return_value = dict(manifest(), xml_url=object_url("xml", XML))
        client.request.side_effect = receive
        with patch("litsearch.access_batch.ReadingClient", return_value=client):
            result = access_batch.run(self.batch((2, 3, 4)), self.parent, online=True, cancelled=stop)
        self.assertEqual(client.get_json.call_count, 1)
        summary = json.loads((result.directory / "summary.json").read_bytes())
        self.assertEqual(summary["counts"]["not_started"], 2)
        self.assertIn("停止", result.message)
        self.assertEqual([i["number"] for i in summary["items"] if not i.get("receipt")], [3, 4])

    def test_cli_number_list_executes_only_with_consent_and_never_overwrites(self):
        out = self.parent / "new"
        client = Mock()
        client.get_json.return_value = dict(manifest(), xml_url=object_url("xml", XML))
        client.request.return_value = response(XML)
        args = ["--run", str(self.screen), "--out-dir", str(out), "--numbers", "2", "--online"]
        with patch("litsearch.access_batch.ReadingClient", return_value=client), redirect_stdout(io.StringIO()):
            self.assertEqual(main(args), 0)
            self.assertTrue((out / "index.html").is_file())
            with self.assertRaises(SystemExit) as caught:
                main(args)
            self.assertEqual(caught.exception.code, 2)
        self.assertEqual(client.get_json.call_count, 1)
