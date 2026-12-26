"""A replacement bibliography must not consume another section."""
import importlib.util
from pathlib import Path
import tempfile
import unittest
from zipfile import ZipFile

from litsearch_zotero.dynamic_citations import (
    W, convert, document_root, paragraph_text, prepare, sha256, text_run, xml_bytes, xml_module,
)
from tests.extensions.test_dynamic_citations import docx, item


@unittest.skipUnless(importlib.util.find_spec("lxml"), "optional citations dependencies not installed")
class WordBibliographyTailTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.source = Path(tmp.name) / "original.docx"
        self.out = Path(tmp.name) / "result.docx"

    def make_plan(self, line, *, separator="p", outline_level=None):
        docx(self.source)
        root = document_root(self.source)
        body = root.find(f"{{{W}}}body")
        et = xml_module()

        def paragraph(text):
            p = et.Element(f"{{{W}}}p")
            p.append(text_run(text))
            body.insert(len(body) - 1, p)
            return p

        paragraph("References")
        p = paragraph("[1] Synthetic entry.")
        if separator == "p":
            p = paragraph(line)
        else:
            et.SubElement(et.SubElement(p, f"{{{W}}}r"), f"{{{W}}}{separator}")
            p.append(text_run(line))
        if outline_level is not None:
            props = et.Element(f"{{{W}}}pPr")
            et.SubElement(props, f"{{{W}}}outlineLvl").set(f"{{{W}}}val", str(outline_level))
            p.insert(0, props)
        with ZipFile(self.source) as archive:
            members = {name: archive.read(name) for name in archive.namelist()}
        members["word/document.xml"] = xml_bytes(root)
        with ZipFile(self.source, "w") as archive:
            for name, contents in members.items():
                archive.writestr(name, contents)
        return prepare(self.source, [item()])

    def assert_protected(self, plan):
        before = sha256(self.source)
        out = self.out.with_name(f"protected-{before[:16]}.docx")
        self.assertFalse(out.exists())
        with self.assertRaisesRegex(ValueError, "another section"):
            convert(plan, out, replace_bibliography=True)
        self.assertEqual(sha256(self.source), before)
        self.assertFalse(out.exists())

    def test_visible_line_breaks_cannot_hide_an_unstyled_section(self):
        for line in ("Acknowledgments", "Acknowledgements", "Acknowledgment: We thank the reviewers.",
                     "APPENDIX A", "Appendices", "Supplementary information", "Supplemental material",
                     "Supporting Information", "致谢", "附录A", "补充材料"):
            for separator in ("p", "br", "cr"):
                with self.subTest(line=line, separator=separator):
                    self.assert_protected(self.make_plan("  " + line, separator=separator))

    def test_custom_heading_with_an_outline_level_is_protected(self):
        for level in (0, 4, 8):
            with self.subTest(level=level):
                self.assert_protected(self.make_plan("Extra analysis", outline_level=level))

    def test_numbered_titles_and_regular_reference_continuations_remain_replaceable(self):
        for index, (text, separator) in enumerate((("[2] Acknowledgments in articles.", "br"),
                                                   ("Journal of Supplementary Research.", "cr"),
                                                   ("[2] 附录与原始数据。", "p"))):
            with self.subTest(text=text):
                plan = self.make_plan(text, separator=separator, outline_level=9)
                before = sha256(self.source)
                with self.assertRaisesRegex(ValueError, "Existing reference list"):
                    convert(plan, self.out)
                out = self.out.with_name(f"ok-{index}.docx")
                self.assertTrue(convert(plan, out, replace_bibliography=True)["structural_valid"])
                self.assertNotIn("Synthetic entry.", paragraph_text(document_root(out)))
                self.assertEqual(sha256(self.source), before)
