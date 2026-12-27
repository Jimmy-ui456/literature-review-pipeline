"""Synthetic regression tests for JATS prose passage iteration."""

import contextlib
import hashlib
import io
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from xml.etree import ElementTree as ET

from litsearch.document_source import _jats_body
from litsearch import jats_passages
from litsearch.jats_passages import iter_jats_passages, locate, main


def passages(xml: str):
    return list(iter_jats_passages(ET.fromstring(xml)))


class JatsPassagesTests(unittest.TestCase):
    def test_local_readers_do_not_require_a_search_profile(self):
        # Use a fresh interpreter so prior discovery tests cannot hide import-time reads.
        probe = """
from unittest.mock import patch
with patch("litsearch.topics.load_topic", side_effect=FileNotFoundError):
    import litsearch.jats_passages
    import litsearch.access_history
"""
        result = subprocess.run([sys.executable, "-B", "-c", probe], cwd=Path(__file__).resolve().parents[1],
                                capture_output=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_same_type_sibling_indices_and_paragraph_ids(self):
        result = passages(
            """<body><sec id='s1'><p id='p1'>First.</p><p>Second.</p>
            <sec><p>Nested.</p></sec></sec></body>"""
        )
        self.assertEqual(
            [(p.xml_path, p.part, p.id, p.text) for p in result],
            [
                ("body/sec[1]/p[1]", 1, "p1", "First."),
                ("body/sec[1]/p[2]", 1, None, "Second."),
                ("body/sec[1]/sec[1]/p[1]", 1, None, "Nested."),
            ],
        )

    def test_list_items_quote_and_box_prose_inside_and_outside_paragraphs(self):
        result = passages(
            """<body>
            <p id='outer'>Before <list><list-item><p>List inside outer.</p>
            <p>Second list paragraph.</p></list-item></list> after.</p>
            <list><list-item><p>List outside.</p></list-item></list>
            <disp-quote><p>Quoted.</p></disp-quote>
            <boxed-text><p>Boxed.</p></boxed-text>
            </body>"""
        )
        self.assertEqual(
            [(p.xml_path, p.part, p.id, p.text) for p in result],
            [
                ("body/p[1]", 1, "outer", "Before"),
                ("body/p[1]/list[1]/list-item[1]/p[1]", 1, None, "List inside outer."),
                ("body/p[1]/list[1]/list-item[1]/p[2]", 1, None, "Second list paragraph."),
                ("body/p[1]", 2, "outer", "after."),
                ("body/list[1]/list-item[1]/p[1]", 1, None, "List outside."),
                ("body/disp-quote[1]/p[1]", 1, None, "Quoted."),
                ("body/boxed-text[1]/p[1]", 1, None, "Boxed."),
            ],
        )

    def test_block_tail_text_is_kept_and_excluded_content_is_skipped(self):
        result = passages(
            """<body><p>Start.<table-wrap><caption><p>Table caption.</p></caption>
            <table><tr><td>Cell prose-like text.</td></tr></table></table-wrap>
            table tail <fig><caption><p>Figure caption.</p></caption></fig> figure tail
            <fn><p>Note text.</p></fn> note tail <app><p>Appendix text.</p></app>
            appendix tail End.</p></body>"""
        )
        self.assertEqual(
            [(p.xml_path, p.part, p.text) for p in result],
            [
                ("body/p[1]", 1, "Start."),
                ("body/p[1]", 2, "table tail"),
                ("body/p[1]", 3, "figure tail"),
                ("body/p[1]", 4, "note tail"),
                ("body/p[1]", 5, "appendix tail End."),
            ],
        )

    def test_section_exclusions_and_inline_markup_text(self):
        result = passages(
            """<body><sec><p>Keep <italic>inner</italic><sup>2</sup>
            <xref ref-type='bibr' rid='r1'>[12]</xref> <bold>3a</bold>.</p></sec>
            <sec sec-type='supplementary-material'><p>Supplement.</p></sec>
            <sec sec-type='appendix'><p>Appendix.</p></sec>
            <sec sec-type='references'><p>References.</p></sec>
            <sec sec-type='acknowledgments'><p>Acknowledgments.</p></sec>
            </body>"""
        )
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0].xml_path, "body/sec[1]/p[1]")
        self.assertEqual(result[0].text, "Keep inner2 [12] 3a.")

    def test_non_body_root_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "Expected a JATS body"):
            list(iter_jats_passages(ET.fromstring("<article/>")))


DOI = "10.1234/reading"


def article(body, *, doi=DOI, extra=""):
    return (f'<article article-type="research-article"><front><article-meta>'
            f'<article-id pub-id-type="doi">{doi}</article-id>'
            '<title-group><article-title>Machine learning validation</article-title></title-group>'
            f'{extra}</article-meta></front><body>{body}</body></article>').encode("utf-8")


