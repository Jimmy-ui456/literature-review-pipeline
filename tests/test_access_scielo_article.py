"""Prove publication, file selection and safe omissions without contacting the journal."""
from __future__ import annotations

import importlib.util
import tempfile
import unittest
from dataclasses import replace
from html import escape
from pathlib import Path
from unittest.mock import Mock, patch

from litsearch import access_scielo_article as sa
from litsearch.access_batch import Choice, preview
from litsearch.access_checks import AccessIssue
from litsearch.access_pdf import publisher_pdf
from litsearch.access_transport import ReadingClient, _endpoint, reading_redirect
from litsearch.models import Record
from litsearch.net import NetworkError, Response
from litsearch.open_access import retrieve
from tests.test_access_index import article_pdf
from tests.test_access_scielo import DOI, FILE, PID, registry
from tests.test_open_access import TITLE
from tests.test_pdf_regions import make_pdf

ENTRY = FILE.replace("sci_pdf", "sci_arttext")
KEY = "abcdefghijklmnopqrstuvw"
BASE = f"https://www.scielo.br/j/opt/a/{KEY}/"
LANDING = BASE + "?lang=en"
XML = BASE + "?format=xml&lang=en"
PDF = BASE + "?lang=en&format=pdf"
JOURNAL = "The Example Journal"
LICENSE = "https://creativecommons.org/licenses/by/4.0/"
NOTICE = f'<a href="{LICENSE}" aria-label="Access license information Creative Common - by 4.0">Text</a>'


def article_record():
    return Record(TITLE + ".", doi=DOI, year="2020", volume="4", issue="2", journal=JOURNAL,
                  pages="12-13", authors=["Rios MA", "Lin X"], standard_numbers=["1234-5679"])


def deposit():
    data = registry()
    dates = {"date-parts": [[2020]]}
    work = data["message"]
    work.update({"container-title": [JOURNAL], "volume": "4", "issue": "2", "page": "12-13",
                 "resource": {"primary": {"URL": ENTRY.replace("https:", "http:")}},
                 "publisher": "FapUNIFESP (SciELO)", "published": dates, "issued": dates, "published-online": dates,
                 "author": [{"family": "Ríos", "given": "Maria Alba"}, {"family": "Lin", "given": "Xin"}]})
    work["link"] = [{"URL": "http://example.invalid/similarity", "content-type": "unspecified",
                     "intended-application": "similarity-checking", "content-version": "vor"}]
    return data


def meta(name, value):
    return f'<meta name="citation_{name}" content="{escape(value)}">'


def html(extra="", notice=NOTICE, pdf=True):
    fields = {"doi": DOI, "title": TITLE, "language": "en", "journal_title": JOURNAL, "number": "2",
              "volume": "4", "firstpage": "12", "lastpage": "13", "issn": "1234-5679",
              "publication_date": "2020", "article_type": "research-article", "xml_url": XML}
    if pdf:
        fields["pdf_url"] = PDF
    tags = "".join(meta(k, v) for k, v in fields.items())
    names = meta("author", "Ríos, Maria Alba") + meta("author", "Lin, Xin")
    return (f'<html><head><meta property="og:url" content="{LANDING}">{tags}{names}{extra}</head>'
            f'<body>{notice}<footer><a rel="license" href="{LICENSE}">Site</a></footer></body></html>')


