"""Malformed Word fields must never become trusted static references."""
from copy import deepcopy
import importlib.util
from pathlib import Path
import tempfile
import unittest
from zipfile import ZipFile

from litsearch.claim_links import audit
from litsearch.synthesis_sources import load_catalog
from litsearch_zotero.dynamic_citations import (
    W, _verify_root, convert, document_root, field_runs, prepare, scan, text_run, verify, xml_bytes, xml_module,
)
from tests.extensions import test_citation_skill_boundaries as boundaries
from tests.extensions.test_dynamic_citations import docx, item
from tests.synthesis_fixture import fixture
from tests.test_claim_links import CLAIM, DOI


@unittest.skipUnless(importlib.util.find_spec("lxml"), "optional citations dependencies not installed")
class WordCitationFieldTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.path = self.root / "draft.docx"
        self.et = xml_module()

    def write(self, document, other=None):
        with ZipFile(self.path, "w") as archive:
            archive.writestr("word/document.xml", xml_bytes(document))
            if other is not None:
                archive.writestr("word/endnotes.xml", xml_bytes(other))

    def test_case_and_run_splits_do_not_hide_existing_fields_from_either_conversion_step(self):
        for code in ("addIN zoTero_item CSL_CITATION {}", "ADDIN en.cite synthetic"):
            with self.subTest(code=code):
                docx(self.path)
                plan = prepare(self.path, [item()])
                document = document_root(self.path)
                runs = field_runs(code, "(Example)")
                first = runs[1].find(f"{{{W}}}instrText")
                extra = deepcopy(runs[1])
                extra.find(f"{{{W}}}instrText").text = first.text[10:]
                first.text = first.text[:10]
                document.find(f".//{{{W}}}p").extend([*runs[:2], extra, *runs[2:]])
                self.write(document)
                self.assertIn(code, "".join(scan(self.path)["existing_fields"]))
                with self.assertRaisesRegex(ValueError, "already contains citation fields"):
                    prepare(self.path, [item()])
                plan.update(scan(self.path))
                output = self.root / "converted.docx"
                with self.assertRaisesRegex(ValueError, "existing-field"):
                    convert(plan, output)
                self.assertFalse(output.exists())

    def test_visible_numbers_in_malformed_fields_are_not_accepted_as_static_matches(self):
        catalog = load_catalog([fixture(self.root / "ml")])
        for command in ("ADDIN zotero_item invalid", "ADDIN ZoTeRo_Unknown", "Addin en.Cite invalid"):
            with self.subTest(command=command):
                docx(self.path, [CLAIM])
                document = document_root(self.path)
                body = document.find(f"{{{W}}}body")
                body.find(f"{{{W}}}p").extend(field_runs(command, "[1]"))
                for line in ("References", "[1] " + DOI):
                    self.et.SubElement(body, f"{{{W}}}p").append(text_run(line))
                self.write(document)
                report = audit(self.path, catalog)
                row, = report["sentences"]
                self.assertIn("word_fields_uncertain", row["issues"])
                self.assertFalse(row["claim_ids"])
                self.assertFalse(report["claim_index"])

    def test_simple_lowercase_field_cannot_be_hidden_by_a_verified_subset(self):
        document, body = boundaries.CitationSkillBoundaryTests().document()
        self.assertTrue(_verify_root(document)["numeric_correspondence_verified"])
        p = self.et.SubElement(body, f"{{{W}}}p")
        simple = self.et.SubElement(p, f"{{{W}}}fldSimple")
        simple.set(f"{{{W}}}instr", "ADDIN zotero_item unsupported")
        simple.append(text_run("[99]"))
        check = _verify_root(document)
        self.assertFalse(check["numeric_correspondence_verified"])
        self.assertIn("unsupported_simple_zotero_fields", check["errors"])

    def test_main_and_auxiliary_coverage_retain_their_distinct_scopes(self):
        document, body = boundaries.CitationSkillBoundaryTests().document()
        p = self.et.SubElement(body, f"{{{W}}}p")
        p.extend(field_runs("PAGE", "3"))
        p.extend(field_runs('HYPERLINK "https://example.org/open.cite"', "Link"))
        self.assertFalse(_verify_root(document)["coverage_warnings"])
        p.extend(field_runs("ADDIN en.cite source", "[2]"))
        extra = self.et.Element(f"{{{W}}}endnotes", nsmap={"w": W})
        note = self.et.SubElement(extra, f"{{{W}}}endnote")
        note.extend(field_runs("ADDIN zoTero_item", "[3]"))
        note.extend(field_runs("ADDIN en.cite source", "[4]"))
        self.write(document, extra)
        result = verify(self.path)
        self.assertTrue(result["numeric_correspondence_verified"])
        self.assertIn("endnote_fields_outside_zotero_scope", result["coverage_warnings"])
        self.assertEqual(result["auxiliary_citation_parts"], [
            {"part": "word/endnotes.xml", "field_types": ["zotero", "endnote"]}])
