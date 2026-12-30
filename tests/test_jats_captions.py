"""Caption lookups are local reading aids, separate from paragraphs and decisions."""

import contextlib
import hashlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from xml.etree import ElementTree as ET

from litsearch import jats_passages as reader
from tests.test_jats_passages import DOI, article


class CaptionTests(unittest.TestCase):
    def test_only_caption_fields_and_same_tag_xml_paths(self):
        raw = article("""
            <sec sec-type="supplementary"><fig><caption><p>signal</p></caption></fig></sec>
            <sec><title>signal</title><p>signal</p><fig><label>signal</label></fig>
            <fig id="F2"><label>Fig 2</label><caption><title>Signal <italic>loss</italic></title>
            <p>Noise</p><p>signal gain</p></caption><graphic>signal</graphic></fig>
            <p><table-wrap id="T1"><caption><p>signal ratio</p></caption>
            <table><tr><td>signal</td></tr></table><table-wrap-foot><p>signal</p></table-wrap-foot>
            </table-wrap></p><supplementary-material><fig><caption><p>signal</p></caption></fig>
            </supplementary-material></sec>""")
        result = reader.locate_captions(raw, DOI, ["signal", "SIGNAL LOSS"])
        self.assertEqual((result["status"], result["scope"], result["matches"]),
                         ("pending_review", "body_captions", 3))
        self.assertTrue(result["visual_check_required"])
        self.assertEqual(result["science_approval"], "none")
        rows = result["locations"]
        self.assertEqual([r["xml_path"] for r in rows], [
            "body/sec[2]/fig[2]/caption[1]/title[1]", "body/sec[2]/fig[2]/caption[1]/p[2]",
            "body/sec[2]/p[2]/table-wrap[1]/caption[1]/p[1]"])
        self.assertEqual([r["kind"] for r in rows], ["fig", "fig", "table-wrap"])
        self.assertEqual([r["label"] for r in rows], ["Fig 2", "Fig 2", None])
        self.assertEqual(rows[0]["terms"], ["signal", "SIGNAL LOSS"])
        root = ET.fromstring(raw)
        for row in rows:
            self.assertEqual(root.find(row["object_path"]).get("id"), row["object_id"])
            self.assertEqual("".join(root.find(row["xml_path"]).itertext()), row["preview"])
            self.assertNotIn("source_anchor", row)
            self.assertNotIn("reading_line", row)
        self.assertEqual(reader.locate(raw, DOI, ["signal"])["matches"], 1)

    def test_semantic_boundaries_and_preview_positions(self):
        raw = article("""<fig><caption><title>phase</title><p>shift
            A<sup>2</sup>B C<sub>7</sub>D E<xref rid="R2" ref-type="bibr">8</xref>F
            G<inline-formula>hidden</inline-formula>H I<inline-graphic/>J K<fn>hidden</fn>L
            <bold>sig<italic>na</italic>l</bold> loss</p></caption></fig>""")
        missing = reader.locate_captions(raw, DOI, ["phase shift", "AB", "A2B", "C7D", "E8F", "GH",
                                                     "hidden", "IJ", "KL", "引用"])
        self.assertEqual((missing["matches"], missing["status"]), (0, "no_matching_captions"))
        row, = reader.locate_captions(raw, DOI, ["signal loss"], reference_positions=True)["locations"]
        self.assertEqual(row["term_columns"], [row["preview"].index("signal loss") + 1])
        self.assertEqual(row["references"][0]["target"], "R2")
        self.assertIn("〔上标 2〕", row["preview"])

    def test_ambiguous_ids_are_not_used_for_navigation_and_paging_is_per_field(self):
        raw = article('<fig id="dup"><caption><p>Caption cue</p></caption></fig>'
                      '<fig id="dup"><caption><p>Caption cue</p></caption><caption><p>cue</p></caption></fig>')
        result = reader.locate_captions(raw, DOI, ["cue"], offset=1, limit=1)
        self.assertEqual(result["matches"], 3)
        self.assertTrue(result["more"])
        self.assertEqual(result["locations"][0]["object_path"], "body/fig[2]")
        self.assertIsNone(result["locations"][0]["object_id"])
        self.assertTrue(result["locations"][0]["object_id_ambiguous"])
        last = reader.locate_captions(raw, DOI, ["cue"], offset=2, limit=1)
        self.assertFalse(last["more"])
        self.assertEqual(last["locations"][0]["xml_path"], "body/fig[2]/caption[2]/p[1]")

    def test_direct_text_lists_and_a_duplicate_id_outside_the_page(self):
        raw = article("""<fig-group><fig id="ref"><caption>Test <bold>signal</bold> A<sup>2</sup>B</caption></fig>
            <fig><caption><title>phase</title><list><list-item><p>shift</p></list-item>
            <list-item><p>signal</p></list-item></list></caption></fig></fig-group>
            <sec><p id="ref">Unrelated paragraph</p></sec>""")
        result = reader.locate_captions(raw, DOI, ["signal", "A2B", "phase shift"])
        first, second = result["locations"]
        self.assertTrue(first["object_id_ambiguous"])
        self.assertIsNone(first["object_id"])
        self.assertEqual(first["xml_path"], "body/fig-group[1]/fig[1]/caption[1]")
        self.assertEqual(second["xml_path"], "body/fig-group[1]/fig[2]/caption[1]/list[1]/list-item[2]/p[1]")
        self.assertEqual(first["terms"], ["signal"])
        self.assertEqual(second["terms"], ["signal"])

    def test_bounded_unambiguous_labels_and_truncated_previews(self):
        raw = article('<fig id="F1"><caption>' + '<p>cue</p>' * 101 +
                      '</caption><label> Fig 1 </label></fig>'
                      '<fig><label>2</label><label>2b</label><caption>cue</caption></fig>'
                      '<fig><label>   </label><caption>cue</caption></fig>'
                      '<fig><label>' + 'a' * 129 + '</label><caption>cue</caption></fig>'
                      '<fig><label>3<sup>A</sup></label><caption>cue ' + 'a' * 600 +
                      '<xref rid="R1"/> clipped</caption></fig>')
        first = reader.locate_captions(raw, DOI, ["cue"], offset=1, limit=100)
        self.assertEqual(first["matches"], 105)
        self.assertTrue(first["more"])
        self.assertEqual([row["label"] for row in first["locations"]], ["Fig 1"] * 100)
        last = reader.locate_captions(raw, DOI, ["cue", "clipped"], offset=101, reference_positions=True)
        self.assertEqual([row["label"] for row in last["locations"]], [None] * 4)
        self.assertEqual(last["locations"][-1]["term_columns"], [1, None])
        with self.assertRaises(ValueError):
            reader.locate_captions(article('<fig id="' + 't' * 1025 + '"><caption>cue</caption></fig>'),
                                   DOI, ["cue"])

    def test_bound_source_and_limits(self):
        raw = article("<fig><caption><p>cue</p></caption></fig>")
        digest = hashlib.sha256(raw).hexdigest()
        for options in (dict(source_sha256="0" * 64), dict(source_sha256=None), dict(offset=-1), dict(limit=101)):
            with self.subTest(options=options), self.assertRaises(ValueError):
                reader.locate_captions(raw, DOI, ["cue"], **options)
        for terms in ([], [""], ["a"] * 17, ["a" * 201], "cue", None):
            with self.subTest(terms=terms), self.assertRaises(ValueError):
                reader.locate_captions(raw, DOI, terms)
        with self.assertRaises(ValueError):
            reader.locate_captions(raw, "10.1234/wrong", ["cue"])
        with self.assertRaises(ValueError):
            reader.locate_captions(article("", extra='<related-article related-article-type="retraction"/>'),
                                   DOI, ["cue"])
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder, "article.xml")
            path.write_bytes(raw)
            args = [str(path), "--doi", DOI, "--caption", "cue", "--source-sha256", digest]
            stream = io.StringIO()
            with contextlib.redirect_stdout(stream):
                self.assertEqual(reader.main([*args, "--caption", "other"]), 0)
            self.assertEqual(json.loads(stream.getvalue())["source_sha256"], digest)
            for conflict in (["--reading", "ignore"], ["--find", "same"], ["--table-mentions"],
                             ["--source-anchor", "body/p[1]"], ["--near-text", "cue"], ["--match-rid", "F2"]):
                with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                    reader.main(args + conflict)
            self.assertEqual(path.read_bytes(), raw)
