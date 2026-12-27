"""One source, two independently paged sets of reading aids."""
import contextlib
import hashlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from litsearch import jats_passages as reader
from tests.test_jats_passages import DOI, article


class JointLookupTests(unittest.TestCase):
    @staticmethod
    def rendered(*args, **kwargs):
        stream = io.StringIO()
        result = reader.locate_both(*args, **kwargs)
        with contextlib.redirect_stdout(stream):
            reader._write_joint(*result)
        return json.loads(stream.getvalue())

    def setUp(self):
        self.raw = article(
            '<p>Alpha echo alpha<fig id="F1"><label>Fig. 1</label><caption><title>Alpha</title>'
            '<p>Gamma <italic>Alpha</italic></p></caption></fig>Alpha Beta</p><p>Beta</p>')
        self.checksum = hashlib.sha256(self.raw).hexdigest()
        self.words = ["  Alpha ", "Beta", "gamma", "unseen"]

    def test_per_term_counts_include_other_pages_and_zero_hits(self):
        for offset in (0, 1, 2, 3, 10):
            args = dict(limit=1, offset=offset, reference_positions=True)
            separate = {"prose": reader.locate(self.raw, DOI, self.words, **args),
                        "captions": reader.locate_captions(self.raw, DOI, self.words, **args)}
            with patch.object(reader, "_article", wraps=reader._article) as parse:
                result = self.rendered(self.raw, DOI, self.words, source_sha256=self.checksum, **args)
                parse.assert_called_once()
            summary = result["body_search"]
            self.assertEqual(summary["status"], "pending_review")
            self.assertEqual(summary["science_approval"], "none")
            self.assertTrue(summary["visual_check_required"])
            self.assertEqual(summary["offset"], offset)
            self.assertEqual(summary["source_sha256"], self.checksum)
            self.assertEqual(summary["prose"]["term_counts"], [2, 2, 0, 0])
            self.assertEqual(summary["captions"]["term_counts"], [2, 0, 1, 0])
            for scope, page in separate.items():
                self.assertEqual(result[scope], page["locations"])
                self.assertEqual(summary[scope]["matches"], page["matches"])
                self.assertEqual(summary[scope]["more"], page["more"])

    def test_no_bridging_semantic_markup_or_scanning_tables_and_supplements(self):
        raw = article('<p>A<sup>1</sup>B</p><table-wrap><caption><title>C</title><p>D</p></caption>'
                      '<table><tr><td>unseen</td></tr></table><table-wrap-foot><p>unseen</p></table-wrap-foot>'
                      '</table-wrap><sec sec-type="supplementary"><p>unseen</p></sec>')
        result = self.rendered(raw, DOI, ["AB", "C D", "unseen"])
        self.assertEqual(result["body_search"]["status"], "no_matching_text")
        for scope in ("prose", "captions"):
            self.assertEqual(result["body_search"][scope]["term_counts"], [0, 0, 0])
            self.assertEqual(result[scope], [])

    def test_ambiguous_identifiers_and_duplicate_terms_do_not_disappear(self):
        raw = article('<fig id="D"><caption><p>Maße</p></caption></fig><p id="D">MASSE</p>')
        result = self.rendered(raw, DOI, ["masse"])
        self.assertEqual(result["body_search"]["prose"]["term_counts"], [1])
        self.assertEqual(result["body_search"]["captions"]["term_counts"], [1])
        caption, = result["captions"]
        self.assertIsNone(caption["object_id"])
        self.assertTrue(caption["object_id_ambiguous"])
        with self.assertRaisesRegex(ValueError, "重复"):
            reader.locate_both(raw, DOI, [" Maße ", "MASSE"])

    def test_source_and_limits(self):
        with self.assertRaises(ValueError):
            reader.locate_both(self.raw, "10.4321/different", self.words)
        with self.assertRaises(ValueError):
            notice = '<related-article related-article-type="retracted-article"/>'
            reader.locate_both(article("<p>Beta</p>", extra=notice), DOI, self.words)
        for words in ([], [" "], ["a" * 201], list(map(str, range(17))), "Alpha"):
            with self.subTest(words=words), self.assertRaises(ValueError):
                reader.locate_both(self.raw, DOI, words)
        for args in (dict(source_sha256="0" * 64), dict(limit=0), dict(limit=51),
                     dict(offset=-1), dict(limit=True)):
            with self.subTest(args=args), self.assertRaises(ValueError):
                reader.locate_both(self.raw, DOI, self.words, **args)

    def test_full_and_final_pages_keep_labels_positions_and_reference_limits(self):
        words = [f"µ{chr(97 + n)}" for n in range(16)]
        refs = " ".join(f'<xref ref-type="bibr" rid="a{i}">{i}</xref>' for i in range(68))
        text = "<p>" + " ".join(words) + "</p>"
        last = '<p>µa "quoted" \\ 目 ' + refs + "</p>"
        raw = article(text * 50 + last + '<fig id="F"><label>Figure 1</label><caption>'
                      + text * 50 + last + '</caption></fig>', extra='<custom-meta id="F"/>')
        for offset in (0, 50, 51):
            kwargs = dict(offset=offset, limit=50, reference_positions=True)
            result = self.rendered(raw, DOI, words, **kwargs)
            for scope, lookup in (("prose", reader.locate), ("captions", reader.locate_captions)):
                expected = lookup(raw, DOI, words, **kwargs)
                self.assertEqual(result[scope], expected["locations"])
                summary = result["body_search"][scope]
                self.assertEqual(summary["matches"], 51)
                self.assertEqual(summary["term_counts"], [51] + [50] * 15)
                self.assertEqual(summary["more"], offset == 0)
                if offset == 50:
                    row, = result[scope]
                    self.assertEqual(row["reference_count"], 68)
                    self.assertEqual(len(row["references"]), 64)
                    self.assertFalse(row["references_complete"])
            self.assertTrue(all(r["object_id_ambiguous"] for r in result["captions"]))

    def test_invalid_last_location_stops_both_before_the_first_byte(self):
        long_id = "q" * 1025
        start = '<p>ok</p><fig><caption><title>ok</title></caption></fig>'
        for end in (f'<p id="{long_id}">ok</p>',
                    f'<fig id="{long_id}"><caption><title>ok</title></caption></fig>',
                    f'<table-wrap><caption><p id="{long_id}">ok</p></caption></table-wrap>'):
            raw = article(start + end)
            stdout = io.StringIO()
            with patch.object(reader, "_read", return_value=raw), contextlib.redirect_stderr(io.StringIO()), \
                    contextlib.redirect_stdout(stdout):
                self.assertEqual(reader.main(["local.xml", "--doi", DOI, "--both", "ok"]), 1)
            self.assertEqual(stdout.getvalue(), "")
            self.assertTrue(any(self.rendered(raw, DOI, ["ok"], limit=1)["body_search"][scope]["more"]
                                for scope in ("prose", "captions")))

    def test_streams_use_one_immutable_source_and_can_be_read_in_reverse_order(self):
        summary, text, captions = reader.locate_both(self.raw, DOI, self.words)
        self.words.clear()
        fields = list(captions)
        self.assertEqual([r["terms"] for r in fields], [["Alpha"], ["Alpha", "gamma"]])
        self.assertEqual([r["part"] for r in text], [1, 2, 1])
        self.assertEqual(summary["prose"]["term_counts"], [2, 2, 0, 0])

    def test_large_reference_payload_is_escaped_and_never_truncated_as_one_string(self):
        link = '<xref ref-type="bibr" rid="' + '&quot;中' * 512 + '">1</xref>'
        raw = article('<fig><caption><p>Check ' + link * 64 + '</p></caption></fig>')
        for columns in (False, True):
            page = self.rendered(raw, DOI, ["check"], reference_positions=columns)
            old = reader.locate_captions(raw, DOI, ["check"], reference_positions=columns)
            self.assertEqual(page["captions"], old["locations"])
            row, = page["captions"]
            self.assertTrue(row["references_complete"])
            self.assertEqual([r["target"] for r in row["references"]], ['"中' * 512] * 64)

    def test_cli_reads_once_and_fails_without_partial_output(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "source.xml"
            path.write_bytes(self.raw)
            common = [str(path), "--doi", DOI, "--both", "Alpha", "--both", "Gamma"]
            stream = io.StringIO()
            with patch.object(reader, "_read", wraps=reader._read) as read, contextlib.redirect_stdout(stream):
                self.assertEqual(reader.main(common + ["--source-sha256", self.checksum, "--preview-columns"]), 0)
                read.assert_called_once_with(path)
            self.assertEqual(json.loads(stream.getvalue()),
                             self.rendered(self.raw, DOI, ["Alpha", "Gamma"], reference_positions=True))
            for extra in (["--caption", "Gamma"], ["--find", "Alpha"], ["--reading", str(path)],
                          ["--table-mentions"], ["--near-text", "A"], ["--match-rid", "X"]):
                with self.subTest(extra=extra), patch.object(reader, "_read", side_effect=AssertionError), \
                        contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                    reader.main(common + extra)
            stream = io.StringIO()
            with contextlib.redirect_stdout(stream), contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(reader.main(common + ["--source-sha256", "0" * 64]), 1)
            self.assertEqual(stream.getvalue(), "")
