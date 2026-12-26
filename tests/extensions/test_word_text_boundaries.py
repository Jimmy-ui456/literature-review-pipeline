"""Visible Word controls must not create a new value, number or DOI."""
import importlib.util
from pathlib import Path
import tempfile
import unittest
from zipfile import ZipFile

from litsearch.claim_links import audit
from litsearch.engineering import document_paragraphs
from litsearch.synthesis_sources import load_catalog
from litsearch_zotero.dynamic_citations import (
    W, _verify_root, convert, document_root, paragraph_text, prepare, scan, xml_bytes, xml_module,
)
from tests.extensions.test_dynamic_citations import docx, item
from tests.synthesis_fixture import fixture
from tests.test_claim_links import CLAIM, DOI


CONTROLS = {"tab": "\t", "ptab": "\t", "br": "\n", "cr": "\n"}


class WordTextTests(unittest.TestCase):
    def test_split_values_are_not_joined_by_the_draft_reader(self):
        with tempfile.TemporaryDirectory() as tmp:
            catalog = load_catalog([fixture(Path(tmp) / "ml")])
            path = Path(tmp) / "draft.docx"
            for tag, expected in {**CONTROLS, "lastRenderedPageBreak": "", "style": ""}.items():
                with self.subTest(tag=tag):
                    control = ("</w:r><w:r><w:rPr><w:i/></w:rPr>" if tag == "style" else f"<w:{tag}/>")
                    text = CLAIM.replace("82", f"8</w:t>{control}<w:t>2")
                    xml = (f'<w:document xmlns:w="{W}"><w:body><w:p>'
                           '<w:pPr><w:tabs><w:tab w:val="left" w:pos="720"/></w:tabs></w:pPr>'
                           f'<w:r><w:t>{text} [1]</w:t></w:r></w:p>'
                           '<w:p><w:r><w:t>References</w:t></w:r></w:p>'
                           f'<w:p><w:r><w:t>[1] {DOI}</w:t></w:r></w:p></w:body></w:document>')
                    with ZipFile(path, "w") as archive:
                        archive.writestr("word/document.xml", xml)
                    self.assertEqual(document_paragraphs(path)[0], CLAIM.replace("82", f"8{expected}2") + " [1]")
                    report = audit(path, catalog)
                    self.assertEqual(report["counts"]["matched"], 0 if expected else 1)
                    self.assertEqual(report["counts"]["needs_review"], 1 if expected else 0)


@unittest.skipUnless(importlib.util.find_spec("lxml"), "optional citations dependencies not installed")
class WordFieldTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.source = Path(tmp.name) / "before.docx"
        self.output = Path(tmp.name) / "after.docx"

    def insert_control(self, tag, fragments):
        docx(self.source, fragments)
        root = document_root(self.source)
        p = root.find(f".//{{{W}}}p")
        control = xml_module().Element(f"{{{W}}}r")
        xml_module().SubElement(control, f"{{{W}}}{tag}")
        p.insert(1, control)
        with ZipFile(self.source) as archive:
            parts = {name: archive.read(name) for name in archive.namelist()}
        parts["word/document.xml"] = xml_bytes(root)
        with ZipFile(self.source, "w") as archive:
            for name, content in parts.items():
                archive.writestr(name, content)
        return root

    def test_citation_split_in_the_middle_of_a_number_is_never_mapped(self):
        for tag in CONTROLS:
            with self.subTest(tag=tag):
                root = self.insert_control(tag, ["Text [1", "2]."])
                with self.assertRaises(ValueError):
                    scan(self.source, {"12": DOI})
                candidate, = _verify_root(root)["candidate_static_numbers"]
                self.assertFalse(candidate["syntax_valid"])
                self.assertEqual(candidate["numbers"], [])

    def test_offsets_preserve_controls_before_the_target_run(self):
        for tag, expected in CONTROLS.items():
            with self.subTest(tag=tag):
                self.insert_control(tag, ["Before", "a [DOI: 10.1000/test] after."])
                plan = prepare(self.source, [item()])
                self.assertEqual(plan["groups"][0]["start"], len("Before" + expected + "a "))
                out = self.output.with_name(f"{tag}.docx")
                self.assertTrue(convert(plan, out)["structural_valid"])
                p = document_root(out).find(f".//{{{W}}}p")
                self.assertEqual(paragraph_text(p), f"Before{expected}a [1] after.")
                self.assertEqual(len(p.findall(f".//{{{W}}}{tag}")), 1)
                field_run = p.find(f".//{{{W}}}fldChar").getparent()
                self.assertIsNotNone(field_run.find(f"{{{W}}}rPr/{{{W}}}i"))

    def test_visible_hyphen_and_controls_cannot_forge_a_doi(self):
        for tag, expected in {**CONTROLS, "noBreakHyphen": "\u2011"}.items():
            with self.subTest(tag=tag):
                self.insert_control(tag, ["[DOI: 10.1000/te", "st]"])
                self.assertEqual(document_paragraphs(self.source), [f"[DOI: 10.1000/te{expected}st]"])
                if tag in CONTROLS:
                    with self.assertRaisesRegex(ValueError, "Unexpected text" if expected == "\t" else "No explicit DOI"):
                        prepare(self.source, [item()])
                else:
                    self.assertFalse(prepare(self.source, [item()])["ready"])

    def test_dynamic_display_cannot_match_a_number_across_a_break(self):
        docx(self.source, ["[DOI: 10.1000/test]"])
        convert(prepare(self.source, [item()]), self.output)
        for tag in (*CONTROLS, "lastRenderedPageBreak"):
            with self.subTest(tag=tag):
                root = document_root(self.output)
                texts = root.findall(f".//{{{W}}}t")
                citation = next(t for t in texts if t.text == "[1]")
                bibliography = next(t for t in texts if "Zotero Refresh" in t.text)
                bibliography.text = "[12] DOI: 10.1000/test"
                citation.text = "[1"
                run = citation.getparent()
                xml_module().SubElement(run, f"{{{W}}}{tag}")
                xml_module().SubElement(run, f"{{{W}}}t").text = "2]"
                result = _verify_root(root)
                self.assertEqual(result["numeric_correspondence_verified"], tag == "lastRenderedPageBreak")
