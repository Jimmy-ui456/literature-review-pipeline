"""Interchange files must contain only the reviewed bibliography."""
from __future__ import annotations

import copy
import json
import re
import tempfile
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path

from litsearch.evidence import write_review_bundle
from tests.test_publication_outputs import _approved_fixture


class ReferenceExports(unittest.TestCase):
    def test_thesis_does_not_require_guessing_the_degree(self):
        sample, = self.approved
        self.approved = [dict(sample, publication_types=[kind], doi=f"10.5555/demo-{i}", publisher="Test University")
                         for i, kind in enumerate(("dissertation", "Master's Thesis", "PhD Thesis"))]
        root, ris, bib = self.write()
        self.assertEqual([(t.get("name"), t.text) for t in root.findall(".//ref-type")], [("Thesis", "32")] * 3)
        self.assertEqual([r.findtext("work-type") for r in root.findall(".//record")],
                         [None, "Master's Thesis", "PhD Thesis"])
        self.assertEqual(re.findall(r"^TY  - (.+)$", ris, re.M), ["THES"] * 3)
        self.assertEqual(re.findall(r"^M3  - (.+)$", ris, re.M), ["Master's Thesis", "PhD Thesis"])
        self.assertEqual(re.findall(r"^@([a-z]+)\{", bib, re.M), ["misc", "mastersthesis", "phdthesis"])
        self.assertIn("type = {Thesis}", bib.split("\n\n")[0])
        self.assertEqual(bib.count("school = {Test University}"), 2)

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.out = Path(folder.name)
        self.topic, self.records, self.approved = _approved_fixture()
        self.approved[0].update(
            title="光纤 A & B < 10²% — Ω", year="2025", authors=["王, 明", "de la Cruz, Ana"],
            journal="Optics & Signals", publication_types=["Journal Article", "Review"],
            volume="3", issue="7", pages="S10–S22", doi="10.1234/demo_abc#2%3&x",
            pmid="1234567", pdf_file="DO_NOT_SHARE_PATH", url="https://example.invalid/?secret=FORBIDDEN",
        )

    def write(self):
        before = copy.deepcopy(self.approved)
        write_review_bundle(self.out, self.records, self.topic, self.approved)
        self.assertEqual(json.loads((self.out / "review_ready.json").read_bytes()), before)
        self.assertEqual(self.approved, before)
        files = [self.out / ("review_references." + suffix) for suffix in ("xml", "ris", "bib")]
        xml, ris, bib = [path.read_text(encoding="utf-8") for path in files]
        for text in (xml, ris, bib):
            for restricted in ("SYNTHETIC_PENDING_ONLY_TITLE", "Test reviewer", "SYNTHETIC_SOURCE_QUOTE",
                               "SYNTHETIC_EVIDENCE", "DO_NOT_SHARE_PATH", "FORBIDDEN", "SYNTHETIC_CONTEXT"):
                self.assertNotIn(restricted, text)
        return ET.fromstring(xml), ris, bib

    def test_journal_fields_and_machine_identifiers(self):
        tree, ris, bib = self.write()
        self.assertEqual(tree.tag, "xml")
        self.assertEqual(len(tree.findall("./records/record")), 1)
        rec = tree.find("./records/record")
        self.assertEqual(rec.findtext("ref-type"), "17")
        self.assertEqual(rec.find("ref-type").attrib, {"name": "Journal Article"})
        self.assertEqual([a.text for a in rec.findall("contributors/authors/author")], self.approved[0]["authors"])
        self.assertEqual(rec.findtext("titles/title"), self.approved[0]["title"])
        self.assertEqual(rec.findtext("titles/secondary-title"), "Optics & Signals")
        self.assertEqual(rec.findtext("periodical/full-title"), "Optics & Signals")
        self.assertEqual(rec.findtext("dates/year"), "2025")
        self.assertEqual(rec.findtext("volume"), "3")
        self.assertEqual(rec.findtext("number"), "7")
        self.assertEqual(rec.findtext("pages"), "S10–S22")
        self.assertEqual(rec.findtext("electronic-resource-num"), self.approved[0]["doi"])
        self.assertEqual(rec.findtext("accession-num"), "PMID: 1234567")
        self.assertEqual(rec.findtext("urls/web-urls/url"), "https://doi.org/10.1234/demo_abc%232%253%26x")
        key = rec.findtext("label")
        self.assertRegex(key, r"^LS[A-F0-9]{16}$")
        self.assertIn("@article{" + key + ",", bib)
        self.assertIn("author = {王, 明 and de la Cruz, Ana}", bib)
        self.assertIn(r"title = {{光纤 A \& B < 10²\% — Ω}}", bib)
        self.assertIn("pages = {S10--S22}", bib)
        self.assertIn("doi = {10.1234/demo_abc#2%3&x}", bib)
        for field in ("TY  - JOUR", "TI  - 光纤 A & B < 10²% — Ω", "AU  - 王, 明", "AU  - de la Cruz, Ana",
                      "JO  - Optics & Signals", "VL  - 3", "IS  - 7", "SP  - S10", "EP  - S22",
                      "DO  - 10.1234/demo_abc#2%3&x", "AN  - PMID: 1234567", "ER  - "):
            self.assertIn(field, ris.splitlines())
        self.assertNotIn(b"\r\r\n", (self.out / "review_references.ris").read_bytes())

    def test_empty_review_has_no_citations(self):
        self.approved.clear()
        tree, ris, bib = self.write()
        self.assertIsNotNone(tree.find("records"))
        self.assertEqual(tree.findall(".//record"), [])
        self.assertEqual((ris, bib), ("", ""))

    def test_non_journal_types_and_stable_distinct_keys(self):
        first = self.approved.pop()
        types = [
            ("book", "Book", "BOOK", "book"), ("book-chapter", "Book Section", "CHAP", "incollection"),
            ("proceedings-article", "Conference Paper", "CPAPER", "inproceedings"),
            ("posted-content", "Generic", "GEN", "misc"), ("", "Generic", "GEN", "misc"),
        ]
        for i, (kind, *_rest) in enumerate(types):
            self.approved.append(dict(first, publication_types=[kind], doi=f"10.1234/synthetic-{i}",
                                      journal="会议论文集" if i in (1, 2) else "", pages="e105", pmid=""))
        root, ris, bib = self.write()
        labels = [r.text for r in root.findall(".//label")]
        self.assertEqual(len(set(labels)), len(types))
        self.assertEqual([r.get("name") for r in root.findall(".//ref-type")], [t[1] for t in types])
        self.assertEqual(re.findall(r"^TY  - (\w+)", ris, re.M), [t[2] for t in types])
        self.assertEqual(re.findall(r"^@([a-z]+)\{", bib, re.M), [t[3] for t in types])
        self.assertEqual(bib.count("booktitle = {会议论文集}"), 2)
        self.assertNotIn("EP  - ", ris)
        self.approved.reverse()
        self.assertEqual([r.text for r in self.write()[0].findall(".//label")], labels[::-1])

    def test_text_and_control_characters_cannot_insert_records_or_active_tex(self):
        self.approved[0].update(
            title="Zero\x00 <node/> \r\nER  - \u2028TY  - BOOK\n}\\input{unsafe} @misc{bad,",
            authors=["Research and Development,", "Line\nAU  - Fake", "Lee, A."],
            doi="10.1234/synthetic}\\input{bad", pages="e1-e8, e12", year="",
        )
        root, ris, bib = self.write()
        self.assertIsNone(root.find(".//node"))
        self.assertEqual(len(root.findall(".//record")), 1)
        self.assertEqual(len(re.findall(r"^TY  - ", ris, re.M)), 1)
        self.assertEqual(len(re.findall(r"^AU  - ", ris, re.M)), 3)
        self.assertNotIn(r"\input", bib)
        self.assertIn("{Research and Development}", bib)
        self.assertIn("SP  - e1-e8, e12", ris)
        self.assertNotIn("PY  - ", ris)
        self.assertNotIn("year = ", bib)
        self.assertNotIn("EP  - ", ris)

    def test_unpaired_braces_do_not_break_bibtex_record_boundaries(self):
        self.approved.append(dict(self.approved[0], doi="10.1234/other"))
        self.approved[0].update(title="Literal { in title", authors=["A }}} B"])
        _, _, bib = self.write()
        self.assertIn(r"Literal \textbraceleft{} in title", bib)
        self.assertIn(r"A \textbraceright{}\textbraceright{}\textbraceright{} B", bib)
        for record in bib.strip().split("\n\n"):
            self.assertEqual(record.count("{"), record.count("}"))

    def test_book_publisher_and_isbn_multiple_editions_keep_their_distinct_numbers(self):
        self.approved[0].update(publication_types=["book"], publisher="Optics & Design",
                                standard_numbers=["ISBN: 978-0-306-40615-7", "9780306406157", "0-306-40615-2"],
                                article_number="PRIVATE-321")
        root, ris, bib = self.write()
        self.assertEqual(root.findtext(".//publisher"), "Optics & Design")
        self.assertEqual(root.findtext(".//isbn"), "978-0-306-40615-7; 0-306-40615-2")
        self.assertIn("SN  - 978-0-306-40615-7; 0-306-40615-2", ris)
        self.assertIn(r"publisher = {Optics \& Design}", bib)
        self.assertIn("isbn = {978-0-306-40615-7; 0-306-40615-2}", bib)
        self.assertNotIn("PRIVATE", ris + bib + ET.tostring(root, encoding="unicode"))

    def test_ris_preserves_issue_when_reader_uses_last_number_like_tag(self):
        self.approved[0].update(issue="14", article_number="e791")
        _, ris, _ = self.write()
        self.assertLess(ris.index("C7  - e791"), ris.index("IS  - 14"))

    def test_review_exchange_files_omit_custom_article_paths(self):
        self.approved[0].update(article_number="DO_NOT_SHARE_PATH/extra23.pdf")
        root, ris, bib = self.write()
        self.assertIsNone(root.find(".//custom7"))
        self.assertNotIn("C7  - ", ris)
        self.assertNotIn("eid = ", bib)

    def test_epmc_initials_are_not_lost_when_first_name_is_missing(self):
        from litsearch.verification import _author_parts
        names = ["Jones AJ", "Li H", "Optics Team"]
        fields = [{"lastName": "Jones", "initials": "AJ"}, {"lastName": "Li"}, {"collectiveName": "Optics Team"}]
        parts = _author_parts({"authorList": {"author": fields}}, "europepmc", names)
        self.approved[0].update(authors=names, author_parts=parts)
        root, _, _ = self.write()
        self.assertEqual([a.text for a in root.findall(".//author")], ["Jones, AJ", "Li H", "Optics Team,"])


if __name__ == "__main__":
    unittest.main()
