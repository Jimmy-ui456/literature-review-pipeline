"""A matched XML is useful even when its optional PDF is held for review."""
from __future__ import annotations

import hashlib
import importlib.util
import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import Mock, patch

from litsearch.models import Record
from litsearch.net import NetworkError
from litsearch.open_access import article_body, main, retrieve
from tests.test_access_integrity import object_url, response
from tests.test_open_access import DOI, PMC, TITLE, XML, manifest
from tests.test_pdf_regions import make_pdf


def printed(doi=DOI, title=TITLE, extra=""):
    def page(p):
        p.setFont("Helvetica", 10)
        p.drawString(32, 695, title)
        p.drawString(32, 670, "DOI: " + doi)
        p.drawString(32, 645, extra)
        for i in range(12):
            p.drawString(32, 600 - i * 22, "Readings and measured values from published instruments. " * 2)
    return make_pdf([page])


class ReadingWithPdfTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.record = Record(TITLE, doi=DOI, pmcid=PMC)

    def pair(self, pdf, *, checksum=None, xml=XML, raw=None, include=True, available=True):
        client = Mock()
        item = manifest()
        item["xml_url"] = object_url("xml", xml)
        if available:
            item["pdf_url"] = object_url("pdf", pdf if checksum is None else checksum)
        else:
            del item["pdf_url"]
        client.get_json.return_value = item
        client.request.side_effect = [response(xml), raw if raw is not None else response(pdf)]
        out = self.root / ("case" + str(len(list(self.root.iterdir()))))
        before = self.record.to_dict()
        obj = retrieve(self.record, client, out, include_pdf=include)
        self.assertEqual(before, self.record.to_dict())
        self.assertEqual(json.loads((out / "access.json").read_bytes()), obj)
        self.assertEqual(obj["ai_status"], "pending")
        self.assertEqual((out / "article.xml").read_bytes(), xml)
        self.assertEqual(obj["status"], "matched_pending_review")
        self.assertEqual(client.request.call_count, 2 if include and available else 1)
        if include and available:
            self.assertEqual(client.request.call_args.args[0],
                             f"https://pmc-oa-opendata.s3.amazonaws.com/{PMC}.1/{PMC}.1.pdf")
        return obj, out

    @unittest.skipUnless(importlib.util.find_spec("reportlab"), "reportlab")
    def test_plos_printable_requires_matched_xml_and_consistent_wrapped_doi(self):
        from litsearch.access_sources import plos_file
        from tests.test_access_integrity import with_meta

        key = "10.1371/journal.pone.1234567"
        rec = Record(TITLE, doi=key)
        rights = (b'<permissions><license xmlns:xlink="http://www.w3.org/1999/xlink" '
                  b'xlink:href="https://creativecommons.org/licenses/by/4.0/"/></permissions>')
        xml = with_meta(rights).replace(DOI.encode(), key.encode()).replace(
            b'<article-id pub-id-type="pmcid">PMC123</article-id>', b"")
        lines = ("This is an open access article distributed under the terms of the Creative Commons",
                 "Attribution License, which permits unrestricted use, distribution, and reproduction in",
                 "any medium, provided the original author and source are credited.")

        def printed_copy(split, *, reference=key, header=key, notice=lines, other=""):
            def page(p):
                p.setFont("Helvetica", 9)
                for i, line in enumerate(("PLOS One | https://doi.org/" + header, TITLE,
                                          "Citation: https://doi.org/" + reference[:split],
                                          reference[split:], *notice, other)):
                    p.drawString(22, 705 - 16 * i, line)

            def body(p):
                p.setFont("Helvetica", 9)
                for i in range(24):
                    p.drawString(22, 700 - 19 * i, "Data collection and analysis in sample %d." % i)
            return make_pdf([page, body])

        for i, (split, changes) in enumerate([
            (8, {}), (16, {}), (21, {}), (8, {"reference": key[:-1] + "8"}),
            (16, {"reference": key + "9"}), (8, {"header": ""}), (8, {"notice": ()}),
            (16, {"other": "DOI: 10.1000/wrong"}), (16, {"other": "CC BY-NC"}),
        ]):
            with self.subTest(split=split, changes=changes):
                client = Mock()
                raw = printed_copy(split, **changes)
                client.request.side_effect = [response(xml), response(raw)]
                out = self.root / str(i)
                result = retrieve(rec, client, out, include_pdf=True)
                self.assertEqual(result["status"], "matched_pending_review")
                self.assertEqual([c.args[0] for c in client.request.call_args_list],
                                 [plos_file(key, kind) for kind in ("manuscript", "printable")])
                self.assertEqual((out / "article.pdf").exists(), not changes)
                if not changes:
                    self.assertEqual(result["pdf"]["platform"], "PLOS ONE")
                    self.assertFalse(result["pdf"]["inventory_verified"])
                    self.assertTrue(result["pdf"]["notes"])
                    self.assertEqual((out / "article.pdf").read_bytes(), raw)
                else:
                    self.assertEqual(result["pdf"]["status"], "unavailable")

    @unittest.skipUnless(importlib.util.find_spec("reportlab"), "reportlab")
    def test_plos_after_interruption_needs_an_unchanged_authorized_inventory_copy(self):
        from litsearch.access_sources import plos_file
        from tests.test_access_integrity import with_meta
        from tests.test_access_index import article_pdf

        key = "10.1371/journal.pcbi.1122334"
        rec = Record(TITLE, doi=key, pmcid=PMC)
        rights = (b'<permissions><license xmlns:xlink="http://www.w3.org/1999/xlink" '
                  b'xlink:href="https://creativecommons.org/licenses/by/4.0/"/></permissions>')
        xml = with_meta(rights).replace(DOI.encode(), key.encode())
        raw = article_pdf(key)
        for i, case in enumerate(("ok", "altered", "denied", "limited", "challenge", "conflict", "no-license",
                                  "explicit-pmc", "journal-xml", "journal-mixed", "missing-md5")):
            with self.subTest(case=case):
                body = xml.replace(rights, b"") if case == "no-license" else xml
                item = dict(manifest(body), doi=key, pdf_url=object_url("pdf", raw))
                if case == "missing-md5":
                    item["pdf_url"] = item["pdf_url"].split("?")[0]
                client = Mock()
                client.get_json.return_value = item
                timeout = NetworkError("timeout", category="timeout")
                first = {"denied": NetworkError("forbidden", status=403),
                         "limited": NetworkError("retry after", status=429),
                         "challenge": NetworkError("challenge", category="provider_paused")}.get(case, timeout)
                bad = raw + b"\n" if case in {"altered", "journal-mixed"} else raw
                pdf = response(raw + b"x") if case == "conflict" else timeout
                sequence = [response(body), pdf, response(bad)]
                if case != "explicit-pmc" and not case.startswith("journal-"):
                    sequence.insert(0, first)
                client.request.side_effect = sequence
                out = self.root / str(i)
                result = retrieve(rec, client, out, include_pdf=True,
                                  provider="pmc" if case == "explicit-pmc" else "auto")
                calls = [c.args[0] for c in client.request.call_args_list]
                should_try = case in {"ok", "altered", "journal-xml", "journal-mixed"}
                self.assertEqual(calls.count(plos_file(key, "printable")), int(should_try))
                if case in {"ok", "journal-xml"}:
                    self.assertEqual((out / "article.pdf").read_bytes(), raw)
                    self.assertTrue(result["pdf"]["inventory_verified"])
                    self.assertEqual(result["pdf"]["platform"], "PLOS")
                else:
                    self.assertFalse((out / "article.pdf").exists())
                    if case in {"altered", "journal-mixed", "conflict"}:
                        self.assertEqual(result["pdf"]["reason"], "checksum_mismatch")

    @unittest.skipUnless(importlib.util.find_spec("reportlab"), "reportlab")
    def test_joined_plos_notice_requires_an_independent_full_notice_and_grant(self):
        from litsearch.access_checks import AccessIssue
        from litsearch.access_pdf import publisher_pdf

        key = "10.1371/journal.pone.1234567"
        record = Record(TITLE, doi=key)
        grant = "https://creativecommons.org/licenses/by/4.0/"
        lines = ("This is an open access article distributed under the terms of the Creative Commons",
                 "Attribution License, which permits unrestricted use, distribution, and reproduction in",
                 "any medium, provided the original author and source are credited.")
        checked = f"{TITLE}\nDOI {key}\nCopyright: 2024 Author. " + " ".join(lines)

        def sample(link=grant, change=False):
            def first(p):
                p.setFont("Helvetica", 8)
                for i, line in enumerate((TITLE, "DOI " + key, "Copyright: 2024 Author.", *lines)):
                    packed = line.replace(" ", "") if i > 2 else line
                    p.drawString(20, 710 - 22 * i, packed.replace("unrestricted", "restricted") if change else packed)
                if link:
                    p.linkURL(link, (20, 610, 110, 622))

            def second(p):
                for i in range(18):
                    p.drawString(20, 710 - 19 * i, "Observations were recorded in the sample series at each step.")
            return make_pdf([first, second])

        raw = sample()
        with patch("litsearch.access_pdf._independent_opening", return_value=checked) as reader:
            notes = []
            self.assertEqual(publisher_pdf(raw, record, plos_notes=notes, plos_license=grant), 2)
            self.assertIn("粘连", notes[0])
            wrapped = (checked.replace("DOI " + key, "https://doi.org/" + key)
                       + "\nhttps://doi.org/10.1371/journal.\r\npone.1234567")
            reader.return_value = wrapped
            notes = []
            self.assertEqual(publisher_pdf(raw, record, plos_notes=notes, plos_license=grant), 2)
            self.assertTrue(any("换行" in note for note in notes))
            for other in (wrapped[:-1] + "8", wrapped.replace("https://doi.org/" + key, ""),
                          wrapped + "\nDOI 10.1371/journal.pone.1234568", wrapped + "\n[[PAGE 2]]",
                          "", checked.replace("unrestricted", "restricted"), checked.replace(key, key + "2"),
                          checked.replace(TITLE, "Other"), checked + " CC BY-NC", "Retraction\n" + checked):
                reader.return_value = other
                with self.assertRaises(AccessIssue):
                    publisher_pdf(raw, record, plos_notes=[], plos_license=grant)
            reader.return_value = checked
            for wrong in (sample(change=True), sample(""), sample(grant.replace("4.0", "2.0"))):
                with self.assertRaises(AccessIssue):
                    publisher_pdf(wrong, record, plos_notes=[], plos_license=grant)
            with self.assertRaises(AccessIssue):
                publisher_pdf(raw, record, plos_notes=[])

    @unittest.skipUnless(importlib.util.find_spec("reportlab") and importlib.util.find_spec("pypdfium2"), "PDF extra")
    def test_plos_notice_can_continue_in_the_same_margin_on_page_two(self):
        from litsearch.access_checks import AccessIssue
        from litsearch.access_pdf import publisher_pdf

        key = "10.1371/journal.pcbi.1234567"
        rec = Record(TITLE, doi=key)
        grant = "https://creativecommons.org/licenses/by/4.0/"

        def example(change):
            def heading(p, page):
                number = 3 if page == 2 and change == "number" else page
                doi = key + "9" if page == 2 and change == "other" else key
                p.setFont("Helvetica", 8)
                p.drawString(22, 19, f"PLOS Computational Biology | https://doi.org/{doi} June 3, 2025 {number} / 2")

            def body(p, page):
                p.setFont("Helvetica", 8)
                for i in range(18):
                    p.drawString(200, 620 - 19 * i, f"Observations and measurements in paper {page}, sample {i}.")

            def first(p):
                heading(p, 1)
                p.setFont("Helvetica", 7)
                for i, line in enumerate(("Copyright: 2025 example. This is an open", "access article distributed under the terms",
                                          "of the Creative Commons Attribution", "License, which permits unrestricted",
                                          "use, distribution,")):
                    p.drawString(18, 140 - 10 * i, line)
                if change != "no-link":
                    url = grant.replace("by/", "by-nc/") if change == "wrong" else grant
                    p.linkURL(url.removeprefix("https:") if change == "relative" else url, (22, 115, 160, 128))
                p.drawString(200, 642, TITLE)
                body(p, 1)

            def second(p):
                heading(p, 2)
                p.setFont("Helvetica", 7)
                for i, line in enumerate(("and reproduction in any medium, provided",
                                          "the original author and source are credited.")):
                    p.drawString(212 if change == "other-column" else 18, 659 - 10 * i, line)
                if change == "restricted":
                    p.drawString(18, 615, "CC BY-NC")
                if change == "mismatch":
                    p.linkURL(grant.replace("4.0", "3.0"), (22, 665, 160, 680))
                body(p, 2)
            return make_pdf([first, second])

        for change in ("", "wrong", "no-link", "number", "other", "other-column", "restricted", "grant",
                       "relative", "mismatch"):
            with self.subTest(change=change):
                pdf, notes = example(change), []
                license_url = grant if change != "grant" else grant.replace("/4.0/", "/3.0/")
                if change:
                    with self.assertRaises(AccessIssue):
                        publisher_pdf(pdf, rec, plos_notes=notes, plos_license=license_url)
                else:
                    self.assertEqual(publisher_pdf(pdf, rec, plos_notes=notes, plos_license=license_url), 2)
                    self.assertIn("第二页", notes[-1])

    def test_older_plos_citation_needs_exact_footer_and_article_number(self):
        from litsearch.pdf_identity import pdf_identity_issue, plos_comparison_text

        doi = "10.1371/journal.pone.1234567"
        rec = Record(TITLE, doi=doi)
        example = (f"{TITLE}\nPLOS ONE | DOI:{doi} January 2, 2016 1/12\nCitation: example\n"
                   "PLoS ONE 11(1): e1234567. doi:10.1371/journal.\npone.1234567\nEditor: example")
        for text in (example, example.replace("\n", "\r\n")):
            notes = []
            checked = plos_comparison_text(text, doi, notes)
            self.assertEqual(checked.count(doi), 2)
            self.assertTrue(notes)
            self.assertEqual(pdf_identity_issue(rec, checked, require_unique_doi=True), "")
        for text in (example.replace("PLOS ONE |", "Other |"), example.replace("e1234567", "e1234568"),
                     example.replace("DOI:" + doi, "DOI:" + doi + "0"),
                     example.replace("pone.1234567\n", "pone.12345678\n"),
                     example.replace("\npone.1234567", "\npone.1234568"),
                     example + "\nDOI: 10.1234/different", "Correction\n" + example):
            with self.subTest(text=text):
                checked = plos_comparison_text(text, doi, [])
                self.assertTrue(pdf_identity_issue(rec, checked, require_unique_doi=True))

    @unittest.skipUnless(importlib.util.find_spec("reportlab"), "reportlab")
    def test_late_print_order_needs_a_complete_visible_heading_and_unique_doi(self):
        from litsearch.pdf_identity import pdf_identity_issue, PDF_ISSUES

        filler = "A small line of ordinary text printed before the header in extraction order. " * 40
        self.assertEqual(pdf_identity_issue(self.record, filler + "\n" + TITLE + "\nDOI: " + DOI,
                                            require_unique_doi=True), PDF_ISSUES["title"])
        for i, change in enumerate(({}, {"place": 170}, {"size": 10}, {"extra_doi": True},
                                    {"alter": True}, {"hide": True}, {"other_label": True})):
            def page(p):
                p.setFont("Helvetica", 7)
                for n in range(38):
                    p.drawString(30, 480 - 10 * n, filler[:94])
                p.drawString(30, 50, "DOI: " + DOI)
                if change.get("extra_doi"):
                    p.drawString(30, 35, "DOI: 10.1000/another")
                if change.get("hide"):
                    p.setFillAlpha(0)
                p.setFont("Helvetica", change.get("size", 17))
                y = change.get("place", 705)
                p.drawString(30, y, "Examples of optical sensors")
                p.drawString(30, y - 21, "with structured measurement data" + (" 2" if change.get("alter") else ""))
                if change.get("other_label"):
                    p.drawString(30, y + 23, "A different study")

            with self.subTest(case=i):
                result, out = self.pair(make_pdf([page]))
                self.assertEqual((out / "article.pdf").is_file(), not change)
                self.assertEqual(result["status"], "matched_pending_review")
                if not change:
                    self.assertIn("排版", result["pdf"]["notes"][0])
                else:
                    self.assertEqual(result["pdf"]["reason"], "pdf_identity")

    @unittest.skipUnless(importlib.util.find_spec("reportlab") and importlib.util.find_spec("pypdfium2"),
                         "reportlab and pdfium")
    def test_short_article_needs_physical_footer_and_complete_citation_after_references(self):
        from litsearch.access_checks import AccessIssue, OpenFile, Reading
        from litsearch.access_pdf import paired_pdf

        record = Record(TITLE, doi="10.1107/s1600536813001234", journal="Acta Crystallographica Section E",
                        standard_numbers=["1600-5368"], year="2013", volume="69", pages="o122-o123",
                        authors=["Ana Fox", "Paul Chan", "John Doe"])
        article = Reading("text", "CC BY", "research-article", "https://creativecommons.org/licenses/by/2.0/uk/")
        ident = "10.1107/S1600536813001234"
        line = f"o122 Fox et al. doi:{ident} Acta Cryst. (2013). E69, o122–o123"

        def check(y=21, footer=line, title=TITLE, extra="", issn="ISSN 1600-5368", metadata=TITLE):
            def paper(canvas):
                canvas.setTitle(metadata)
                canvas.setFont("Helvetica", 9)
                for i, text in enumerate([title, issn, "Abstract", "A study of materials.",
                                          "References", "Citation by Kim et al. (2009).", extra]):
                    canvas.drawString(32, 690 - 35 * i, text)
                canvas.drawString(32, y, footer)
            pdf = make_pdf([paper])
            entry = OpenFile("https://example.org", hashlib.md5(pdf, usedforsecurity=False).hexdigest())
            return paired_pdf(pdf, entry, record, article)

        self.assertIn("页脚", check()[0])
        for values in (dict(y=390), dict(footer="doi:" + ident), dict(footer=line.replace("Fox", "Diaz")),
                       dict(footer=line.replace("2013", "2012")), dict(footer=line.replace("o123", "o125")),
                       dict(extra="DOI: 10.1000/different"), dict(title="A different article"),
                       dict(metadata="Another study"), dict(issn="ISSN 1234-5679"),
                       dict(footer=line.replace("13001234", "13001235"))):
            with self.subTest(edits=values), self.assertRaises(AccessIssue):
                check(**values)

    def test_disabled_or_missing_pdf_does_not_cost_a_request(self):
        obj, out = self.pair(b"", include=False)
        self.assertEqual(obj["pdf"]["status"], "not_requested")
        self.assertFalse((out / "article.pdf").exists())
        obj, out = self.pair(b"", available=False)
        self.assertEqual(obj["pdf"]["reason"], "missing_file")
        self.assertFalse((out / "article.pdf").exists())

    def test_failed_pdf_preserves_confirmed_reading_and_no_wrong_file(self):
        for expected, kw in [
            ("checksum_mismatch", {"checksum": b"other"}),
            ("invalid_pdf", {}),
            ("invalid_response", {"raw": response(b"")}),
            ("rate_limited", {"raw": NetworkError("retry", status=429)}),
        ]:
            with self.subTest(reason=expected):
                obj, out = self.pair(b"<html>Please sign in</html>", **kw)
                self.assertEqual(obj["pdf"]["reason"], expected)
                self.assertEqual(obj["attempts"][-1]["reason"], expected)
                self.assertEqual(set(obj["files"]), {"article.xml", "reading.txt"})
                self.assertFalse((out / "article.pdf").exists())

    @unittest.skipUnless(importlib.util.find_spec("reportlab"), "reportlab")
    def test_same_doi_and_title_in_opening_and_xml(self):
        pdf = printed()
        obj, out = self.pair(pdf)
        self.assertEqual(obj["pdf"]["status"], "matched_pending_review")
        self.assertEqual(obj["pdf"]["notes"], [])
        self.assertTrue(obj["pdf"]["inventory_verified"])
        self.assertEqual((out / "article.pdf").read_bytes(), pdf)
        self.assertEqual(obj["files"]["article.pdf"]["sha256"], hashlib.sha256(pdf).hexdigest())

    @unittest.skipUnless(importlib.util.find_spec("reportlab"), "reportlab")
    def test_printed_spacing_exception_is_visible_for_the_paired_file(self):
        obj, out = self.pair(printed(DOI.replace("/", " / ")))
        self.assertTrue(obj["pdf"]["notes"])
        self.assertTrue((out / "article.pdf").exists())

    @unittest.skipUnless(importlib.util.find_spec("reportlab"), "reportlab")
    def test_identity_holds_even_when_provider_checksum_matches(self):
        for kw in ({"doi": "10.1000/other"}, {"extra": "DOI: 10.1000/other"},
                   {"extra": "Supporting Information"}, {"extra": "Retraction"},
                   {"title": "Different text with correct DOI"}):
            with self.subTest(**kw):
                obj, out = self.pair(printed(**kw))
                self.assertEqual(obj["pdf"]["reason"], "pdf_identity")
                self.assertFalse((out / "article.pdf").exists())

    @unittest.skipUnless(importlib.util.find_spec("reportlab"), "reportlab")
    def test_held_pdf_explains_its_own_problem_without_exposing_parser_text(self):
        from litsearch.access_report import _outcome, reason
        from litsearch.pdf_identity import PDF_ISSUES, PdfIdentityHold

        cases = [("title", {"title": "An unrelated heading"}), ("identifier", {"doi": ""}),
                 ("conflicting_doi", {"extra": "DOI: 10.1000/other"}),
                 ("supplement", {"extra": "Supporting Information"}), ("notice", {"extra": "Retraction"})]
        for code, kw in cases:
            with self.subTest(code=code):
                obj, folder = self.pair(printed(**kw))
                self.assertEqual(obj["pdf"]["reason"], "pdf_identity")
                self.assertEqual(obj["pdf"]["identity_issue"], code)
                self.assertEqual(obj["attempts"][-1]["identity_issue"], code)
                self.assertIn(PDF_ISSUES[code], _outcome(obj)[1])
                self.assertFalse((folder / "article.pdf").exists())
        with patch("litsearch.table_crosscheck.checked_first_page", side_effect=PdfIdentityHold("private-path")):
            obj, _ = self.pair(printed())
        self.assertNotIn("private-path", json.dumps(obj))
        self.assertEqual(_outcome(obj)[1], "未取得配套 PDF。" + reason("pdf_identity"))
        obj["pdf"]["identity_issue"] = "<b>untrusted</b>"
        self.assertNotIn("untrusted", _outcome(obj)[1])

    def test_unsupported_article_does_not_try_another_pdf_or_repository(self):
        for kind in ("letter", "correction", "editorial", "retraction", "abstract", "preprint"):
            with self.subTest(kind=kind):
                xml = XML.replace(b"research-article", kind.encode())
                client = Mock()
                client.get_json.return_value = dict(manifest(), xml_url=object_url("xml", xml))
                client.request.return_value = response(xml)
                obj = retrieve(self.record, client, self.root / kind, include_pdf=True)
                self.assertEqual(obj["reason"], "not_article")
                self.assertEqual(client.request.call_count, 1)
                self.assertEqual(obj["files"], {})

    def test_carry_article_type_instead_of_relabelling_case_reports(self):
        for kind in ("case-report", "systematic-review", "brief-report", "data-paper", "review-article"):
            with self.subTest(kind=kind):
                xml = XML.replace(b"research-article", kind.encode())
                self.assertTrue(article_body(xml, self.record, PMC))
                obj, _ = self.pair(b"", include=False, xml=xml)
                self.assertEqual(obj["article_type"], kind)

    def test_cli_prints_pdf_choice_before_online_consent(self):
        text = io.StringIO()
        with patch("litsearch.open_access.HttpClient") as client, redirect_stdout(text):
            self.assertEqual(main(["--doi", DOI, "--title", TITLE, "--pmcid", PMC, "--with-pdf",
                                   "--out-dir", str(self.root / "read")]), 0)
        client.assert_not_called()
        self.assertIn("PDF", text.getvalue())
        self.assertFalse((self.root / "read").exists())
