"""PLOS ONE legacy JATS rights must come from the article itself."""
from __future__ import annotations

import tempfile
from pathlib import Path
import unittest
from unittest.mock import Mock

from litsearch.models import Record
from litsearch.open_access import retrieve
from tests import enter_context
from tests.test_access_integrity import response
from tests.test_open_access import DOI, TITLE, XML

ID = "10.1371/journal.pone.1234567"
JOURNAL = ("<journal-meta><journal-title-group><journal-title>PLoS ONE</journal-title></journal-title-group>"
           '<issn pub-type="epub">1932-6203</issn>'
           "<publisher><publisher-name>Public Library of Science</publisher-name></publisher></journal-meta>")
SENTENCE = ("This is an open-access article distributed under the terms of the Creative Commons Attribution License, "
            "which permits unrestricted use, distribution, and reproduction in any medium, "
            "provided the original author and source are credited.")
CAPTION = "Creative Commons Attribution License"
BY4 = "http://creativecommons.org/licenses/by/4.0/"
LINK = f'<ext-link ext-link-type="uri" xlink:href="{BY4}" xlink:type="simple">{CAPTION}</ext-link>'


def legacy(link="", extra=""):
    statement = SENTENCE.replace(CAPTION, link or CAPTION)
    return (f'<permissions><copyright-year>2014</copyright-year><copyright-holder>Author et al</copyright-holder>'
            f'<license xlink:type="simple"><license-p>{statement}</license-p></license>{extra}</permissions>')


def article(declaration, doi=ID):
    content = XML.decode().replace(DOI, doi).replace('<article-id pub-id-type="pmcid">PMC123</article-id>', "")
    return (content.replace('<front>', f'<front xmlns:xlink="http://www.w3.org/1999/xlink">{JOURNAL}')
            .replace('</article-meta>', declaration + '</article-meta>'))


class LegacyTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(enter_context(self, tempfile.TemporaryDirectory()))
        self.client = Mock()

    def fetch(self, xml, doi=ID):
        self.client.reset_mock()
        self.client.request.return_value = response(xml.encode())
        result = retrieve(Record(TITLE, doi=doi), self.client, self.root / str(len(list(self.root.iterdir()))),
                          provider="plos", include_pdf=False)
        self.assertEqual(self.client.request.call_count, 1)
        self.client.get_json.assert_not_called()
        return result

    def test_explicit_legacy_sentence_does_not_invent_a_license_version(self):
        for link in ("", LINK):
            with self.subTest(link=link):
                item = self.fetch(article(legacy(link)))
                self.assertEqual(item["status"], "matched_pending_review")
                self.assertEqual(item["license_code"], "CC BY")
                self.assertIsNone(item["human_review"])
                self.assertFalse(item["manifest_verified"])
                self.assertIn("article.xml", item["files"])
                if link:
                    self.assertEqual(item["license_url"], BY4.replace("http:", "https:"))
                else:
                    self.assertNotIn("license_url", item)
                    self.assertEqual(item["license_evidence"], "plos_one_statement_without_version")

    def test_cc0_requires_complete_dedication_and_identifiable_journal(self):
        from litsearch.access_plos import DEDICATION
        from litsearch.access_report import _outcome

        ids = ('<journal-id journal-id-type="nlm-ta">PLoS ONE</journal-id>'
               '<journal-id journal-id-type="publisher-id">plos</journal-id>'
               '<journal-id journal-id-type="pmc">plosone</journal-id>')
        source = article(f'<permissions><license xlink:type="simple"><license-p>{DEDICATION}'
                         '</license-p></license></permissions>')
        source = source.replace('<journal-title-group><journal-title>PLoS ONE</journal-title></journal-title-group>', ids)
        result = self.fetch(source)
        self.assertEqual(result["status"], "matched_pending_review")
        self.assertEqual(result["license_code"], "CC0")
        self.assertEqual(result["license_evidence"], "plos_one_cc0_statement_without_version")
        self.assertIn("CC0", _outcome(result)[1])
        self.assertNotIn("license_url", result)
        self.assertNotIn("article.pdf", result["files"])
        self.assertEqual(result["ai_status"], "pending")
        for bad in (source.replace("free of all copyright", "subject to copyright"),
                    source.replace("for any lawful purpose", "only for private use"),
                    source.replace("CC0", "CC BY"), source.replace("CC0", "<b>CC0</b>"),
                    source.replace("simple", "extended"), source.replace("plosone", "other"),
                    source.replace("PLoS ONE", "Other Journal"), source.replace("1932-6203", "0000-0000"),
                    source.replace("<license-p>", '<license-p xml:lang="fr">'),
                    source.replace("<permissions>", "<permissions><copyright-year>2012</copyright-year>"),
                    source.replace("<license ", f'<license xlink:href="{BY4}" '),
                    source.replace("</license>", "<license-p>All rights reserved.</license-p></license>"),
                    source.replace("</permissions>", "</permissions><permissions/>"),
                    source.replace("<journal-id ", "<journal-title>Other</journal-title><journal-id ", 1)):
            with self.subTest(case=bad[-100:]):
                self.assertNotIn("article.xml", self.fetch(bad)["files"])
        other = ID.replace("pone", "pcbi")
        self.assertNotIn("article.xml", self.fetch(source.replace(ID, other), doi=other)["files"])

    def test_notices_aside_links_and_unrelated_identifiers_cannot_grant_rights(self):
        base = article(legacy(LINK))
        for xml in (base.replace("Author et al", "All rights reserved"), base.replace("1932-6203", "0000-0000"), base.replace("PLoS ONE", "Other"),
                    base.replace("Public Library of Science", "Unknown"), base.replace("Attribution License", "Attribution NonCommercial License"),
                    base.replace("/by/", "/by-nc/"), base.replace(BY4, BY4 + "?q"),
                    base.replace(BY4, "https://example.org/"), base.replace("uri", "doi"),
                    base.replace("unrestricted", "restricted"), base.replace("terms", "exclusions"),
                    base.replace("<license ", '<license license-type="closed" '),
                    base.replace("</license>", "<license-p>All rights reserved.</license-p></license>"),
                    base.replace("</permissions>", "<license/></permissions>"),
                    base.replace("</permissions>", "</permissions><permissions/>"),
                    base.replace("<permissions>", "<permissions>Restricted. "),
                    base.replace("<license-p>", "<license-p>Except the following article "),
                    base.replace(LINK, "<named-content>" + LINK + "</named-content>"),
                    base.replace("<permissions>", "<abstract><permissions>")
                        .replace("</permissions>", "</permissions></abstract>"),
                    base.replace("</permissions>", "</permissions><related-article related-article-type='erratum'/>"),
                    base.replace(ID, "10.1371/journal.pone.1234568")):
            with self.subTest(change=xml[:390]):
                self.assertNotIn("article.xml", self.fetch(xml)["files"])
        other = ID.replace("pone", "pcbi")
        self.assertNotIn("article.xml", self.fetch(article(legacy(LINK), other), other)["files"])

    def test_a_conflicting_nested_link_cannot_override_a_license_attribute(self):
        xml = article(legacy(LINK.replace("/by/", "/by-nd/"))).replace(
            "<license ", f'<license xlink:href="{BY4}" ')
        item = self.fetch(xml)
        self.assertEqual(item["reason"], "license_conflict")
        self.assertFalse(item["files"])