def front():
    names = "".join(f'<contrib contrib-type="author"><name><surname>{f}</surname><given-names>{g}</given-names>'
                    '</name></contrib>' for f, g in (("Ríos", "Maria Alba"), ("Lin", "Xin")))
    return (f'<article xml:lang="en" article-type="research-article" specific-use="sps-1.8">'
            f'<front><journal-meta><journal-id journal-id-type="publisher-id">opt</journal-id>'
            f'<journal-title-group><journal-title>{JOURNAL}</journal-title></journal-title-group>'
            f'<issn>1234-5679</issn></journal-meta><article-meta><article-id pub-id-type="doi">{DOI}</article-id>'
            f'<article-id pub-id-type="publisher-id" specific-use="scielo-v3">{KEY}</article-id>'
            f'<article-id pub-id-type="publisher-id" specific-use="scielo-v2">{PID}</article-id>'
            f'<title-group><article-title>{TITLE}</article-title></title-group><contrib-group>{names}</contrib-group>'
            f'<pub-date><year>2020</year></pub-date><volume>4</volume><issue>2</issue><fpage>12</fpage><lpage>13</lpage>'
            f'<permissions><license xmlns:xlink="http://www.w3.org/1999/xlink" license-type="open-access" '
            f'xml:lang="en" xlink:href="{LICENSE}"/></permissions></article-meta></front>'
            f'<body><p>{"Measurements. " * 20}</p><p>{"Results. " * 20}</p></body></article>')


def page(s):
    return Response(s.encode(), "text/html; charset=utf-8", LANDING, 200)


