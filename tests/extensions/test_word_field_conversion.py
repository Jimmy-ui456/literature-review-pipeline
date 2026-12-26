"""A field result must not acquire a nested Zotero citation on conversion."""
import importlib.util
from pathlib import Path
import tempfile
import unittest
from zipfile import ZipFile

from litsearch_zotero.dynamic_citations import (
    NS, W, convert, document_root, field_runs, prepare, scan, sha256, text_run, xml_bytes, xml_module,
)
from tests.extensions.test_dynamic_citations import docx, item


@unittest.skipUnless(importlib.util.find_spec("lxml"), "optional citations dependencies not installed")
class WordFieldConversionTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.source = Path(temp.name) / "draft.docx"
        self.out = Path(temp.name) / "converted.docx"
        self.refs = {"1": "10.1000/test"}

    def write(self, *paragraphs):
        docx(self.source, ["Start "])
        root = document_root(self.source)
        body = root.find(f"{{{W}}}body")
        for i, nodes in enumerate(paragraphs):
            if not i:
                p = body[0]
            else:
                p = xml_module().Element(f"{{{W}}}p")
                body.insert(i, p)
            p.extend(nodes)
        with ZipFile(self.source) as archive:
            parts = {name: archive.read(name) for name in archive.namelist()}
        parts["word/document.xml"] = xml_bytes(root)
        with ZipFile(self.source, "w") as archive:
            for name, value in parts.items():
                archive.writestr(name, value)

    def test_planning_and_conversion_both_check_the_actual_field_range(self):
        for marker in ("[1]", "[DOI: 10.1000/test]"):
            self.write([text_run(marker)])
            plan = prepare(self.source, [item()], references=self.refs)
            for code in ("PAGE", "REF _Ref123", "SEQ Figure"):
                for kind in ("whole", "part", "cross", "simple", "nested"):
                    with self.subTest(marker=marker, code=code, kind=kind):
                        runs = field_runs(code, marker)
                        if kind == "part":
                            self.write([text_run("["), *field_runs(code, marker[1:-1]), text_run("]")])
                        elif kind == "cross":
                            self.write(runs[:3], runs[3:])
                        elif kind == "simple":
                            simple = xml_module().Element(f"{{{W}}}fldSimple")
                            simple.set(f"{{{W}}}instr", code)
                            simple.append(text_run(marker))
                            self.write([simple])
                        elif kind == "nested":
                            self.write([*runs[:3], *field_runs("REF other", marker), runs[-1]])
                        else:
                            self.write(runs)
                        before = sha256(self.source)
                        inventory = scan(self.source, self.refs)
                        self.assertEqual([g["original"] for g in inventory["groups"]], [marker])
                        with self.assertRaisesRegex(ValueError, "Word field"):
                            prepare(self.source, [item()], references=self.refs)
                        with self.assertRaisesRegex(ValueError, "Word field"):
                            convert({**plan, **inventory}, self.out)
                        self.assertFalse(self.out.exists())
                        self.assertEqual(sha256(self.source), before)

    def test_unrelated_fields_remain_in_place_around_static_markers(self):
        tab = xml_module().Element(f"{{{W}}}r")
        xml_module().SubElement(tab, f"{{{W}}}tab")
        self.write([*field_runs("PAGE", "3"), tab, text_run("[1]"), *field_runs("REF _Ref123", "4")])
        before = sha256(self.source)
        plan = prepare(self.source, [item()], references=self.refs)
        self.assertTrue(convert(plan, self.out)["structural_valid"])
        self.assertEqual(sha256(self.source), before)
        codes = document_root(self.out).xpath("//w:instrText/text()", namespaces=NS)
        self.assertEqual(codes[0].strip(), "PAGE")
        self.assertTrue(codes[1].strip().startswith("ADDIN ZOTERO_ITEM "))
        self.assertEqual(codes[2].strip(), "REF _Ref123")

    def test_existing_citation_takes_precedence_over_ordinary_field_warning(self):
        self.write([text_run("[1]")])
        plan = prepare(self.source, [item()], references=self.refs)
        for code in ("ADDIN EN.CITE synthetic", "ADDIN ZOTERO_ITEM synthetic"):
            with self.subTest(code=code):
                self.write([*field_runs("PAGE", "[1]"), *field_runs(code, "[1]")])
                before = sha256(self.source)
                inventory = scan(self.source, self.refs)
                self.assertIn(code, "".join(inventory["existing_fields"]))
                with self.assertRaisesRegex(ValueError, "already contains citation fields"):
                    prepare(self.source, [item()], references=self.refs)
                with self.assertRaisesRegex(ValueError, "existing-field"):
                    convert({**plan, **inventory}, self.out)
                self.assertFalse(self.out.exists())
                self.assertEqual(sha256(self.source), before)