class LocationTests(unittest.TestCase):
    def test_context_terms_track_visible_body_words_and_report_hidden_hits(self):
        raw = article('<sec><title>Intro</title><p>' + 'ß ' * 350 +
                      'Read <italic>Straße</italic> 0.938 <xref ref-type="bibr" rid="r1">42</xref> tail. ' +
                      'u' * 620 + ' late 42</p><p>Another condition.</p></sec>')
        args = dict(source_sha256=hashlib.sha256(raw).hexdigest(), source_anchor="body/sec[1]/p[2]",
                    reference_positions=True)
        words = ["late", "42", "0.9", " READ   STRASSE ", "Another", "尾", "tail"]
        result = locate(raw, DOI, [], context_terms=words, **args)
        row, = result["locations"]
        self.assertEqual((result["matches"], result["science_approval"]), (1, "none"))
        self.assertEqual(result["context_terms"], ["late", "42", "0.9", "READ STRASSE", "Another", "尾", "tail"])
        self.assertEqual(row["terms"], ["late", "42", "0.9", "READ STRASSE", "tail"])
        self.assertTrue(row["focus_matched"])
        self.assertEqual(row["term_columns"][:2], [None, None])
        self.assertIn("〔引用 42〕", row["preview"])
        for col, literal in zip(row["term_columns"][2:], ["0.9", "Read Straße", "tail"], strict=True):
            self.assertEqual(row["preview"][col - 1:col - 1 + len(literal)], literal)
        self.assertEqual(row["references"], locate(raw, DOI, [], near_text="Read", **args)["locations"][0]["references"])
        self.assertIn("0.938", row["preview"])

    def test_context_columns_exclude_a_partial_word_at_the_preview_boundary(self):
        raw = article('<p>start <xref ref-type="bibr" rid="a">34</xref> 34 ' + 'x' * 530 + ' MatchTargetAfter</p>')
        args = dict(source_sha256=hashlib.sha256(raw).hexdigest(), xml_path="body/p[1]")
        row, = locate(raw, DOI, [], context_terms=["MatchTargetAfter", "start", "34"], **args)["locations"]
        self.assertTrue(row["preview"].endswith("…"))
        self.assertIn(" Match", row["preview"])
        self.assertNotIn("MatchTargetAfter", row["preview"])
        self.assertIsNone(row["term_columns"][0])
        self.assertEqual(row["term_columns"][1], 1)
        number = row["preview"].rindex("34") + 1
        self.assertEqual(row["term_columns"][2], number)

    def test_context_terms_preserve_unmatched_parts_and_do_not_search_across_markers(self):
        raw = article('<p>AB<sup>1</sup>CD<table-wrap><caption>inside</caption></table-wrap>题目🙂 Aß</p>'
                      '<p>No hit.</p>')
        args = dict(source_sha256=hashlib.sha256(raw).hexdigest(), xml_paths=["body/p[2]", "body/p[1]", "body/p[8]"],
                    context_terms=["ABCD", "inside", "1", "🙂", "SS"], limit=1)
        initial = jats_passages.locate_batch(raw, DOI, **args)
        self.assertEqual(initial["context_terms"], args["context_terms"])
        other, split, absent = initial["results"]
        self.assertEqual((other["matches"], split["matches"], split["more"]), (1, 2, True))
        self.assertEqual(absent["status"], "no_matching_passages")
        for group in (other, split):
            row, = group["locations"]
            self.assertEqual((row["focus_matched"], row["terms"], row["term_columns"]), (False, [], []))
        second = jats_passages.locate_batch(raw, DOI, offset=1, **args)["results"][1]["locations"][0]
        self.assertEqual((second["part"], second["terms"], second["term_columns"]),
                         (2, ["🙂", "SS"], [3, 6]))

    def test_context_terms_reject_ambiguous_unbound_or_oversized_inputs(self):
        raw = article("<p>value</p>")
        args = dict(source_sha256=hashlib.sha256(raw).hexdigest(), xml_path="body/p[1]")
        for invalid in ("ab", [], ["one"], ["x", " "], ["Xy", " xy "], ["Straße", "STRASSE"],
                        ["A", "b" * 201], ["a", 1], [str(i) for i in range(17)]):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                locate(raw, DOI, [], context_terms=invalid, **args)
        for options in ({}, {**args, "near_text": "value"}, {**args, "source_sha256": "a" * 64}):
            with self.assertRaises(ValueError):
                locate(raw, DOI, [], context_terms=["value", "other"], **options)
        with self.assertRaises(ValueError):
            jats_passages.locate_batch(raw, DOI, source_sha256=args["source_sha256"],
                                       source_anchors=["body/p[1]", "body/p[2]"],
                                       near_text="value", context_terms=["value", "other"])

    def test_context_cli_reads_once_and_keeps_explicit_locations(self):
        raw = article("<p>First.</p><p>Second.</p>")
        args = ["input.xml", "--doi", DOI, "--source-sha256", hashlib.sha256(raw).hexdigest()]
        anchors = ["--batch-source-anchors", "body/p[2]", "body/p[1]"]
        terms = ["--context-terms", "First", "Other"]
        with patch.object(jats_passages, "_read", return_value=raw) as read:
            for mode in (["--find", "First"], ["--table-mentions"], [*anchors, "--near-text", "First"],
                         [*anchors, *terms]):
                with self.subTest(mode=mode), contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                    main(args + mode + terms)
            read.assert_not_called()
            with contextlib.redirect_stdout(io.StringIO()) as out:
                self.assertEqual(main(args + anchors + terms), 0)
            read.assert_called_once()
            self.assertEqual(len(out.getvalue().splitlines()), 1)
            groups = json.loads(out.getvalue())["results"]
            self.assertEqual([g["locations"][0]["term_columns"] for g in groups], [[], [1]])

    def test_near_text_moves_only_the_bound_preview_and_recomputes_columns(self):
        raw = article('<sec><title>Title</title><p id="chosen">' + "ß " * 400
                      + 'Test <italic>score</italic> 0.93 <xref ref-type="bibr" rid="r1">1</xref>.</p>'
                      + '<p id="other">Test score 0.93 in another condition.</p></sec>')
        args = dict(source_sha256=hashlib.sha256(raw).hexdigest(), source_anchor="body/sec[1]/p[2]",
                    reference_positions=True)
        default = locate(raw, DOI, [], **args)
        self.assertNotIn("0.93", default["locations"][0]["preview"])
        focused = locate(raw, DOI, [], near_text=" TEST  score 0.93 ", **args)
        row, = focused["locations"]
        self.assertEqual((focused["matches"], focused["science_approval"]), (1, "none"))
        self.assertEqual((row["id"], row["part"], row["terms"]), ("chosen", 1, ["TEST score 0.93"]))
        self.assertTrue(row["focus_matched"])
        self.assertIn("Test score 0.93", row["preview"])
        self.assertNotIn("another", row["preview"])
        self.assertEqual(row, {**locate(raw, DOI, ["TEST score 0.93"], reference_positions=True)["locations"][0],
                               "focus_matched": True})
        miss = locate(raw, DOI, [], near_text="another condition", **args)
        self.assertIs(miss["locations"][0].pop("focus_matched"), False)
        self.assertEqual(miss, default)

    def test_bound_focus_does_not_filter_split_parts_or_search_hidden_text(self):
        raw = article('<p>Start<table-wrap><caption>focus</caption></table-wrap>focus after</p>'
                      '<p>fo<xref ref-type="bibr" rid="r2">cus</xref>cus</p>')
        args = dict(source_sha256=hashlib.sha256(raw).hexdigest(), limit=1, near_text="focus",
                    xml_paths=["body/p[2]", "body/p[1]", "body/p[9]"])
        result = jats_passages.locate_batch(raw, DOI, **args)
        other, first, missing = result["results"]
        self.assertFalse(other["locations"][0]["focus_matched"])
        self.assertFalse(first["locations"][0]["focus_matched"])
        self.assertTrue(first["more"])
        self.assertEqual(first["matches"], 2)
        self.assertEqual((missing["status"], missing["locations"]), ("no_matching_passages", []))
        after = jats_passages.locate_batch(raw, DOI, offset=1, **args)["results"][1]
        self.assertEqual(after["locations"][0]["part"], 2)
        self.assertTrue(after["locations"][0]["focus_matched"])
        self.assertEqual(after["locations"][0]["terms"], ["focus"])

    def test_preview_focus_requires_a_valid_position_and_same_file(self):
        raw = article("<p>measurement</p>")
        h = hashlib.sha256(raw).hexdigest()
        for term in ("", " \n", "x" * 201, 0):
            with self.subTest(term=term), self.assertRaises(ValueError):
                locate(raw, DOI, [], xml_path="body/p[1]", source_sha256=h, near_text=term)
        for params in ({}, {"table_mentions": True, "source_sha256": h},
                       {"xml_path": "body/p[1]", "source_sha256": "0" * 64}):
            with self.subTest(params=params), self.assertRaises(ValueError):
                locate(raw, DOI, [], near_text="measurement", **params)
        with self.assertRaises(ValueError):
            locate(raw, DOI, ["measurement"], near_text="measurement")

    def test_focus_cli_keeps_find_abbreviation_and_rejects_ambiguous_modes_before_io(self):
        raw = article("<p>First.</p><p>Second.</p>")
        args = ["input.xml", "--doi", DOI]
        bound = ["--source-sha256", hashlib.sha256(raw).hexdigest()]
        with patch.object(jats_passages, "_read", return_value=raw) as read:
            for mode in (["--find", "First"], ["--table-mentions", *bound],
                         ["--xml-path", "body/p[1]", *bound, "--near-text", "other"]):
                with self.subTest(mode=mode), contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                    main(args + mode + ["--near-text", "First"])
            read.assert_not_called()
            with contextlib.redirect_stdout(io.StringIO()) as out:
                self.assertEqual(main(args + ["--f", "First"]), 0)
            self.assertEqual(json.loads(out.getvalue())["matches"], 1)
            read.reset_mock()
            with contextlib.redirect_stdout(io.StringIO()) as out:
                self.assertEqual(main(args + bound + ["--batch-source-anchors", "body/p[2]", "body/p[1]",
                                                      "--near-text", "Second"]), 0)
            self.assertEqual(read.call_count, 1)
            groups = json.loads(out.getvalue())["results"]
            self.assertEqual([g["locations"][0]["focus_matched"] for g in groups], [True, False])

    def setUp(self):
        offline = patch("socket.socket.connect", side_effect=AssertionError("unexpected network"))
        offline.start()
        self.addCleanup(offline.stop)

    def test_unique_snippet_lines_require_the_article_text_not_just_a_lucky_hit(self):
        raw = article('<sec><p>Overview.</p><list><list-item><p id="r1">'
                      'Fed<bold>Avg</bold> improved by 30%.</p>'
                      '</list-item></list><p>Limitations.</p></sec>')
        reading = b"Overview.\r\n\r\nFedAvg improved by 30%.\r\n\r\nLimitations.\r\n"
        found = locate(raw, DOI, ["fedavg improved", "30%"], reading=reading)
        self.assertEqual(found["source_sha256"], hashlib.sha256(raw).hexdigest())
        self.assertEqual(found["matches"], 1)
        self.assertEqual(found["science_approval"], "none")
        row = found["locations"][0]
        self.assertEqual((row["reading_line"], row["id"], row["part"]), (3, "r1", 1))
        self.assertEqual(row["terms"], ["fedavg improved", "30%"])
        self.assertEqual(row["xml_path"], "body/sec[1]/list[1]/list-item[1]/p[1]")
        self.assertEqual(ET.fromstring(raw).find(row["xml_path"]).get("id"), "r1")
        wrong = locate(raw, DOI, ["30%"], reading=reading.replace(b"Overview.", b"Unrelated."))
        self.assertIsNone(wrong["locations"][0]["reading_line"])
        self.assertEqual(wrong["reading_status"], "different_text")
        self.assertEqual(wrong["locations"][0]["xml_path"], row["xml_path"])

    def test_repeated_text_keeps_two_paths_and_no_guessed_line(self):
        raw = article("<p>Same result.</p><p>Same result.</p>")
        found = locate(raw, DOI, ["same"], reading=b"Same result.\n\nSame result.")
        self.assertEqual(found["matches"], 2)
        self.assertEqual([r["reading_line"] for r in found["locations"]], [None, None])
        self.assertEqual([r["xml_path"] for r in found["locations"]], ["body/p[1]", "body/p[2]"])
        final = locate(raw, DOI, ["same"], offset=1, limit=1)
        self.assertEqual(final["matches"], 2)
        self.assertEqual([r["xml_path"] for r in final["locations"]], ["body/p[2]"])

    def test_remote_numbering_differs_from_xml_path_and_replay_binds_the_same_file(self):
        raw = article('<sec><title>Data</title><p>One.</p>'
                      '<p id="two">Result <italic>A.</italic></p><p>Different.</p></sec>')
        remote = _jats_body(raw, DOI)["blocks"][2]
        self.assertEqual(remote["anchor"], "body/sec[1]/p[3]")
        self.assertNotEqual(ET.fromstring(raw).find(remote["anchor"]).get("id"), remote["id"])
        sha = hashlib.sha256(raw).hexdigest()
        got = locate(raw, DOI, [], source_anchor=remote["anchor"], source_sha256=sha)
        row = got["locations"][0]
        self.assertEqual(row["source_anchor"], remote["anchor"])
        self.assertEqual(row["xml_path"], "body/sec[1]/p[2]")
        self.assertEqual(ET.fromstring(raw).find(row["xml_path"]).get("id"), remote["id"])
        self.assertEqual(row["preview"], remote["text"])
        for checksum in ("", "0" * 64, hashlib.sha256(raw + b"\n").hexdigest()):
            with self.assertRaises(ValueError):
                locate(raw, DOI, [], source_anchor=remote["anchor"], source_sha256=checksum)
        with self.assertRaises(ValueError):
            locate(raw, DOI, ["Result"], source_anchor=remote["anchor"], source_sha256=sha)

    def test_xml_path_and_remote_number_can_select_different_real_paragraphs(self):
        raw = article('<sec><title>Results</title><p id="a">Same.</p><p id="b">Same.</p></sec>')
        sha = hashlib.sha256(raw).hexdigest()
        path = "body/sec[1]/p[2]"
        remote = locate(raw, DOI, [], source_anchor=path, source_sha256=sha)
        local = locate(raw, DOI, [], xml_path=path, source_sha256=sha)
        self.assertEqual(remote["locations"][0]["id"], "a")
        self.assertEqual(local["selection"], "xml_path")
        self.assertEqual(local["locations"][0]["id"], ET.fromstring(raw).find(path).get("id"))
        self.assertEqual(local["science_approval"], "none")
        # A valid remote number is not a fallback for an absent XML path.
        other = local["locations"][0]["source_anchor"]
        self.assertEqual(locate(raw, DOI, [], xml_path=other, source_sha256=sha)["matches"], 0)
        for args in (dict(source_sha256=""), dict(source_sha256="0" * 64),
                     dict(source_anchor=path), dict(terms=["Same"]), dict(xml_path="body//p[2]")):
            options = dict(terms=[], xml_path=path, source_sha256=sha) | args
            with self.subTest(args=args), self.assertRaises(ValueError):
                locate(raw, DOI, **options)

    def test_cli_xml_path_replays_prose_parts_without_exposing_nested_text(self):
        raw = article('<title>Results</title><p>First.<table-wrap><caption>Hidden.</caption></table-wrap>Last.</p>')
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "article.xml"
            path.write_bytes(raw)
            args = [str(path), "--doi", DOI, "--xml-path", "body/p[1]", "--source-sha256",
                    hashlib.sha256(raw).hexdigest(), "--offset", "1", "--limit", "1"]
            with contextlib.redirect_stdout(io.StringIO()) as out:
                self.assertEqual(main(args), 0)
            result = json.loads(out.getvalue())
            self.assertEqual(result["matches"], 2)
            self.assertEqual([(p["part"], p["preview"]) for p in result["locations"]], [(2, "Last.")])
            with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                main(args + ["--xml-path", "body/p[2]"])
            self.assertEqual(path.read_bytes(), raw)

    def test_cli_rejects_repeated_source_identifiers_before_reading_files(self):
        raw = article("<p>First item.</p><p>Second item.</p>")
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "article.xml"
            path.write_bytes(raw)
            digest = hashlib.sha256(raw).hexdigest()
            args = [str(path), "--doi", DOI, "--source-anchor", "body/p[2]", "--source-sha256", digest]
            with contextlib.redirect_stdout(io.StringIO()) as out:
                self.assertEqual(main(args), 0)
            self.assertEqual([row["preview"] for row in json.loads(out.getvalue())["locations"]], ["Second item."])
            for extra in (["--source-anchor", "body/p[1]"], ["--doi", "10.1234/other"],
                          ["--source-sha256", "0" * 64], ["--reading", "a.txt", "--reading", "b.txt"]):
                with self.subTest(option=extra[0]), contextlib.redirect_stderr(io.StringIO()), \
                        contextlib.redirect_stdout(io.StringIO()) as out, \
                        patch("litsearch.jats_passages._read", return_value=raw) as read:
                    with self.assertRaises(SystemExit) as error:
                        main(extra + args)
                    self.assertEqual(error.exception.code, 2)
                    read.assert_not_called()
                    self.assertEqual(out.getvalue(), "")

    def test_single_position_skips_other_text_but_still_checks_the_entire_reading(self):
        raw = article('<sec><title>Results</title><p>Before.</p><p>Chosen.</p><p>After.</p></sec>')
        args = dict(source_sha256=hashlib.sha256(raw).hexdigest(), source_anchor="body/sec[1]/p[3]")
        reading = b"Before.\n\nChosen.\n\nAfter."
        with patch.object(jats_passages, "_segments", wraps=jats_passages._segments) as normalize:
            result = locate(raw, DOI, [], reading=reading, **args)
        self.assertEqual(result["reading_status"], "verified")
        row, = result["locations"]
        self.assertEqual((row["preview"], row["reading_line"]), ("Chosen.", 3))
        self.assertEqual(normalize.call_count, 1)
        changed = locate(raw, DOI, [], reading=reading.replace(b"After.", b"Other."), **args)
        self.assertEqual(changed["reading_status"], "different_text")
        self.assertIsNone(changed["locations"][0]["reading_line"])

    def test_bound_batch_reaches_nested_paragraphs_through_unrequested_runs(self):
        raw = article('<p>Before <italic><list><list-item><p>Target<table-wrap/>after</p>'
                      '</list-item></list>outside</italic> tail</p><p>Other</p><p>Last</p>')
        paths = ["body/p[3]", "body/p[1]/italic[1]/list[1]/list-item[1]/p[1]", "body/p[99]"]
        with patch.object(jats_passages, "_segments", wraps=jats_passages._segments) as normalize:
            result = jats_passages.locate_batch(raw, DOI, source_sha256=hashlib.sha256(raw).hexdigest(),
                                                xml_paths=paths, near_text="after")
        last, inner, missing = result["results"]
        self.assertEqual(last["locations"][0]["preview"], "Last")
        self.assertEqual([(r["part"], r["preview"], r["focus_matched"]) for r in inner["locations"]],
                         [(1, "Target", False), (2, "after", True)])
        self.assertEqual(missing["matches"], 0)
        self.assertEqual(normalize.call_count, 3)

    def test_batch_replays_the_requested_system_in_order_including_a_missing_position(self):
        raw = article('<sec><title>Results</title><p id="a">Same.</p><p id="b">Same.</p></sec>')
        digest = hashlib.sha256(raw).hexdigest()
        paths = ["body/sec[1]/p[2]", "body/sec[1]/p[20]", "body/sec[1]/p[1]"]
        for kind, expected_id in (("xml_path", "b"), ("source_anchor", "a")):
            with self.subTest(kind=kind):
                with patch.object(jats_passages, "_checked_article", wraps=jats_passages._checked_article) as parse, \
                        patch.object(jats_passages, "iter_jats_passages", wraps=iter_jats_passages) as walk:
                    report = jats_passages.locate_batch(raw, DOI, source_sha256=digest, **{kind + "s": paths})
                self.assertEqual((parse.call_count, walk.call_count), (1, 1))
                self.assertEqual(report["science_approval"], "none")
                self.assertEqual(report["source_sha256"], digest)
                self.assertEqual(report["selection"], kind)
                self.assertEqual([r["requested"] for r in report["results"]], paths)
                self.assertEqual(report["results"][0]["locations"][0]["id"], expected_id)
                self.assertEqual(report["results"][1]["status"], "no_matching_passages")
                for row in report["results"]:
                    one = locate(raw, DOI, [], source_sha256=digest, **{kind: row["requested"]})
                    for key in ("status", "matches", "more", "locations"):
                        self.assertEqual(row[key], one[key])

    def test_batch_paginates_parts_per_path_and_keeps_reading_uncertainty(self):
        raw = article("<p>Start.<table-wrap><caption>Hidden.</caption></table-wrap>End.</p><p>Other.</p>")
        args = dict(source_sha256=hashlib.sha256(raw).hexdigest(), xml_paths=["body/p[1]", "body/p[2]"],
                    reading=b"different", limit=1)
        first = jats_passages.locate_batch(raw, DOI, **args)
        self.assertEqual(first["reading_status"], "different_text")
        self.assertEqual([r["more"] for r in first["results"]], [True, False])
        final = jats_passages.locate_batch(raw, DOI, offset=1, **args)
        self.assertEqual([r["matches"] for r in final["results"]], [2, 1])
        self.assertEqual(final["results"][1]["locations"], [])
        row = final["results"][0]["locations"][0]
        self.assertEqual((row["part"], row["preview"], row["reading_line"]), (2, "End.", None))

    def test_default_batch_budget_reports_all_parts_even_when_only_some_are_displayed(self):
        split = "<table-wrap/>".join(f"Part {i}." for i in range(7))
        raw = article(f"<p>{split}</p>" * 16)
        paths = [f"body/p[{i + 1}]" for i in range(16)]
        report = jats_passages.locate_batch(raw, DOI, source_sha256=hashlib.sha256(raw).hexdigest(),
                                            xml_paths=paths)
        self.assertEqual(report["limit"], 6)
        self.assertEqual(len(report["results"]), 16)
        for row in report["results"]:
            self.assertEqual((row["matches"], len(row["locations"]), row["more"]), (7, 6, True))

    def test_batch_rejects_mixed_duplicated_unbound_or_unbounded_positions(self):
        raw = article("<p>One.</p><p>Two.</p>")
        paths = ["body/p[1]", "body/p[2]"]
        args = dict(xml_paths=paths, source_sha256=hashlib.sha256(raw).hexdigest())
        for change in (dict(source_anchors=paths), dict(xml_paths=[]), dict(xml_paths=paths * 2),
                       dict(xml_paths=paths + ["body//p[1]"]), dict(xml_paths=paths + [None]),
                       dict(xml_paths=[f"body/p[{i + 1}]" for i in range(17)]),
                       dict(source_sha256="0" * 64), dict(source_sha256=""), dict(offset=-1),
                       dict(limit=51), dict(limit=True)):
            with self.subTest(change=change), self.assertRaises(ValueError):
                jats_passages.locate_batch(raw, DOI, **(args | change))
        with self.assertRaises(ValueError):
            jats_passages.locate_batch(raw, "10.1234/wrong", **args)

    def test_cli_batch_checks_one_article_and_reading_once_and_does_not_mix_modes(self):
        raw = article("<p>One.</p><p>Two.</p>")
        with tempfile.TemporaryDirectory() as tmp:
            path, reading = Path(tmp) / "article.xml", Path(tmp) / "reading.txt"
            path.write_bytes(raw)
            reading.write_bytes(b"One.\n\nTwo.")
            args = [str(path), "--doi", DOI, "--source-sha256", hashlib.sha256(raw).hexdigest(),
                    "--reading", str(reading), "--batch-xml-paths", "body/p[2]", "body/p[1]"]
            with contextlib.redirect_stdout(io.StringIO()) as out, \
                    patch.object(jats_passages, "_read", wraps=jats_passages._read) as read:
                self.assertEqual(main(args), 0)
                self.assertEqual([c.args[0] for c in read.call_args_list], [path, reading])
            batch = json.loads(out.getvalue())
            self.assertEqual([x["locations"][0]["reading_line"] for x in batch["results"]], [3, 1])
            for other in (["--find", "One"], ["--xml-path", "body/p[1]"],
                          ["--batch-source-anchors", "body/p[1]", "body/p[2]"]):
                with self.subTest(other=other), contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                    main(args + other)
            self.assertEqual(set(Path(tmp).iterdir()), {path, reading})

    def test_missing_text_in_a_marker_does_not_borrow_a_different_paragraphs_line(self):
        raw = article('<p id="one">First <unknown>raw<fn> hidden</fn></unknown> test.</p>'
                      '<p id="two">First raw hidden test.</p>')
        got = locate(raw, DOI, ["First"], reading=b"First raw test.\n\nFirst raw hidden test.")
        self.assertEqual([r["reading_line"] for r in got["locations"]], [None, 3])

    def test_replay_includes_each_prose_part_but_no_inline_table_or_misplaced_list_text(self):
        raw = article('<p>Start.<list><list-item><p>Item.</p></list-item></list>'
                      '<table-wrap><caption>Hidden.</caption></table-wrap>End.</p>')
        anchor = _jats_body(raw, DOI)["blocks"][0]["anchor"]
        data = locate(raw, DOI, [], source_anchor=anchor, source_sha256=hashlib.sha256(raw).hexdigest(),
                      reading=b"Start.Item.End.")
        self.assertEqual(data["selection"], "source_anchor")
        self.assertEqual([(p["part"], p["preview"], p["reading_line"]) for p in data["locations"]],
                         [(1, "Start.", 1), (2, "End.", 1)])
        self.assertEqual(data["article_type"], "research-article")
        self.assertEqual(data["source_bytes"], len(raw))

    def test_truncation_is_explicit_and_malformed_reading_cannot_supply_line_numbers(self):
        raw = article("<p>Results." + '<xref ref-type="bibr" rid="R">42</xref>' * 70 +
                      "</p><p>Results on holdout.</p>")
        reply = locate(raw, DOI, ["results"], limit=1, reading=b"\xff\xfe?")
        self.assertTrue(reply["more"])
        self.assertEqual(reply["reading_status"], "different_text")
        row = reply["locations"][0]
        self.assertIsNone(row["reading_line"])
        self.assertEqual(row["reference_count"], 70)
        self.assertFalse(row["references_complete"])
        self.assertEqual(len(row["references"]), 64)
        self.assertEqual(locate(raw, DOI, ["42"])["status"], "no_matching_passages")

    def test_reading_and_xml_inputs_are_bounded_and_redirects_are_not_opened(self):
        raw = article("<p>Results.</p>")
        with patch("litsearch.jats_passages.MAX_JATS_BYTES", len(raw)):
            with self.assertRaises(ValueError):
                locate(raw, DOI, ["results"], reading=raw + b" ")
            with self.assertRaises(ValueError):
                locate(raw + b" ", DOI, ["results"])
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "article.xml"
            path.write_bytes(raw)
            with (contextlib.redirect_stderr(io.StringIO()),
                  patch("litsearch.jats_passages._redirected", side_effect=lambda p: p == path.parent),
                  patch("litsearch.jats_passages.read_bounded", side_effect=AssertionError("no read"))):
                self.assertNotEqual(main([str(path), "--doi", DOI, "--find", "results"]), 0)

    def test_casefold_expansion_does_not_move_the_preview_past_the_match(self):
        raw = article("<p>" + "ß" * 700 + " Selected passage.</p>")
        got = locate(raw, DOI, ["SELECTED", "passage", "selected"])
        self.assertIn("Selected passage.", got["locations"][0]["preview"])
        self.assertEqual(got["locations"][0]["terms"], ["SELECTED", "passage"])

    def test_trace_markers_without_inventing_measurements(self):
        raw = article('<p>Model v2<xref ref-type="bibr" rid="a27">27</xref> used 9 nm<sup>2</sup>. '
                      'Set ODIR-2019<sup><xref ref-type="fn" rid="fn1">1</xref></sup>. '
                      'See <xref ref-type="table" rid="t1">Table 1</xref>.</p>'
                      '<p>Mask 4<xref ref-type="bibr" rid="b2"/>7, CO<sub>2</sub>. '
                      'Sample 5<inline-graphic/>3.</p>'
                      '<p>Test 8<inline-formula><tex-math>99</tex-math></inline-formula>2.</p>')
        terms = ["v227", "20191", "47", "53", "8992", "nm2", "27", "99", "CO2"]
        self.assertEqual(locate(raw, DOI, terms)["matches"], 0)
        result = locate(raw, DOI, ["Model v2", "ODIR-2019", "9 nm", "mask", "test"])
        self.assertEqual(result["matches"], 3)
        self.assertNotIn("v227", result["locations"][0]["preview"])
        self.assertIn("上标", result["locations"][0]["preview"])
        self.assertIn("下标", result["locations"][1]["preview"])
        self.assertIn("公式", result["locations"][2]["preview"])
        refs = result["locations"][0]["references"]
        self.assertEqual([(r["type"], r["target"]) for r in refs],
                         [("bibr", "a27"), ("fn", "fn1"), ("table", "t1")])

    def test_reference_positions_follow_rendered_markers_not_similar_prose(self):
        raw = article('<p>  😀〔引用 2〕<xref ref-type="bibr" rid="r">2</xref>'
                      '<sup><xref rid="a"/><xref rid="b"/></sup>end</p>')
        plain = locate(raw, DOI, ["end"])["locations"][0]
        row = locate(raw, DOI, ["end"], reference_positions=True)["locations"][0]
        self.assertEqual(row["preview"], "😀〔引用 2〕〔引用 2〕〔上标〕end")
        self.assertEqual(row["references"], [
            {"type": "bibr", "target": "r", "preview_columns": [8, 13]},
            {"type": "", "target": "a", "preview_columns": [14, 17]},
            {"type": "", "target": "b", "preview_columns": [14, 17]},
        ])
        for ref in row["references"]:
            del ref["preview_columns"]
        self.assertEqual(row, plain)

    def test_reference_positions_distinguish_both_clipped_edges_from_hidden_markers(self):
        ref = '<xref rid="{}">2</xref>'
        raw = article("<p>" + ref.format("hidden") + "a" * 500 + ref.format("left") +
                      "ß" * 158 + "needle" + ref.format("mid") + "x" * 385 + ref.format("right") +
                      ref.format("after") + "</p>")
        row = locate(raw, DOI, ["NEEDLE"], reference_positions=True)["locations"][0]
        self.assertTrue(row["preview"].startswith("…2〕"))
        self.assertTrue(row["preview"].endswith("〔引用…"))
        self.assertTrue(row["references_complete"])
        self.assertEqual(row["references"], [
            {"type": "", "target": "hidden", "preview_columns": None},
            {"type": "", "target": "left", "preview_columns": None, "clipped": True},
            {"type": "", "target": "mid", "preview_columns": [168, 173]},
            {"type": "", "target": "right", "preview_columns": None, "clipped": True},
            {"type": "", "target": "after", "preview_columns": None},
        ])

    def test_reference_columns_count_the_ellipsis_but_not_trimmed_space(self):
        raw = article('<p>prefix ' + "a" * 159 + 'hit<xref rid="ref">3</xref></p>')
        row = locate(raw, DOI, ["hit"], reference_positions=True)["locations"][0]
        self.assertEqual(row["preview"], "…" + "a" * 159 + "hit〔引用 3〕")
        self.assertEqual(row["references"][0]["preview_columns"], [164, 169])

    def test_reference_positions_cli_preserves_batch_limits_and_single_lookup(self):
        raw = article('<p>See<xref rid="' + 'x' * 1025 + '"/>' +
                      '<xref rid="r"/>' * 65 + '</p><p>Other.</p>')
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "article.xml"
            path.write_bytes(raw)
            reading = Path(tmp) / "reading.txt"
            reading.write_text("unrelated", encoding="utf-8")
            args = [str(path), "--doi", DOI, "--preview-columns", "--re", str(reading)]
            with contextlib.redirect_stdout(io.StringIO()) as out:
                self.assertEqual(main(args + ["--find", "See"]), 0)
            row = json.loads(out.getvalue())["locations"][0]
            with contextlib.redirect_stdout(io.StringIO()) as out:
                self.assertEqual(main(args + ["--source-sha256", hashlib.sha256(raw).hexdigest(),
                                              "--batch-xml-paths", "body/p[2]", "body/p[1]"]), 0)
            batch = json.loads(out.getvalue())
            self.assertEqual(batch["science_approval"], "none")
            self.assertEqual(batch["reading_status"], "different_text")
            self.assertEqual(batch["results"][1]["locations"][0], dict(row, terms=[]))
            self.assertEqual(row["reference_count"], 66)
            self.assertFalse(row["references_complete"])
            self.assertEqual(len(row["references"]), 64)
            self.assertEqual(row["references"][0]["preview_columns"], [8, 11])

    def test_table_mentions_select_markers_not_names_or_resolved_targets(self):
        ref = '<xref ref-type="table" rid="T1 T2">1–2</xref>'
        raw = article('<p>Table 1 <xref ref-type="bibr" rid="T1"/>'
                      '<xref ref-type="Table" rid="T1"/></p><p>' + 'x' * 700 +
                      ref + ' and <sup><xref ref-type="table"/></sup>.</p>'
                      '<table-wrap id="T1"><caption><p>' + ref + '</p></caption></table-wrap>'
                      '<fig id="T1"/><p><inline-formula>' + ref + '</inline-formula></p>')
        result = locate(raw, DOI, [], table_mentions=True, source_sha256=hashlib.sha256(raw).hexdigest(),
                        reference_positions=True)
        self.assertEqual(result["selection"], "table_mentions")
        self.assertEqual((result["matches"], result["status"], result["science_approval"]),
                         (1, "pending_review", "none"))
        row, = result["locations"]
        self.assertEqual((row["xml_path"], row["terms"]), ("body/p[2]", []))
        self.assertTrue(row["preview"].startswith("…"))
        self.assertEqual([ref["target"] for ref in row["references"]], ["T1 T2", ""])
        for ref, label in zip(row["references"], ("〔引用 1–2〕", "〔上标〕"), strict=True):
            first, last = ref["preview_columns"]
            self.assertEqual(row["preview"][first - 1:last], label)

    def test_table_mentions_share_marker_text_and_nested_reference_scope_with_phrase_lookup(self):
        raw = article('<p>Read <xref ref-type="table" rid="T"> A&#xA0;  β\n1 </xref>'
                      '<xref ref-type="bibr" rid="B"><xref ref-type="table" rid="T2"/></xref>'
                      '<sub> 3 </sub><sup/><xref ref-type="table" rid="T3">' + 'a' * 49 + '</xref></p>')
        row, = locate(raw, DOI, [], table_mentions=True,
                      source_sha256=hashlib.sha256(raw).hexdigest())["locations"]
        self.assertEqual(row["preview"], "Read 〔引用 A β 1〕〔引用〕〔下标 3〕〔上标〕〔引用〕")
        self.assertEqual([r["target"] for r in row["references"]], ["T", "B", "T2", "T3"])
        self.assertEqual(dict(row, terms=["Read"]), locate(raw, DOI, ["Read"])["locations"][0])

    def test_table_mentions_keep_short_paragraphs_and_fit_nearby_references(self):
        table = '<xref ref-type="table" rid="T">1</xref>'
        cite = '<xref ref-type="bibr" rid="B">2</xref>'
        raw = article('<p>' + 'x' * 460 + table + '</p><p>' + 'y' * 700 + table +
                      'z' * 220 + cite + 'a' * 600 + '</p>')
        result = locate(raw, DOI, [], table_mentions=True, source_sha256=hashlib.sha256(raw).hexdigest(),
                        reference_positions=True)
        short, long = result["locations"]
        self.assertEqual(short["preview"], 'x' * 460 + "〔引用 1〕")
        self.assertLessEqual(len(long["preview"]), 562)
        self.assertTrue(long["preview"].startswith("…") and long["preview"].endswith("…"))
        for ref, label in zip(long["references"], ("〔引用 1〕", "〔引用 2〕"), strict=True):
            first, last = ref["preview_columns"]
            self.assertEqual(long["preview"][first - 1:last], label)

    def test_single_exact_position_does_not_match_its_prefix_or_renumber_table_mentions(self):
        body = ET.fromstring('<body><p><xref ref-type="table" rid="outer"/>'
                             '<list><list-item><p>One<fig/>Two<xref ref-type="table" rid="inner"/></p>'
                             '</list-item></list></p></body>')
        inner = "body/p[1]/list[1]/list-item[1]/p[1]"
        anchor = "body/p[1]/list[2]/list-item[1]/p[1]"
        all_parts = list(iter_jats_passages(body))
        selected, = iter_jats_passages(body, positions=anchor, table_mentions=True)
        self.assertEqual(selected, all_parts[-1])
        self.assertEqual((selected.xml_path, selected.part), (inner, 2))
        self.assertEqual(list(iter_jats_passages(body, positions=inner, local_paths=True)), all_parts[1:])
        self.assertEqual(list(iter_jats_passages(body, positions=inner)), [])
        self.assertEqual(list(iter_jats_passages(body, positions=[])), [])

    def test_table_filter_skips_formatting_but_preserves_unfiltered_part_numbers(self):
        body = ET.fromstring(
            '<body><p>Before <bold>other</bold> text.<table-wrap/> &#xA0; '
            '<fig/><xref ref-type="bibr"/><list><list-item><p>Note</p></list-item></list>'
            'See <italic><xref ref-type="table" rid="t1"/></italic> now.</p></body>'
        )
        all_parts = list(iter_jats_passages(body))
        with patch.object(jats_passages, "_segments", wraps=jats_passages._segments) as normalize:
            selected, = iter_jats_passages(body, table_mentions=True)
        self.assertEqual(normalize.call_count, 1)
        self.assertEqual(selected, all_parts[-1])
        self.assertEqual((selected.xml_path, selected.part), ("body/p[1]", 3))

    def test_table_mentions_can_follow_the_reference_limit_and_paginate_parts(self):
        ref = '<xref ref-type="table" rid="T1">A</xref>'
        raw = article('<p>' + '<xref rid="r"/>' * 64 + ref + '<table-wrap/>' + ref + '</p>')
        opts = dict(table_mentions=True, source_sha256=hashlib.sha256(raw).hexdigest(), limit=1)
        first = locate(raw, DOI, [], **opts)
        self.assertEqual((first["matches"], first["more"]), (2, True))
        row, = first["locations"]
        self.assertEqual((row["part"], len(row["references"]), row["reference_count"]), (1, 64, 65))
        self.assertFalse(row["references_complete"])
        self.assertIn("〔引用 A〕", row["preview"])
        second = locate(raw, DOI, [], offset=1, **opts)
        self.assertFalse(second["more"])
        row, = second["locations"]
        self.assertEqual((row["part"], row["references_complete"]), (2, True))
        self.assertEqual(row["references"], [{"type": "table", "target": "T1"}])

    def test_match_rid_keeps_the_full_reference_and_focuses_the_requested_marker(self):
        first = '<xref ref-type="table" rid="T10">10</xref>'
        target = '<xref ref-type="table" rid="T1&#9;T2">1–2</xref>'
        raw = article('<p>' + first + '<xref ref-type="bibr" rid="T2"/><xref ref-type="table" rid="t2"/></p>'
                      '<p>' + first + 'x' * 800 + target + target + '<table-wrap id="T2"/>'
                      '<sup>' + target + '</sup></p><fig id="T2"/><p>Table T2</p>')
        opts = dict(source_sha256=hashlib.sha256(raw).hexdigest(),
                    table_mentions=True, reference_positions=True)
        all_rows = locate(raw, DOI, [], **opts)["locations"]
        self.assertEqual(len(all_rows), 3)
        self.assertNotIn("1–2", all_rows[1]["preview"])
        found = locate(raw, DOI, [], match_rid="T2", **opts)
        self.assertEqual((found["match_rid"], found["matches"], found["rid_unresolved"]), ("T2", 2, 0))
        self.assertEqual((found["selection"], found["rid_matches"]), ("table_rid", 2))
        self.assertEqual(found["science_approval"], "none")
        one, two = found["locations"]
        self.assertEqual([(r["xml_path"], r["part"], r["rid_status"]) for r in (one, two)],
                         [("body/p[2]", 1, "matched"), ("body/p[2]", 2, "matched")])
        self.assertEqual([r["target"] for r in one["references"]], ["T10", "T1\tT2", "T1\tT2"])
        left, right = one["references"][1]["preview_columns"]
        self.assertEqual(one["preview"][left - 1:right], "〔引用 1–2〕")
        self.assertEqual(locate(raw, DOI, [], match_rid="T", **opts)["status"], "no_matching_passages")

    def test_visible_table_target_does_not_displace_earlier_context(self):
        raw = article('<p><xref ref-type="table" rid="A">A</xref>' + 'x' * 220 +
                      '<xref ref-type="table" rid="B">B</xref>' + 'y' * 700 +
                      '<xref ref-type="table" rid="C">C</xref></p>')
        opts = dict(source_sha256=hashlib.sha256(raw).hexdigest(),
                    table_mentions=True, reference_positions=True)
        original, = locate(raw, DOI, [], **opts)["locations"]
        selected, = locate(raw, DOI, [], match_rid="B", **opts)["locations"]
        self.assertEqual(selected, dict(original, rid_status="matched"))

    def test_match_rid_keeps_unresolved_parts_and_counts_them_across_pages(self):
        target = '<xref ref-type="table" rid="T2"/>'
        raw = article('<p><xref ref-type="table"/></p><p><xref ref-type="table" rid="T1"/></p>'
                      '<p>' + '<xref ref-type="bibr" rid="B"/>' * 64 + target + '</p>'
                      '<p><xref ref-type="table" rid="' + 'x' * 1025 + '"/></p><p>' + target + '</p>')
        opts = dict(source_sha256=hashlib.sha256(raw).hexdigest(),
                    table_mentions=True, match_rid="T2", limit=2)
        first = locate(raw, DOI, [], **opts)
        last = locate(raw, DOI, [], offset=2, **opts)
        for page in (first, last):
            self.assertEqual((page["matches"], page["rid_unresolved"], page["status"]),
                             (4, 3, "pending_review"))
            self.assertEqual(page["rid_matches"], 1)
        self.assertTrue(first["more"])
        self.assertFalse(last["more"])
        rows = first["locations"] + last["locations"]
        self.assertEqual([r["xml_path"] for r in rows], [f"body/p[{i}]" for i in (1, 3, 4, 5)])
        self.assertEqual([r["rid_status"] for r in rows], ["unresolved"] * 3 + ["matched"])
        self.assertEqual([r["references_complete"] for r in rows], [True, False, False, True])
        absent = locate(raw, DOI, [], **dict(opts, match_rid="T3"))
        self.assertEqual((absent["matches"], absent["rid_matches"], absent["rid_unresolved"]), (3, 0, 3))
        self.assertEqual(absent["status"], "pending_review")

    def test_match_rid_requires_one_target_and_the_same_checked_source(self):
        raw = article('<p><xref ref-type="table" rid="T.1"/></p>')
        digest = hashlib.sha256(raw).hexdigest()
        for rid in ("", " T1", "T1 T2", "T1\u00a0T2", "A\n", "a" * 1025, 1):
            with self.subTest(rid=rid), self.assertRaises(ValueError):
                locate(raw, DOI, [], table_mentions=True, source_sha256=digest, match_rid=rid)
        with self.assertRaises(ValueError):
            locate(raw, DOI, [], match_rid="T.1", table_mentions=True, source_sha256="0" * 64)
        with self.assertRaises(ValueError):
            locate(raw, DOI, ["text"], match_rid="T.1")
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "article.xml"
            path.write_bytes(raw)
            args = [str(path), "--doi", DOI, "--source-sha256", digest, "--match-rid", "T.1"]
            with patch.object(jats_passages, "_read", wraps=jats_passages._read) as load:
                with contextlib.redirect_stdout(io.StringIO()) as out:
                    self.assertEqual(main([*args, "--table-mentions"]), 0)
                self.assertEqual(json.loads(out.getvalue())["locations"][0]["rid_status"], "matched")
                for extra in (["--table-mentions", "--match-rid", "T.2"],
                              ["--batch-xml-paths", "body/p[1]", "body/p[2]"]):
                    with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                        main(args + extra)
                load.assert_called_once_with(path)

    def test_table_page_counts_omitted_runs_without_formatting_them(self):
        raw = article('<p>Introduction<table-wrap/>' +
                      '<fig/>'.join(f'Row {i} <xref ref-type="table" rid="T{i % 2}"/>'
                                    for i in range(100)) + '</p>')
        options = dict(source_sha256=hashlib.sha256(raw).hexdigest(), table_mentions=True, offset=2, limit=1)
        for rid, total, part in ((None, 100, 4), ("T0", 50, 6), ("T1", 50, 7)):
            with patch.object(jats_passages, "_segments", wraps=jats_passages._segments) as formatted:
                result = locate(raw, DOI, [], match_rid=rid, **options)
            row, = result["locations"]
            self.assertEqual((result["matches"], row["part"], result["more"]), (total, part, True))
            self.assertEqual(formatted.call_count, 1)

    def test_table_mention_lookup_requires_one_selector_and_the_same_source(self):
        raw = article("<p>Table 1.</p>")
        digest = hashlib.sha256(raw).hexdigest()
        for doi, terms, checksum, path in ((DOI, [], "", ""), (DOI, [], "0" * 64, ""),
                                          ("10.1234/different", [], digest, ""), (DOI, ["Table"], digest, ""),
                                          (DOI, [], digest, "body/p[1]")):
            with self.assertRaises(ValueError):
                locate(raw, doi, terms, table_mentions=True, xml_path=path, source_sha256=checksum)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "article.xml"
            path.write_bytes(raw)
            args = [str(path), "--doi", DOI, "--table-mentions", "--source-sha256", digest]
            with patch.object(jats_passages, "_read", wraps=jats_passages._read) as load:
                with contextlib.redirect_stdout(io.StringIO()) as out:
                    self.assertEqual(main(args), 0)
                result = json.loads(out.getvalue())
                self.assertEqual((result["status"], result["locations"]), ("no_matching_passages", []))
                self.assertEqual(result["source_sha256"], digest)
                with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                    main(args + ["--find", "Table"])
                load.assert_called_once_with(path)

    def test_hidden_blocks_never_make_matches_or_join_numbers(self):
        raw = article('<p>Left 1<table-wrap><caption><p>Hidden 998</p></caption><table><tr><td>Hidden 24</td>'
                      '</tr></table></table-wrap>9 right.</p>'
                      '<p><fig><caption>Hidden figure</caption></fig></p>'
                      '<sec sec-type="appendix"><p>Hidden appendix.</p></sec><p>1<fn>Hidden 3</fn>5.</p>')
        self.assertEqual(locate(raw, DOI, ["hidden", "19", "15", "998", "24"])["matches"], 0)
        selected = locate(raw, DOI, ["left", "right"])
        self.assertEqual([r["part"] for r in selected["locations"]], [1, 2])

    def test_mismatched_article_ambiguous_identifier_and_notices_are_not_searchable(self):
        para = "<p>Original result.</p>"
        samples = [article(para, doi="10.1234/other"), article(para, doi=""),
                   article(para, extra=f'<article-id pub-id-type="doi">{DOI}</article-id>'),
                   article(para, extra='<related-article related-article-type="correction-forward"/>'),
                   article(para).replace(b"</body>", b"</body><body/>"),
                   article(para).replace(b"research-article", b"retraction"),
                   article(para).replace(b"Machine learning", b"Retraction: Machine learning"),
                   b'<!DOCTYPE article [<!ENTITY v "value">]>' + article(para)]
        for raw in samples:
            with self.subTest(case=raw[:90]), self.assertRaises(ValueError):
                locate(raw, DOI, ["result"])
        for terms in ([], [""], ["  "], ["t"] * 30):
            with self.assertRaises(ValueError):
                locate(article(para), DOI, terms)

    def test_cli_outputs_only_the_requested_locations_and_leaves_source_untouched(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "sample.xml"
            before = article("<sec><p>First study.</p><p>Next study.</p></sec>")
            path.write_bytes(before)
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                status = main([str(path), "--doi", DOI, "--find", "First"])
            self.assertEqual(status, 0)
            self.assertEqual(json.loads(out.getvalue())["matches"], 1)
            self.assertNotIn("Next study", out.getvalue())
            self.assertEqual(path.read_bytes(), before)
            self.assertEqual(list(path.parent.iterdir()), [path])
            with contextlib.redirect_stderr(io.StringIO()):
                self.assertNotEqual(main([str(path), "--doi", "10.1234/other", "--find", "First"]), 0)

    def test_foreign_elements_cannot_change_the_anchor_or_form_new_numbers(self):
        raw = article('<sec xmlns:h="http://www.w3.org/1999/xhtml"><h:p>Not JATS.</h:p>'
                      '<p id="one">First 1<unknown>94</unknown>0.</p></sec>')
        self.assertEqual(locate(raw, DOI, ["1940", "10.", "Not JATS"])["matches"], 0)
        row = locate(raw, DOI, ["First"])["locations"][0]
        self.assertEqual(ET.fromstring(raw).find(row["xml_path"]).get("id"), "one")

    def test_missing_or_conflicting_front_matter_and_invalid_limits_are_rejected(self):
        raw = article("<p>Result.</p>")
        for extra in ('<article-id pub-id-type="manuscript">man</article-id>',
                      '<article-id pub-id-type="pmcid-ver">PMC1234.2</article-id>',
                      '<article-id pub-id-type="pmid">124</article-id>'
                      '<article-id pub-id-type="pmid">125</article-id>',
                      '<title-group><trans-title-group><trans-title>Retraction: result</trans-title>'
                      '</trans-title-group></title-group>'):
            with self.assertRaises(ValueError):
                locate(article("<p>Result.</p>", extra=extra), DOI, ["result"])
        for kw in [dict(offset=-1), dict(limit=101), dict(limit=0), dict(limit=True)]:
            with self.assertRaises(ValueError):
                locate(raw, DOI, ["result"], **kw)


if __name__ == "__main__":
    unittest.main()