class PrintedReferences(unittest.TestCase):
    def setUp(self):
        self.meta = f'<article-id pub-id-type="doi">{ID}</article-id>'
        self.year = ('<volume>8</volume><issue>2</issue><elocation-id>e1234567</elocation-id>'
                     '<pub-date pub-type="epub"><year>2013</year><month>2</month></pub-date>')
        self.journal = '<article><front>' + JOURNAL + '<article-meta>' + self.meta
        self.end = '</article-meta></front></article>'
        self.footer = 'PLOS ONE | www.plosone.org 1 February 2013 | Volume 8 | Issue 2 | e1234567'
        self.next_page = self.footer.replace("org 1", "org 2")
        self.citation = "PLoS ONE 8(2): e1234567. doi:"
        self.doi = "10.1371/\njournal.pone.1234567"
        self.front = f"{TITLE}\n{self.citation}{self.doi}\nEditor: Example\n{self.footer}"
        self.other = self.front.replace("\n", "\r\n")
        self.xml = (self.journal + self.year + self.end).encode()

    def test_legacy_line_break_needs_consistent_issue_date_and_two_independent_readings(self):
        from litsearch.access_plos import reconcile

        for printed in (self.doi, "10.1371/journal.pone.\n1234567", "10.1371/journal.pone .\n1234567"):
            front = self.front.replace(self.doi, printed)
            a, b, note = reconcile(self.xml, ID, front, self.other, self.next_page)
            self.assertIn(self.citation + ID, a)
            self.assertIn(self.citation + ID, b)
            self.assertIn("两种", note)
        for xml in (self.xml.replace(b'2013', b'2014'), self.xml.replace(b'<issue>2', b'<issue>3'),
                    self.xml.replace(b'e1234567', b'e1234568'), self.xml.replace(b'1234567', b'1234568'),
                    self.xml.replace(b'<volume>8', b'<volume>7'), self.xml.replace(b'<volume>', b'<volume>9</volume><volume>'),
                    self.xml.replace(b'<month>2', b'<month>-2')):
            self.assertIsNone(reconcile(xml, ID, self.front, self.other, self.next_page))
        for wrong in (self.front.replace("1234567", "1234568", 1), self.front.replace("pone.", "pone.0"),
                      self.front.replace("February", "January"), self.front.replace("8(2)", "8(3)"),
                      self.front.replace("Editor:", "Author:"), self.front.replace("Editor:", "Editor: doi:10.9999/e"),
                      self.front.replace("doi:", "ref:"), self.front.replace("PLoS ONE", "PLOS Biology")):
            self.assertIsNone(reconcile(self.xml, ID, self.front, wrong, self.next_page))
        self.assertIsNone(reconcile(self.xml, ID, self.front, self.other, self.footer))

    def test_pdf_needs_the_unchanged_primary_and_second_reading_plus_checked_journal_xml(self):
        from unittest.mock import patch
        from tests.test_pdf_regions import make_pdf

        dest = Path(enter_context(self, tempfile.TemporaryDirectory()))
        statement = ("This is an open-access article distributed under the terms of the Creative Commons",
                     "Attribution License, which permits unrestricted use, distribution, and reproduction in",
                     "any medium, provided the original author and source are credited.")
        xml = article(legacy()).replace("</article-meta>", self.year + "</article-meta>").encode()

        def sample(footer):
            def start(page):
                page.setFont("Helvetica", 8)
                for i, line in enumerate((*self.front.splitlines()[:-1], *statement, self.footer)):
                    page.drawString(20, 702 - 15 * i, line)

            def body(page):
                page.setFont("Helvetica", 8)
                for i in range(20):
                    page.drawString(20, 702 - 15 * i, f"Data collection and analysis for example #{i}.")
                page.drawString(20, 22, footer)
            return make_pdf([start, body])

        raw = sample(self.next_page)
        for i, (payload, pdf, alternate) in enumerate([
            (xml, raw, self.other), (xml, raw, self.other.replace(TITLE, "Other")),
            (xml, raw, self.other.replace("1234567", "1234568")), (xml, raw, "CC BY-NC\n" + self.other), (xml, raw, ""), (xml, raw, "Retraction\n" + self.other),
            (xml.replace(b"<month>2", b"<month>1"), raw, self.other), (xml, sample(self.footer), self.other),
        ]):
            with self.subTest(i=i), patch("litsearch.access_pdf._independent_opening", return_value=alternate):
                client = Mock()
                client.request.side_effect = [response(payload), response(pdf)]
                directory = dest / str(i)
                item = retrieve(Record(TITLE, doi=ID), client, directory, provider="plos", include_pdf=True)
                self.assertEqual(client.request.call_count, 2)
                self.assertIn("article.xml", item["files"])
                self.assertEqual((directory / "article.pdf").exists(), i == 0)
                if not i:
                    self.assertIn("两种", item["pdf"]["notes"][0])
                    self.assertEqual((directory / "article.pdf").read_bytes(), raw)

    def test_figshare_identifiers_must_belong_to_the_same_printed_data_statement(self):
        from litsearch.access_plos import reconcile

        article = "https://doi.org/" + ID
        one, two = ("https://doi.org/10.6084/m9.figshare." + n for n in ("123456.v1", "654321.v2"))

        def link(href):
            return f'<ext-link ext-link-type="uri" xlink:href="{href}" xlink:type="simple">{href}</ext-link>'
        prefix = "All files are available from these database: "
        xml = (self.journal + '<custom-meta-group xmlns:xlink="http://www.w3.org/1999/xlink">'
               '<custom-meta id="data-availability"><meta-name>Data Availability</meta-name>'
               f'<meta-value>{prefix}{link(one)} {link(two)}.</meta-value>'
               '</custom-meta></custom-meta-group>' + self.end)
        foot = f"PLOS ONE | {article} April 2, 2024"
        second = foot + " 2 / 12"
        page = (f"RESEARCH ARTICLE\n{TITLE}\n{foot} 1 / 12\n{article}\nData Availability Statement: "
                f"{prefix}{one} {two}.\nFunding: None")
        joined = page.replace("m9.", "m9.\n").replace("v1 https", "v1https").replace("files are", "filesare")
        a, b, note = reconcile(xml.encode(), ID, joined, page.replace("\n", "\r\n"), second)
        self.assertIn("Figshare", note)
        for t in (a, b):
            self.assertNotIn("10.6084/", t)
            self.assertEqual(t.count(article), 2)
            self.assertIn("Funding:", t)
        for bad in (page.replace("123456.v1", "123456.v2"), page.replace("All files", "All papers"),
                    page.replace(one, two), page.replace("Funding:", "Correction:"),
                    page.replace("v1 https:", "v1.https:"), page.replace("Data Availability", "Article"),
                    page.replace("1 / 12", "1 / 13"), page + "\n10.9999/more", page + "\n" + one,
                    page.replace("123456.v1", "123 456.v1"), page.replace("figshare", "figs hare"),
                    page + "\nData availability statement: More",
                    page.replace(article, "https://doi.org/10.1234/other", 1)):
            self.assertIsNone(reconcile(xml.encode(), ID, bad, page, second))
            self.assertIsNone(reconcile(xml.encode(), ID, joined, bad, second))
        for bad in (xml.replace("v1", "v2", 1), xml.replace("figshare", "invalid"), xml.replace(one, two),
                    xml.replace("All files", "All studies"), xml.replace('type="simple"', 'type="extended"'),
                    xml.replace("</custom-meta-group>", '<custom-meta id="data-availability"/></custom-meta-group>'),
                    xml.replace("10.6084", "10.1234"), xml.replace("data-availability", "abstract"),
                    xml.replace("<meta-value>", '<meta-value content-type="other">')):
            self.assertIsNone(reconcile(bad.encode(), ID, joined, page, second))
        self.assertIsNone(reconcile(xml.encode(), ID, joined, page, second.replace("2 /", "3 /")))

    def test_data_availability_requires_identical_xml_and_printed_repository_links(self):
        from litsearch.access_plos import reconcile

        article_url = "https://doi.org/" + ID
        record = "https://zenodo.org/records/12345678"
        dataset = "https://doi.org/10.5281/zenodo.12345678"

        def ref(url):
            return f'<ext-link ext-link-type="uri" xlink:href="{url}" xlink:type="simple">{url}</ext-link>'
        xml = (self.journal + '<custom-meta-group xmlns:xlink="http://www.w3.org/1999/xlink">'
               '<custom-meta id="data-availability"><meta-name>Data Availability</meta-name>'
               f'<meta-value>All datasets are available at {ref(record)} (DOI: {ref(dataset)}).</meta-value>'
               '</custom-meta></custom-meta-group>' + self.end)
        text = (f"{article_url}\nData availability statement: All datasets are\navailable at\n{record} (DOI:\n"
                f"{dataset}).\nRESEARCH ARTICLE\n{TITLE}\nPLOS ONE | {article_url} 1/7")
        joined = text.replace("All datasets are", "Alldatasetsare").replace("available at", "availableat")
        a, b, note = reconcile(xml.encode(), ID, text, joined, "")
        self.assertNotIn(dataset, a)
        self.assertNotIn(dataset, b)
        self.assertIn("数据集", note)
        self.assertIn("10.5281/zenodo.12345678", note)
        self.assertEqual(a.count(article_url), 2)
        for bad in (text.replace("12345678", "12345679"), text.replace("RESEARCH ARTICLE", "CORRECTION"),
                    text.replace("datasets", "articles"), text.replace(record, "https://example.org"),
                    text.replace("Data availability", "Correction"), text.replace(article_url, "none", 1),
                    text.replace("12345678", "1234567", 1), text + "\n" + dataset, text + "\n10.9999/example"):
            self.assertIsNone(reconcile(xml.encode(), ID, text, bad, ""))
        for bad in (xml.replace("data-availability", "funding"), xml.replace("Data Availability", "Data citation"),
                    xml.replace("12345678", "12345677", 1), xml.replace("10.5281", "10.5282", 1),
                    xml.replace("records", "record"), xml.replace("All datasets", "All papers"),
                    xml.replace("zenodo.org", "zenodo.org.invalid"), xml.replace("data-availability", "article-id"),
                    xml.replace("</custom-meta-group>", '<custom-meta id="data-availability"/></custom-meta-group>')):
            self.assertIsNone(reconcile(bad.encode(), ID, text, joined, ""))
