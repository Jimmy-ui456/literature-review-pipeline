"""File-only confirmation paths never relax a standalone PDF check."""
from __future__ import annotations

from unittest import TestCase
from unittest.mock import Mock

from litsearch.models import Record
from litsearch.pdf_identity import pdf_identity_issue


class InventoryHeadingTests(TestCase):
    def setUp(self):
        self.doi = "10.1016/j.sample.2024.001234"
        self.title = "Comparison of A-α, TGFβ-1, β-catenin, and film methods"
        self.record = Record(title=self.title, doi=self.doi, journal="Sample Journal", volume="11",
                             year="2024", pages="1234", authors=["Lin, Shu", "Smith, Kim"])
        self.meta = {"/Title": self.title.encode().decode("latin-1"), "/doi": self.doi, "/Author": "Shu Lin",
                      "/Subject": f"Sample Journal, 11 (2024) 1234. doi:{self.doi}"}
        self.parts = ["Original article\nComparison of A-", " a", ", TGF", " b", "-1,", " b",
                      "-catenin, and ﬁlm methods\nShu Lin a, Kim Smith b\nAbstract\nhttps://doi.org/" + self.doi]
        name = "/ABCDEF+AdvPSMP13"
        self.symbol = {"/BaseFont": name, "/FontDescriptor": {"/FontName": name}, "/Subtype": "/Type1",
                       "/Encoding": "/WinAnsiEncoding"}
        self.alt = ("Original article\r\n" + self.title.replace("α", "a").replace("β", "b")
                    + "\r\nShu Lin, Kim Smith\r\nAbstract\r\nhttps://doi.org/" + self.doi)

    def check(self, *, metadata=None, parts=None, alt=None, symbol=None):
        from litsearch.access_paired_pdf import _symbol_heading

        runs = self.parts if parts is None else parts
        font = self.symbol if symbol is None else symbol
        page = Mock()

        def extract(*, visitor_text):
            for i, t in enumerate(runs):
                visitor_text(t, None, None, font if i % 2 else {"/BaseFont": "/Roman"}, 12)
            return "".join(runs)
        page.extract_text.side_effect = extract
        return _symbol_heading(self.record, metadata or self.meta, page, "".join(runs), self.alt if alt is None else alt)

    def test_requires_corresponding_symbol_runs_and_full_page_identity(self):
        self.assertTrue(pdf_identity_issue(self.record, "".join(self.parts), require_unique_doi=True))
        self.assertTrue(self.check())
        self.assertTrue(self.check(metadata={**self.meta, "/Title": self.title}))
        self.assertFalse(self.check(symbol={}))
        for field, value in (("/BaseFont", "/AAAAAA+Ordinary"), ("/FontDescriptor", {}), ("/ToUnicode", 1),
                             ("/Subtype", "/Type0"), ("/Encoding", "/OtherEncoding")):
            self.assertFalse(self.check(symbol={**self.symbol, field: value}))
        for key in self.meta:
            self.assertFalse(self.check(metadata={**self.meta, key: "wrong"}))
        for i, bad in ((1, " b"), (2, ", TGX"), (3, " a"), (4, "-2,"), (5, " y"),
                       (6, self.parts[6] + "\n10.1234/wrong"), (0, "Correction\n" + self.parts[0])):
            with self.subTest(i=i):
                self.assertFalse(self.check(parts=[*self.parts[:i], bad, *self.parts[i + 1:]]))
        for bad in (self.alt.replace("TGFb", "TGFa"), self.alt.replace("Shu Lin", "Ada Lin"),
                    self.alt.replace("Original article", "RETRACTED"), self.alt.replace(self.doi, "10.1234/other"),
                    self.alt + "\n10.1234/other", self.alt.replace("film", "films"), self.alt + "\n[[PAGE 2]]"):
            self.assertFalse(self.check(alt=bad))

    def test_only_after_a_matching_checksum_and_a_title_hold(self):
        import hashlib
        from unittest.mock import patch

        from litsearch.access_checks import AccessIssue, OpenFile, Reading
        from litsearch.access_pdf import paired_pdf
        from litsearch.pdf_identity import PDF_ISSUES
        from litsearch.table_crosscheck import OpeningIssue

        raw = b"%PDF-" + b"x" * 1024 + b"\n%%EOF"
        entry = OpenFile("https://example.invalid/test.pdf", hashlib.md5(raw, usedforsecurity=False).hexdigest())
        item = Reading("", "CC BY-NC-ND", "research-article", "https://creativecommons.org/licenses/by-nc-nd/4.0/")
        with patch("litsearch.access_pdf.check_opening", side_effect=OpeningIssue(PDF_ISSUES["title"])) as opening, \
             patch("litsearch.access_paired_pdf.paired_heading", return_value=True) as fallback:
            with self.assertRaises(AccessIssue):
                paired_pdf(raw + b"x", entry, self.record, item)
            fallback.assert_not_called()
            self.assertIn("希腊", paired_pdf(raw, entry, self.record, item)[0])
            for issue in ("conflicting_doi", "overlay", "notice", "supplement", "identifier"):
                opening.side_effect = OpeningIssue(PDF_ISSUES[issue])
                with self.assertRaises(AccessIssue):
                    paired_pdf(raw, entry, self.record, item)
            fallback.assert_called_once()