class ArticleTests(unittest.TestCase):
    def setUp(self):
        self.record = article_record()
        self.grant = sa.registration(deposit(), self.record)
        self.version = sa.published(page(html()), self.grant)
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.dest = Path(temp.name)

    def test_selection_preview_and_scoped_file_endpoints(self):
        choice = Choice(1, TITLE, "2020", DOI, "", "")
        message = preview((choice,), "scielo-xml", False)
        self.assertIn("www.scielo.br", message)
        self.assertIn("api.crossref.org", message)
        for other in ("ebi.ac.uk", "openalex.org", "ncbi.nlm.nih.gov", "openaire.eu"):
            self.assertNotIn(other, message)
        self.assertEqual(choice.reading_hint().label, "SciELO Brasil")
        self.assertTrue(_endpoint(ENTRY))
        self.assertTrue(reading_redirect(ENTRY, LANDING))
        self.assertFalse(reading_redirect(LANDING, LANDING))
        client = ReadingClient()
        with patch.object(client, "_send") as send, patch.object(client, "_before"):
            for link in (XML, PDF, LANDING, ENTRY + "&test=1", ENTRY.replace("https", "http")):
                with self.assertRaises(NetworkError):
                    client.request(link)
            for link in (ENTRY, XML + "#x", PDF.replace(KEY, KEY.upper()), "https://example.org"):
                with self.assertRaises(NetworkError):
                    client.request(link, scielo_article=self.version)
            fake = replace(self.version, pdf=PDF + "&token=x")
            with self.assertRaises(NetworkError):
                client.request(fake.pdf, scielo_article=fake)
            send.assert_not_called()
            client.request(XML, scielo_article=self.version)
            send.assert_called_once_with(XML)
        for link in (XML, PDF, LANDING.replace("en", "es"), LANDING.replace("br/", "br.example/"),
                     LANDING + "&name=bad", LANDING + "#x", LANDING.replace(KEY, "abc")):
            self.assertFalse(reading_redirect(ENTRY, link))

    def test_work_must_identify_the_same_article_including_author_order_and_year(self):
        for change in ({"link": [None]}, {"author": []}, {"ISSN": ["1234-5679", "1234-5679"]},
                       {"resource": {"primary": {"URL": ENTRY + "&cookie=x"}}}, {"issue": "3"},
                       {"page": "13-12"}, {"published": {"date-parts": [[2022]]}}, {"published-online": None},
                       {"alternative-id": ["wrong"]}, {"license": []},
                       {"container-title": ["other"]}, {"article-number": "e123"}, {"volume": 4},
                       {"author": deposit()["message"]["author"][::-1]}, {"member": "unknown"},
                       {"publisher": "other"}, {"author": [{"family": "Test"}]}):
            with self.subTest(fields=change):
                data = deposit()
                data["message"].update(change)
                with self.assertRaises(AccessIssue):
                    sa.registration(data, self.record)
        for field in ({"pmcid": "PMC1"}, {"authors": ["Rios MA"]}, {"year": "2021"}, {"pages": "13-14"}):
            with self.assertRaises(AccessIssue):
                sa.registration(deposit(), replace(self.record, **field))

    def test_no_duplicate_fields_unverified_files_or_site_wide_license(self):
        for s in (html(notice=""), html(notice=NOTICE + NOTICE.replace("/by/", "/by-nc/")),
                  html().replace("Ríos", "Rios"), html().replace(KEY, KEY.upper(), 1),
                  html().replace("format=xml", "format=html"), html().replace("format=pdf", "format=pdf&amp;id=1"),
                  html(extra=meta("doi", DOI)), html().replace('name="citation_doi"', 'name="x" name="citation_doi"'),
                  html().replace('name="citation_title"', 'name="not_title"'), html().replace("</body>", ""),
                  html().replace("research-article", "correction"), html().replace("</head>", "</head><head>"),
                  html(notice='<script>' + NOTICE + '</script>'), html(extra=meta("pmid", "1"))):
            with self.subTest(s=s[-140:]), self.assertRaises(AccessIssue):
                sa.published(page(s), self.grant)

    def test_xml_has_to_confirm_both_scielo_ids_full_byline_and_grant(self):
        for before, after in ((PID, PID[:-1]+"3"), (KEY, KEY.upper()), ("opt</", "xyz</"),
                              ("by/4.0", "by/3.0"), ("open-access", "subscription"), (DOI, "10.1590/other"),
                              ("Maria Alba", "Maria"), ("sps-1.8", "other"), ("year>2020", "year>2021"),
                              ("issue>2", "issue>3"), ("1234-5679</issn", "4567-8900</issn"),
                              ('lang="en"', 'lang="pt"'), ("lpage>13", "lpage>14"),
                              ("</article-meta>", '<related-article related-article-type="retracted-article"/></article-meta>')):
            with self.subTest(change=after), self.assertRaises(AccessIssue):
                sa.article(front().replace(before, after).encode(), self.version, self.record)

    def collect(self, tag, *, provider="scielo-xml", pdf=None, source=None, include_pdf=False,
                xml_url=XML, xml=None):
        client = Mock()
        client.get_json.return_value = deposit()
        replies = [page(source or html()), Response((xml or front()).encode(), "application/xml", xml_url, 200)]
        if pdf is not None:
            replies.append(Response(pdf, "application/pdf", PDF, 200))
        client.request.side_effect = replies
        result = retrieve(self.record, client, self.dest / tag, provider=provider, include_pdf=include_pdf)
        return result, [c.args[0] for c in client.request.call_args_list]

    def test_doi_letter_case_only_and_journal_entities_decode_once(self):
        data = deposit()
        doi = DOI + "-abc"
        journal = "Science & Learning"
        record = replace(self.record, doi=doi, journal=journal)
        data["message"].update(DOI=doi, URL="https://doi.org/" + doi, **{"container-title": [escape(journal)]})
        grant = sa.registration(data, record)
        self.assertEqual(grant.journal, journal)
        source = html().replace(DOI, doi.upper()).replace(JOURNAL, escape(journal))
        xml = front().replace(DOI, doi.upper()).replace(JOURNAL, escape(journal))
        version = sa.published(page(source), grant)
        self.assertEqual(sa.article(xml.encode(), version, record).license_code, "CC BY")
        for wrong in (doi + "2", "doi:" + doi, doi.replace("-", "_"), doi.replace("a", "а")):
            with self.subTest(doi=wrong), self.assertRaises(AccessIssue):
                sa.published(page(source.replace(doi.upper(), wrong)), grant)
            with self.assertRaises(AccessIssue):
                sa.article(xml.replace(doi.upper(), wrong).encode(), version, record)
        data["message"]["container-title"] = [escape(escape(journal))]
        with self.assertRaises(AccessIssue):
            sa.registration(data, record)

    def test_continuous_volume_requires_article_number_and_consistent_absence_of_issue(self):
        data = deposit()
        work = data["message"]
        pid = PID.replace("20200002", "20200001")
        self.assertNotEqual(pid, PID)
        work["alternative-id"] = [pid]
        work["resource"]["primary"]["URL"] = ENTRY.replace(PID, pid)
        del work["issue"], work["page"]
        work["article-number"] = "e002423"
        record = replace(self.record, issue="", pages="", article_number="e002423")
        grant = sa.registration(data, record)
        self.assertEqual(grant.issue, "")
        markup = (html().replace(meta("number", "2"), "").replace(meta("lastpage", "13"), "")
                  .replace(meta("firstpage", "12"), meta("firstpage", "e002423")))
        version = sa.published(page(markup), grant)
        xml = front().replace(PID, pid).replace("<issue>2</issue><fpage>12</fpage><lpage>13</lpage>",
                                               "<elocation-id>e002423</elocation-id>")
        self.assertEqual(sa.article(xml.encode(), version, record).license_code, "CC BY")
        for value in ("", "1", "2"):
            with self.subTest(issue=value), self.assertRaises(AccessIssue):
                sa.published(page(markup.replace("</head>", meta("number", value) + "</head>")), grant)
            with self.assertRaises(AccessIssue):
                sa.article(xml.replace("</volume>", f"</volume><issue>{value}</issue>").encode(), version, record)
        with self.assertRaises(AccessIssue):
            sa.registration(data, replace(record, issue="1"))
        for change in ({"issue": ""}, {"issue": None}, {"journal-issue": {"issue": "1"}},
                       {"article-number": ""}, {"article-number": "e002424"}):
            with self.subTest(change=change), self.assertRaises(AccessIssue):
                sa.registration(dict(data, message={**work, **change}), record)

    def test_special_issue_has_to_agree_in_all_three_sources(self):
        data = deposit()
        record = replace(self.record, issue="spe1")
        data["message"].update(issue="spe1", **{"journal-issue": {"issue": "spe1"}})
        grant = sa.registration(data, record)
        with self.assertRaises(AccessIssue):
            sa.published(page(html()), grant)
        version = sa.published(page(html().replace(meta("number", "2"), meta("number", "spe1"))), grant)
        with self.assertRaises(AccessIssue):
            sa.article(front().encode(), version, record)
        xml = front().replace("<issue>2</issue>", "<issue>spe1</issue>")
        self.assertEqual(sa.article(xml.encode(), version, record).license_code, "CC BY")
        for value in ("spe0", "spe01", "special", "spe1?next", " SPE1 "):
            data["message"].update(issue=value, **{"journal-issue": {"issue": value}})
            with self.assertRaises(AccessIssue):
                sa.registration(data, replace(record, issue=value))

    def test_subscript_digits_in_exact_positions_require_the_same_typography_in_xml(self):
        plain = TITLE + " in H2O and CO2"
        marked = TITLE + " in H<sub>2</sub>O and CO<sub>2</sub>"
        data = deposit()
        data["message"]["title"] = [plain]
        record = replace(self.record, title=plain)
        grant = sa.registration(data, record)

        def confirmed(title):
            return sa.published(page(html().replace(meta("title", TITLE), meta("title", title))), grant)

        for bad in (marked.replace("sub", "sup"), marked.replace("2", "3"), marked.replace("2", "-2"),
                    marked.replace("<sub>", '<sub id="x">'), marked + "<sub></sub>",
                    marked.replace("O and", "<sub>O</sub> and")):
            with self.assertRaises(AccessIssue):
                confirmed(bad)
        version = confirmed(marked)
        self.assertTrue(sa.valid_file(version, version.xml))
        self.assertEqual(sa.article(front().replace(TITLE, marked).encode(), version, record).license_code, "CC BY")
        for mismatch in (plain, marked.replace("sub", "sup"), marked.replace("<sub>2</sub>", "2", 1),
                         marked.replace("<sub>2</sub>", "<sub><b>2</b></sub>"),
                         marked.replace("<sub>", '<sub id="x">')):
            with self.assertRaises(AccessIssue):
                sa.article(front().replace(TITLE, mismatch).encode(), version, record)
        with self.assertRaises(AccessIssue):
            sa.article(front().replace(TITLE, marked).encode(), confirmed(plain), record)

    def test_early_online_date_is_separate_from_the_issue_and_requires_corroboration(self):
        data = deposit()
        data["message"]["created"] = {"date-parts": [[2019, 1, 1]], "timestamp": 1546300800000,
                                      "date-time": "2019-01-01T00:00:00Z"}
        original = '<pub-date><year>2020</year></pub-date>'
        online = '<pub-date pub-type="epub"><day>01</day><month>01</month><year>2019</year></pub-date>'
        collection = '<pub-date pub-type="collection"><year>2020</year></pub-date>'
        def collect(name, dates, work=data):
            client = Mock()
            client.get_json.return_value = work
            xml = front().replace(original, dates).encode()
            client.request.side_effect = [page(html()), Response(xml, "application/xml", XML, 200)]
            return retrieve(self.record, client, self.dest / name, provider="scielo-xml")

        result = collect("ok", online + collection)
        self.assertEqual(result["status"], "matched_pending_review")
        self.assertEqual(result["publisher_version"]["epub_date"], "2019-01-01")
        self.assertEqual(result["publisher_version"]["collection_year"], "2020")
        for n, dates in enumerate((online, online + online + collection, online + collection * 2,
                                   online.replace("epub", "ppub") + collection, online + original,
                                   online + collection.replace("2020", "2021"), online.replace("01", "02") + collection,
                                   online.replace("2019", "2018") + collection, online + collection + original,
                                   online.replace('"epub"', '"epub" iso-8601-date="2019-02-01"') + collection,
                                   online + collection.replace("<year>", "<month>00</month><year>"))):
            self.assertFalse(collect(str(n), dates)["files"])
        self.assertFalse(collect("missing", online + collection, deposit())["files"])
        data["message"]["created"]["timestamp"] += 1
        self.assertFalse(collect("bad", online + collection)["files"])

    def test_auto_and_explicit_check_xml_without_pdf_or_approval(self):
        for provider in ("auto", "scielo-xml"):
            report, calls = self.collect(provider, provider=provider)
            self.assertEqual(calls, [ENTRY, XML])
            self.assertEqual(report["publisher_version"]["pid"], PID)
            self.assertEqual(report["status"], "matched_pending_review")
            self.assertEqual(report["ai_status"], "pending")
            self.assertIsNone(report["human_review"])
            self.assertIn("article.xml", report["files"])
            self.assertNotIn("article.pdf", report["files"])

    def test_reject_mismatched_xml_and_do_not_attempt_pdf(self):
        for tag, args in (("unexpected", {"xml_url": XML + "&cookie=x"}),
                          ("identity", {"xml": front().replace(KEY, KEY.upper())})):
            report, calls = self.collect(tag, include_pdf=True, **args)
            self.assertEqual(calls, [ENTRY, XML])
            self.assertEqual(report["reason"], "identifier_conflict")
            self.assertFalse(report["files"])

    def test_absent_pdf_is_not_guessed_and_invalid_bytes_do_not_erase_xml(self):
        for tag, params in (("missing", {"source": html(pdf=False)}), ("broken", {"pdf": b"not a pdf"})):
            report, calls = self.collect(tag, include_pdf=True, **params)
            self.assertEqual(calls, [ENTRY, XML] + ([PDF] if tag == "broken" else []))
            self.assertEqual(report["pdf"]["reason"], "invalid_pdf" if tag == "broken" else "no_confirmed_link")
            self.assertIn("article.xml", report["files"])
            self.assertNotIn("article.pdf", report["files"])

    @unittest.skipUnless(importlib.util.find_spec("reportlab"), "PDF generation")
    def test_only_same_version_complete_pdf_is_added(self):
        for index, args in enumerate(({}, {"doi": "10.1590/different"}, {"title": "Other article"},
                                      {"flag": "DOI: 10.1590/other"}, {"flag": "CC BY 3.0"}, {"short": True})):
            pdf = article_pdf(**{"doi": DOI, "license_line": "", **args})
            report, calls = self.collect(str(index), provider="auto", pdf=pdf, include_pdf=True)
            self.assertEqual(calls, [ENTRY, XML, PDF])
            self.assertIn("article.xml", report["files"])
            self.assertEqual("article.pdf" in report["files"], not args, args)
            if not args:
                self.assertFalse(report["pdf"]["printed_license"])
                self.assertEqual(report["pdf"]["license_record"]["url"], LANDING)
                wrong = replace(self.version, grant=replace(self.grant, last="15"))
                with self.assertRaises(AccessIssue):
                    publisher_pdf(pdf, self.record, scielo_article=wrong, journal_notes=[])

    @unittest.skipUnless(importlib.util.find_spec("reportlab") and importlib.util.find_spec("pypdfium2"),
                         "PDF generation and second parser")
    def test_checked_masthead_with_bold_title_and_translations(self):
        def body(p):
            p.setFont("Helvetica", 8)
            for i in range(40):
                p.drawString(35, 500 - i * 11, f"Study {i}. " + "Report on optical sensors. " * 3)

        def build(journal=JOURNAL, font="Helvetica-Bold", other="Helvetica", lead=False, hidden=False):
            def first(p):
                p.setFont("Helvetica-Bold", 29)
                p.drawString(45, 701, journal)
                p.setFont("Helvetica", 9)
                p.drawString(45, 684, "DOI: " + DOI)
                body(p)
                if lead:
                    p.setFont("Helvetica", 12.5)
                    p.drawString(235, 685, "Other title")
                p.setFont(font, 12.5)
                if hidden:
                    p.addLiteral("3 Tr")
                p.drawString(85, 666, "Examples of optical sensors")
                p.drawString(85, 652, "with structured measurement data")
                p.setFont(other, 12.5)
                p.drawString(85, 625, "Translated title")
            return make_pdf([first, body])

        notes = []
        self.assertEqual(publisher_pdf(build(), self.record, scielo_article=self.version, journal_notes=notes), 2)
        self.assertTrue(any("提取顺序" in n for n in notes))
        for case in ({"journal": "Other Journal"}, {"font": "Helvetica"}, {"lead": True},
                     {"other": "Helvetica-Bold"}, {"hidden": True}):
            with self.subTest(opts=case), self.assertRaises(AccessIssue):
                publisher_pdf(build(**case), self.record, scielo_article=self.version, journal_notes=[])

    @unittest.skipUnless(importlib.util.find_spec("reportlab") and importlib.util.find_spec("pypdfium2"),
                         "PDF generation and second parser")
    def test_out_of_order_heading_is_scoped_and_requires_both_parsers(self):
        def body(p):
            p.setFont("Helvetica", 8)
            for i in range(40):
                p.drawString(35, 540 - i * 12, f"Record {i}. " + "Measurement of optical sensors. " * 3)

        def make(size=20, y=696, extra=""):
            def first(p):
                p.setFont("Helvetica", 9)
                p.drawString(35, 725, "DOI: " + DOI + " " + extra)
                body(p)
                p.setFont("Helvetica", size)
                p.drawString(127, y, "Examples of optical sensors")
                p.drawString(107, y-24, "with structured measurement data")
            return make_pdf([first, body])

        pdf = make()
        with self.assertRaises(AccessIssue):
            publisher_pdf(pdf, self.record, journal_notes=[])
        notes = []
        self.assertEqual(publisher_pdf(pdf, self.record, scielo_article=self.version, journal_notes=notes), 2)
        self.assertTrue(any("提取顺序" in n for n in notes))
        with patch("litsearch.access_pdf._scielo_heading", return_value=False), self.assertRaises(AccessIssue):
            publisher_pdf(pdf, self.record, scielo_article=self.version, journal_notes=[])
        for other in (make(9), make(y=411), make(extra="DOI: 10.1590/another")):
            with self.assertRaises(AccessIssue):
                publisher_pdf(other, self.record, scielo_article=self.version, journal_notes=[])
