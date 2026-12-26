"""Reading a bibliography must not turn its numbers into body citations."""
import importlib.util
from pathlib import Path
import tempfile
import unittest
from xml.sax.saxutils import escape
from zipfile import ZipFile

from litsearch.claim_links import audit
from litsearch.engineering import digest, document_paragraphs, split_document
from litsearch.synthesis_sources import load_catalog
from litsearch_zotero.dynamic_citations import W, convert, prepare, scan
from tests.extensions.test_dynamic_citations import item
from tests.synthesis_fixture import fixture
from tests.test_claim_links import CLAIM, DOI


SECOND = DOI + "-second"
FIRST_LINE = f"[1] {DOI}"
SECOND_LINE = f"[2] {SECOND}"


def write_docx(path, paragraphs, control="br"):
    parts = []
    for text in paragraphs:
        content = escape(text).replace("\n", f"</w:t><w:{control}/><w:t>")
        parts.append(f"<w:p><w:r><w:t>{content}</w:t></w:r></w:p>")
    xml = f'<w:document xmlns:w="{W}"><w:body>{"".join(parts)}<w:sectPr/></w:body></w:document>'
    with ZipFile(path, "w") as archive:
        archive.writestr("word/document.xml", xml)
        archive.writestr("[Content_Types].xml",
                         '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"/>')
        archive.writestr("_rels/.rels",
                         '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"/>')


class WordReferenceLinesTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.path = self.root / "document.docx"

    def test_body_and_each_numbered_reference_have_the_same_identity_after_hard_breaks(self):
        catalog = load_catalog([fixture(self.root / "first"),
                                fixture(self.root / "second", title="Second machine learning study", doi=SECOND)])
        body = [CLAIM + " [1]", CLAIM + " [2]"]
        for tag in ("br", "cr"):
            for heading in ("References", "参考文献", "Bibliography"):
                for paragraphs in ([*body, heading, FIRST_LINE, SECOND_LINE],
                                   [*body, heading, FIRST_LINE + "\n" + SECOND_LINE],
                                   [*body, heading + "\n" + FIRST_LINE, SECOND_LINE],
                                   [body[0], "\n".join([body[1], heading, FIRST_LINE, SECOND_LINE])]):
                    with self.subTest(tag=tag, paragraphs=paragraphs):
                        write_docx(self.path, paragraphs, tag)
                        self.assertEqual(split_document(document_paragraphs(self.path)),
                                         (body, {"1": DOI, "2": SECOND}, []))
                        result = audit(self.path, catalog)
                        self.assertEqual(result["counts"], {"matched": 2, "needs_review": 0, "unassessed": 0})
                        self.assertEqual(len(result["claim_index"]), 2)

    def test_an_ordinary_break_is_not_a_paragraph_boundary_or_a_bibliography(self):
        text = "References to the model\nare discussed in detail [1]."
        write_docx(self.path, [text, "References", FIRST_LINE + "\ncontinuation\n" + SECOND_LINE])
        self.assertEqual(split_document(document_paragraphs(self.path)),
                         ([text], {"1": DOI + " continuation", "2": SECOND}, []))

    @unittest.skipUnless(importlib.util.find_spec("lxml"), "optional citations dependencies not installed")
    def test_scan_keeps_the_leading_body_but_conversion_never_replaces_a_mixed_paragraph(self):
        for lines in (["Example [1].", "References\n" + FIRST_LINE],
                      ["Example [1].\nReferences", FIRST_LINE],
                      ["Example [1].\nReferences\n" + FIRST_LINE],
                      ["Example [1].", "References", FIRST_LINE, "References", SECOND_LINE]):
            with self.subTest(lines=lines):
                write_docx(self.path, lines)
                info = scan(self.path)
                self.assertTrue(info["existing_bibliography"])
                self.assertEqual(info["unresolved_numeric"], ["[1]"])
                plan = prepare(self.path, [item(DOI)], references={"1": DOI})
                before = digest(self.path)
                out = self.path.with_name(f"{before[:16]}.docx")
                with self.assertRaisesRegex(ValueError, "separate.*paragraph"):
                    convert(plan, out, replace_bibliography=True)
                self.assertFalse(out.exists())
                self.assertEqual(digest(self.path), before)

    @unittest.skipUnless(importlib.util.find_spec("lxml"), "optional citations dependencies not installed")
    def test_a_heading_in_a_table_is_detected_but_never_used_to_remove_body_paragraphs(self):
        write_docx(self.path, ["Example [1].", "References", FIRST_LINE])
        with ZipFile(self.path) as archive:
            members = {name: archive.read(name) for name in archive.namelist()}
        heading = b"<w:p><w:r><w:t>References</w:t></w:r></w:p>"
        members["word/document.xml"] = members["word/document.xml"].replace(
            heading, b"<w:tbl><w:tr><w:tc>" + heading + b"</w:tc></w:tr></w:tbl>")
        with ZipFile(self.path, "w") as archive:
            for name, contents in members.items():
                archive.writestr(name, contents)
        plan = prepare(self.path, [item(DOI)], references={"1": DOI})
        self.assertTrue(plan["existing_bibliography"])
        out = self.root / "unsafe.docx"
        with self.assertRaisesRegex(ValueError, "separate.*paragraph"):
            convert(plan, out, replace_bibliography=True)
        self.assertFalse(out.exists())

    @unittest.skipUnless(importlib.util.find_spec("lxml"), "optional citations dependencies not installed")
    def test_a_separate_heading_allows_explicit_replacement_of_a_multiline_list(self):
        write_docx(self.path, ["Example [1].", "References", FIRST_LINE + "\n" + SECOND_LINE])
        plan = prepare(self.path, [item(DOI)], references={"1": DOI})
        self.assertEqual(len(plan["groups"]), 1)
        output = self.root / "out.docx"
        self.assertTrue(convert(plan, output, replace_bibliography=True)["structural_valid"])
        self.assertNotIn(SECOND_LINE, "\n".join(document_paragraphs(output)))