class BriefReportTests(TestCase):
    def setUp(self):
        self.doi = "10.17912/micropub.biology.012345"
        self.title = "An illustration of grouped graph learning."
        self.record = Record(title=self.title, doi=self.doi, volume="2024", journal="microPublication biology",
                             authors=["Rao N", "Lin YY"], standard_numbers=["2578-9430"], year="2024")
        self.first = (f"{self.title}\nNeha Rao1*, Yi Y. Lin2§\n1College of Examples\nAbstract\n"
                      "Body of the report.\n4/12/2024 - Open Access")
        self.last = (f"Citation: Rao N, Lin YY. 2024. {self.title} microPublication Biology.\n"
                     f"{self.doi}\n4/12/2024 - Open Access")

    def test_last_page_is_not_an_unbound_reference_list(self):
        from dataclasses import replace
        from litsearch.access_paired_pdf import _brief_report

        self.assertTrue(_brief_report(self.record, self.first, self.last))
        self.assertTrue(_brief_report(self.record, self.first.replace("1*", " 1* ").replace("2§", " 2§"),
                                      self.last.replace(". microPublication", ". . microPublication")))
        for s in ("Correction\n" + self.first, self.first.replace("Lin", "Lee"),
                  self.first.replace("Neha", "Ada"), self.first.replace("Lin2", "Lin2, Ada Jones3"),
                  self.first.replace("Abstract", "Other"), self.first.replace("4/12", "4/13"),
                  self.first + "\n10.1234/other", "Supporting information\n" + self.first):
            self.assertFalse(_brief_report(self.record, s, self.last))
        for s in (self.last.replace("Citation:", "Reference:"), self.last.replace("Lin YY", "Li Y"),
                  self.last.replace("grouped", "other"), self.last.replace(".012345", ".012346"),
                  self.last + "\nCitation: " + self.doi, "10.1234/other\n" + self.last, "Reference to " + self.last,
                  self.last.replace("2024.", "2023."), self.last.replace("Biology", "Physics"), "References\n" + self.last,
                  self.last.replace("4/12", "5/20"), "RETRACTED\n" + self.last, self.last + "\nunrelated"):
            self.assertFalse(_brief_report(self.record, self.first, s))
        for changes in (dict(standard_numbers=[]), dict(volume="2023"), dict(authors=[]),
                        dict(journal="Other"), dict(doi="10.1234/other")):
            self.assertFalse(_brief_report(replace(self.record, **changes), self.first, self.last))
