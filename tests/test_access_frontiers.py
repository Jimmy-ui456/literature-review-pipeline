"""Public page, registry, XML and (optional) PDF are independent checks."""
from __future__ import annotations

import importlib.util
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from litsearch import access_frontiers as fr
from litsearch.access_batch import Choice, preview
from litsearch.access_checks import AccessIssue
from litsearch.access_transport import ReadingClient, _endpoint, reading_redirect
from litsearch.models import Record
from litsearch.net import HttpClient, NetworkError, Response
from litsearch.open_access import retrieve
from tests.test_access_index import article_pdf
from tests.test_access_scielo import registry
from tests.test_open_access import TITLE

DOI = "10.3389/ftest.2020.01234"
ENTRY = f"https://www.frontiersin.org/articles/{DOI}/full"
BASE = f"https://www.frontiersin.org/journals/example/articles/{DOI}/"
URL = BASE + "full"
BY = "https://creativecommons.org/licenses/by/4.0/"
NOTICE = ("This is an open-access article distributed under the terms of the "
          "Creative Commons Attribution License (CC BY).")
XML = f"""<article article-type="research-article"><front><journal-meta><issn>1234-5679</issn></journal-meta>
<article-meta><article-id pub-id-type="doi">{DOI}</article-id>
<title-group><article-title>{TITLE}</article-title></title-group><volume>1</volume><elocation-id>1234</elocation-id>
<permissions><license xmlns:xlink="http://www.w3.org/1999/xlink" xlink:href="{BY}"/></permissions>
</article-meta></front><body><p>{"A" * 170}</p><p>{"B" * 163}</p></body></article>""".encode()


def work():
    data = registry()
    data["message"].update({"DOI": DOI, "URL": "https://doi.org/" + DOI, "alternative-id": [DOI],
                            "prefix": "10.3389", "member": "1965", "publisher": "Frontiers Media SA",
                            "volume": "1", "article-number": "1234", "resource": {"primary": {"URL": ENTRY}},
                            "link": [{"URL": "https://example.com/ignore", "intended-application": "similarity-checking"}]})
    return data


def html(**changes):
    fields = dict(publisher="Frontiers", doi=DOI, title=TITLE, firstpage="1234", volume="1", issn="1234-5679",
                  article_type="Original Research", fulltext_world_readable="yes", xml_url=BASE + "xml",
                  pdf_url=BASE + "pdf")
    fields.update(changes)
    tags = "".join(f'<meta name="citation_{k}" content="{v}">' for k, v in fields.items())
    return (f'<html><head>{tags}<link rel="canonical" href="{URL}"></head><body>'
            f'<a href="{BASE}xml">XML</a><a href="{BASE}pdf">PDF</a>'
            f'<a href="{BY}">CC BY</a></body></html>').encode()


def page(data):
    return Response(data, "text/html; charset=utf-8", URL, 200)


class FrontiersTests(unittest.TestCase):
    def setUp(self):
        self.paper = Record(TITLE, doi=DOI, standard_numbers=["1234-5679"])
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.out = Path(scratch.name) / "files"

    def test_urls_and_preview_are_limited_to_the_selected_service(self):
        for link in (fr.registry_url(DOI), URL, ENTRY, BASE + "pdf", BASE + "xml"):
            self.assertTrue(_endpoint(link))
            for bad in (link + "?key=x", link + "#x", link.replace("https://", "http://"),
                        link.replace(".org/", ".org.other/"), link.replace("10.3389/", "10.3389/../")):
                self.assertFalse(_endpoint(bad), bad)
        self.assertTrue(reading_redirect(ENTRY, URL))
        self.assertFalse(reading_redirect(URL, URL))
        old = ENTRY.replace("/articles/", "/article/")
        self.assertTrue(reading_redirect(old, ENTRY))
        self.assertFalse(reading_redirect(ENTRY, old))
        self.assertFalse(reading_redirect(old, ENTRY.replace("01234", "01235")))
        self.assertFalse(reading_redirect(old, ENTRY + "?go=other"))
        self.assertFalse(reading_redirect(old, old))
        for link in (URL.replace("01234", "01235"), BASE + "pdf", BASE + "xml", URL + "?session=x",
                     URL.replace("example", "testfieldhumanities"), URL.replace(".org", ".org.invalid")):
            self.assertFalse(reading_redirect(ENTRY, link))
        c = Choice(1, TITLE, "2020", DOI, "", "")
        for provider in ("auto", "frontiers"):
            shown = preview((c,), provider, False)
            self.assertIn(fr.HOST, shown)
            self.assertIn("api.crossref.org", shown)
            self.assertNotIn(TITLE, shown)
        self.assertNotIn("api.openalex.org", preview((c,), "frontiers", False))
        self.assertNotIn(fr.HOST, preview((c,), "pmc", True))

    def test_never_load_page_until_a_current_grant_and_landing_address_agree(self):
        for i, change in enumerate(({"license": []}, {"ISSN": ["1234-5555"]}, {"member": "123"},
                {"alternative-id": [DOI + "1"]}, {"article-number": "4321"}, {"relation": {"is-version-of": []}},
                {"resource": {}}, {"resource": {"primary": {"URL": BASE + "pdf"}}},
                {"resource": {"primary": {"URL": ENTRY + "?auth=private"}}})):
            data = work()
            data["message"].update(change)
            client = Mock()
            client.get_json.return_value = data
            info = retrieve(self.paper, client, self.out / str(i), provider="frontiers")
            self.assertEqual(info["status"], "unavailable")
            self.assertFalse(info["files"])
            self.assertNotIn("private", str(info))
            client.request.assert_not_called()

    def test_the_deposit_page_and_xml_can_confirm_a_year_other_than_the_doi_token(self):
        from dataclasses import replace
        import copy

        # The printed article number is unchanged, but the publisher used last year's DOI.
        doi = DOI.replace(".2020.", ".2019.")
        rec = replace(self.paper, doi=doi, year="2020", article_number="1234")
        data = work()
        stamp = {"date-parts": [[2020, 1, 1]]}
        data["message"].update({"DOI": doi, "URL": "https://doi.org/" + doi, "alternative-id": [doi],
                                "resource": {"primary": {"URL": ENTRY.replace(DOI, doi)}},
                                "published": stamp, "published-online": stamp, "issued": stamp})
        grant = fr.registration(data, rec)
        self.assertEqual(grant.published, "2020-01-01")
        url = URL.replace(DOI, doi)
        body = html(publication_date="2020/01/01").replace(DOI.encode(), doi.encode())
        v = fr.published(Response(body, "text/html", url, 200), grant, rec)
        self.assertEqual(v.receipt()["published"], grant.published)
        published = b'<pub-date pub-type="epub"><year>2020</year><month>1</month><day>1</day></pub-date>'
        doc = XML.replace(DOI.encode(), doi.encode()).replace(b"</article-meta>", published + b"</article-meta>")
        self.assertEqual(fr.article(doc, v, rec).license_code, "CC BY")
        for bad in (doc.replace(b"<year>2020", b"<year>2019"), doc.replace(published, b""),
                    doc.replace(published, published * 2), doc.replace(b"<day>1", b"<day>2")):
            with self.assertRaises(AccessIssue):
                fr.article(bad, v, rec)
        for bad in (body.replace(b"2020/01/01", b"2019/12/31"), html().replace(DOI.encode(), doi.encode())):
            with self.assertRaises(AccessIssue):
                fr.published(Response(bad, "text/html", url, 200), grant, rec)
        for parts in ([[True, 1, 1]], [[2020, 2, 30]], [[2019, 12, 31]], [[2020]], [], None):
            bad = copy.deepcopy(data)
            bad["message"]["issued"] = {"date-parts": parts}
            with self.assertRaises(AccessIssue):
                fr.registration(bad, rec)
        for wrong in (replace(rec, year="2019"), replace(rec, article_number="124")):
            with self.assertRaises(AccessIssue):
                fr.registration(data, wrong)

    def test_methods_xml_needs_a_matching_journal_category(self):
        grant = fr.registration(work(), self.paper)
        methods = fr.published(page(html(article_type="Methods")), grant, self.paper)
        doc = XML.replace(b"research-article", b"methods-article")
        self.assertEqual(fr.article(doc, methods, self.paper).article_type, "methods-article")
        fr.confirm_counterpart(doc, methods)
        ordinary = fr.published(page(html()), grant, self.paper)
        with self.assertRaises(AccessIssue):
            fr.article(doc, ordinary, self.paper)
        with self.assertRaises(AccessIssue):
            fr.confirm_counterpart(doc, ordinary)
        with self.assertRaises(AccessIssue):
            fr.inspect_article(fr.parse_xml(doc), self.paper, "")
        with self.assertRaises(AccessIssue):
            fr.article(doc.replace(DOI.encode(), DOI.encode() + b"1"), methods, self.paper)

    def test_methods_label_stays_visible_and_cannot_switch_xml_types(self):
        grant = fr.registration(work(), self.paper)
        version = fr.published(page(html(article_type="Methods")), grant, self.paper)
        self.assertEqual(version.receipt()["category"], "Methods")
        self.assertEqual(fr.article(XML, version, self.paper).article_type, "research-article")
        with self.assertRaises(AccessIssue):
            fr.article(XML.replace(b"research-article", b"review-article"), version, self.paper)
        with self.assertRaises(AccessIssue):
            fr.published(page(html(article_type="Editorial")), grant, self.paper)

    def test_older_site_asset_label_cannot_replace_a_real_journal_number(self):
        grant = fr.registration(work(), self.paper)
        image = ("https://www.frontiersin.org/api/ipx/w=1200&f=png&v=5/"
                 "https://www.frontiersin.org/files/Articles/651252/ftest-01-01234-HTML/image_m/ftest-01-01234-g001.jpg")
        citation = f'<p>Journal 1:1234. doi: <a class="Summary__doi" href="https://doi.org/{DOI}">{DOI}</a></p>'
        content = html(firstpage="651252").replace(b"</head>", f'<meta property="og:image" content="{image}"></head>'.encode())
        good = content.replace(b"</body>", (citation + "</body>").encode())
        self.assertEqual(fr.published(page(good), grant, self.paper).xml, BASE + "xml")
        for bad in (content, good.replace(b"1:1234.", b"1:1235."), good.replace(b"/651252/", b"/651251/"),
                    good.replace(b"ftest-01-", b"ftest-02-"), good.replace(b"doi.org/10.", b"doi.org/11."),
                    good.replace(b"</body>", (citation + "</body>").encode()),
                    good.replace(b"651252", b"1234").replace(b"1:1234.", b"1:1245.")):
            with self.assertRaises(AccessIssue):
                fr.published(page(bad), grant, self.paper)

    def test_only_one_well_formed_preprint_pointer_is_informational(self):
        data = work()
        preprint = {"id-type": "doi", "id": "10.1101/2020.01.01.01234", "asserted-by": "object"}
        relation = {"has-preprint": [preprint]}
        data["message"]["relation"] = relation
        self.assertTrue(fr.registration(data, self.paper).has_preprint)
        client = Mock()
        client.get_json.return_value = data
        client.request.side_effect = [page(html()), Response(XML, "text/xml", BASE + "xml", 200)]
        info = retrieve(self.paper, client, self.out)
        self.assertTrue(info["publisher_version"]["has_preprint"])
        self.assertNotIn(preprint["id"], str(client.mock_calls))
        for bad in (None, {"is-preprint-of": [preprint]}, {"has-preprint": [preprint, preprint]},
                    {"has-preprint": [{**preprint, "id": DOI}]}, {"has-preprint": [{**preprint, "error": 1}]},
                    {"has-preprint": [{**preprint, "id": "https://example.org/file"}]},
                    {**relation, "is-corrected-by": [preprint]}):
            data["message"]["relation"] = bad
            with self.assertRaises(AccessIssue):
                fr.registration(data, self.paper)
        data["message"].update({"relation": relation, "updated-by": [{"type": "retraction"}]})
        with self.assertRaises(AccessIssue):
            fr.registration(data, self.paper)

    def test_supplementary_parts_must_belong_to_this_parent_and_are_never_retrieved(self):
        data = work()
        file = {"id": "https://doi.org/" + DOI + ".s001", "id-type": "doi", "asserted-by": "subject"}
        data["message"]["relation"] = {"has-part": [file]}
        self.assertFalse(fr.registration(data, self.paper).has_preprint)
        for bad in ({"has-part": []}, {"has-part": [file, file]}, {"is-part-of": [file]},
                    {"has-part": [{**file, "id": DOI + ".s001?auth=x"}]},
                    {"has-part": [{**file, "id": DOI + "1.s001"}]}, {"has-part": [file], "is-preprint-of": []},
                    {"has-part": [{**file, "asserted-by": "object"}]}):
            data["message"]["relation"] = bad
            with self.assertRaises(AccessIssue):
                fr.registration(data, self.paper)
        self.assertFalse(fr.registry_url(DOI + ".s001"))

    def test_page_metadata_must_be_unique_and_links_must_match_the_canonical_doi(self):
        grant = fr.registration(work(), self.paper)
        for content in (html(doi=DOI+"1"), html(issn="1234-5678"), html(article_type="Correction"),
                        html(title="Unrelated journal publication"), html(fulltext_world_readable="no"),
                        html(xml_url="https://example.org/other"), html().replace(b"4.0/", b"3.0/"),
                        html().replace(b"</head>", b'<meta name="citation_doi" content="more"></head>'),
                        html().replace(b"<head>", b"<head></head>"), html().replace(b"<a href=", b"<a data-src="),
                        html().replace(b"</head>", b'<meta name="dc.rights" content="all rights reserved"></head>'),
                        html().replace(b'name="citation_title"', b'name="citation_title" content="Other"')):
            with self.assertRaises(AccessIssue):
                fr.published(page(content), grant, self.paper)

    def test_conflicting_versions_and_incomplete_xml_never_make_a_reading_copy(self):
        for i, content in enumerate((XML.replace(TITLE.encode(), b"Another title"),
                XML.replace(b"01234", b"01235"), XML.replace(b"5679", b"5660"),
                XML.replace(b"4.0/", b"3.0/"), XML.replace(b"research-article", b"review-article"),
                XML.replace(b"</article-meta>", b"<article-version>accepted</article-version></article-meta>"),
                XML.replace(b"</article-meta>", b'<related-article related-article-type="correction"/></article-meta>'),
                XML.replace(b"<p>", b"<fig>").replace(b"</p>", b"</fig>"), XML[:-15])):
            client = Mock()
            client.get_json.return_value = work()
            client.request.side_effect = [page(html()), Response(content, "text/xml", BASE + "xml", 200)]
            info = retrieve(self.paper, client, self.out / str(i), provider="frontiers", include_pdf=True)
            self.assertEqual(info["status"], "unavailable")
            self.assertEqual(list(info["files"]), [])
            self.assertEqual(client.request.call_count, 2)

    def test_spaced_notice_needs_exact_terms_doi_and_date(self):
        data = work()
        data["message"]["published"] = {"date-parts": [[2020, 8, 16]]}
        grant = fr.registration(data, self.paper)
        first = (f"doi: {DOI} COPYRIGHT © 2020 Lee and K i m .T h i si sa no p e n - a c c e s sa r t i c l e "
                 "distributed under the terms of the Creative Commons Attribution License (CC BY).The use, "
                 "distribution or reproduction in other forums is permitted, provided the original author(s) "
                 "and the copyright owner(s) are credited and that the original publication in this journal is "
                 "cited, in accordance with accepted academic practice. No use, distribution or reproduction is "
                 "permitted which does not comply with these terms. TYPE Original Research PUBLISHED 16 August "
                 f"2020 DOI {DOI}")
        self.assertTrue(fr.spaced_license(first, grant))
        for bad in (first.replace("CC BY", "CC BY-NC"), first.replace("terms.", "terms. Restrictions apply."),
                    first.replace("16 August", "17 August"), first.replace("doi: ", "doi: x"), first + "2",
                    first.replace("is permitted", "is not permitted"), first.replace("Lee", "All rights reserved"),
                    first.replace("COPYRIGHT © 2020", "COPYRIGHT © 2019"), first + " COPYRIGHT ©"):
            with self.subTest(text=bad[-55:]):
                self.assertFalse(fr.spaced_license(bad, grant))

    def test_last_page_licence_requires_matching_journal_date_and_paginated_article_footer(self):
        grant = fr.registration(work(), self.paper)
        journal = "Frontiers in Testing | www.frontiersin.org "
        end = " March 2020 | Volume 1 | Article 1234"
        first = journal + "1" + end
        last = ("Copyright © 2020 Example. " + NOTICE + " The use, distribution or reproduction is permitted. "
                "No use, distribution or reproduction is permitted which does not comply with these terms. "
                + journal + "17" + end)
        self.assertTrue(fr.footer_license(first, last.replace("Attribution", "Attribu tion"), 17, grant))
        split_title = "Arti ﬁcial Intelligence"
        split_first = first.replace("Testing", split_title)
        split_last = last.replace("Testing", split_title)
        self.assertTrue(fr.footer_license(split_first, split_last, 17, grant))
        self.assertFalse(fr.footer_license(split_first, last, 17, grant))
        self.assertFalse(fr.footer_license(split_first, split_last.replace("1234", "1233"), 17, grant))
        self.assertFalse(fr.footer_license(split_first, split_last.replace("CC BY", "CC BY-ND"), 17, grant))
        leading = journal + "17" + end + " " + last.split(journal)[0].strip()
        self.assertTrue(fr.footer_license(first, leading, 17, grant, journal + "2" + end))
        self.assertFalse(fr.footer_license(first, leading, 17, grant, journal + "3" + end))
        self.assertFalse(fr.footer_license(first, last, 3, grant))
        for wrong in (last.replace("17", "18"), last.replace("Testing", "Other"),
                      last.replace("Article 1234", "Article 4321"), last.replace("2020", "2019"),
                      last.replace("17", "1 7"), last.replace("CC BY", "CC BY-NC"),
                      last.replace("Example.", "Example. All rights reserved."),
                      last.replace("Copyright", "Summary"), last.replace(NOTICE, "CC BY"),
                      last.replace("© 2020", "© 2022"), last + ". Updated terms apply."):
            self.assertFalse(fr.footer_license(first, wrong, 17, grant))

    def test_declarative_vor_and_ali_licence_must_match_the_registry_date(self):
        grant = fr.registration(work(), self.paper)
        v = fr.published(page(html()), grant, self.paper)
        state = '<article-version article-version-type="Version of Record" vocab="NISO-RP-8-2008"/>'
        modern = XML.decode().replace('<permissions>', state + '<permissions>').replace(
            f'xlink:href="{BY}"/>', '><ali:license_ref xmlns:ali="http://www.niso.org/schemas/ali/1.0/" '
            f'start_date="2020-01-01">{BY}</ali:license_ref></license>')
        self.assertEqual(fr.article(modern.encode(), v, self.paper).license_code, "CC BY")
        for change in (modern.replace("2020-01-01", "2030-01-01"), modern.replace("Version of Record", "Preprint"),
                       modern.replace(state, state + state), modern.replace("NISO-RP-8-2008", "other"),
                       modern.replace("4.0/", "3.0/"), modern.replace('start_date=', 'end_date='),
                       modern.replace('start_date=', 'expires="2020-01-01" start_date='),
                       modern.replace('><ali:license_ref', f' xlink:href="{BY.replace("4.0", "3.0")}"><ali:license_ref')):
            with self.assertRaises(AccessIssue):
                fr.article(change.encode(), v, self.paper)

    def test_page_count_appended_to_article_locator_and_moved_running_title(self):
        grant = fr.registration(work(), self.paper)
        marker = "Frontiers in Testing | www.frontiersin.org March 2020 | Volume 1 | Article 1234"
        head = "Author et al. Article heading"
        notice = ("Copyright © 2020 Example. " + NOTICE + " The use, distribution or reproduction is permitted. "
                  "No use, distribution or reproduction is permitted which does not comply with these terms. ")
        for footer in (head + " " + marker + "13", marker + "13 " + head):
            self.assertTrue(fr.footer_license(marker + "1", notice + footer, 13, grant, head))
            for wrong in (footer + "9", footer.replace("1234", "12345"), footer.replace("Author", "Another"),
                          footer.replace("2020", "2019"), footer.replace("123413", "123414")):
                self.assertFalse(fr.footer_license(marker + "1", notice + wrong, 13, grant, head))
            self.assertFalse(fr.footer_license(marker + "1", notice + footer, 13, grant))

    @unittest.skipUnless(importlib.util.find_spec("reportlab"), "reportlab")
    def test_inventory_frontiers_glyphs_still_need_the_same_title_and_doi_twice(self):
        import hashlib

        from litsearch.access_checks import OpenFile, Reading
        from litsearch.access_pdf import paired_pdf

        raw = article_pdf(DOI)
        entry = OpenFile("https://example.org/file", hashlib.md5(raw, usedforsecurity=False).hexdigest())
        record = Record(TITLE, doi=DOI)
        article = Reading("text", "CC BY", "research-article", BY)
        decoded = f"TYPE Original Research\nPUBLISHED 13 May 2020\nDOI {DOI}\nOPEN ACCESS\n{TITLE}"
        encoded = decoded.replace("1", "/one.tnum")
        with patch("litsearch.pdf_identity.checked_first_page", return_value=encoded), \
             patch("litsearch.table_crosscheck.checked_first_page", return_value=encoded), \
             patch("litsearch.access_pdf._independent_opening", return_value=decoded) as second:
            self.assertIn("字形", paired_pdf(raw, entry, record, article)[0])
            with self.assertRaisesRegex(AccessIssue, "校验值"):
                paired_pdf(raw + b"x", entry, record, article)
            for alternate in ("", decoded.replace("01234", "01235"), decoded + "\nDOI 10.1000/another",
                              decoded.replace(TITLE, "Another title"), "Correction\n" + decoded):
                second.return_value = alternate
                with self.assertRaises(AccessIssue):
                    paired_pdf(raw, entry, record, article)
            second.return_value = decoded
            with self.assertRaises(AccessIssue):
                paired_pdf(raw, entry, record, Reading("text", "CC BY", "research-article", BY.replace("4.0", "3.0")))
            with self.assertRaises(AccessIssue):
                paired_pdf(raw, entry, Record(TITLE, doi="10.1234/test"), article)

    def test_font_glyph_names_require_two_complete_independent_matches(self):
        from litsearch.access_pdf import _tabular_digits

        record = Record(TITLE + " 1", doi=DOI)
        decoded = record.title + "\nDOI " + DOI
        encoded = decoded.replace("1", "/one.tnum")
        notes = []
        with patch("litsearch.access_pdf._independent_opening", return_value=decoded):
            self.assertEqual(_tabular_digits(b"unused", encoded, record, notes), decoded)
        self.assertEqual(len(notes), 1)
        for other in ("", decoded + "1", "Retraction\n" + decoded, decoded + "\nDOI 10.1111/other",
                      TITLE + "\nDOI " + DOI, encoded, decoded + "\n[[PAGE 2]]"):
            with patch("litsearch.access_pdf._independent_opening", return_value=other):
                self.assertEqual(_tabular_digits(b"unused", encoded, record, []), encoded)
        with patch("litsearch.access_pdf._independent_opening", return_value=decoded) as secondary:
            for invalid in ("Correction\n" + encoded, encoded.replace("/one.tnum", "/two.tnum"),
                            encoded + "\nDOI 10.1234/other"):
                self.assertEqual(_tabular_digits(b"unused", invalid, record, []), invalid)
            secondary.assert_not_called()

    def test_optional_pdf_never_follows_a_changed_url_or_a_missing_opt_in(self):
        for i, (content, include) in enumerate(((html(), False), (html(pdf_url=BASE + "xml"), True),
                                               (html(pdf_url="https://example.com/key"), True))):
            client = Mock()
            client.get_json.return_value = work()
            client.request.side_effect = [page(content), Response(XML, "text/xml", BASE + "xml", 200)]
            info = retrieve(self.paper, client, self.out / str(i), include_pdf=include)
            self.assertEqual(info["status"], "matched_pending_review")
            self.assertEqual(set(info["files"]), {"article.xml", "reading.txt"})
            self.assertNotIn("example.com", str(info))
            self.assertEqual(info["pdf"]["status"], "unavailable" if include else "not_requested")
            self.assertEqual([call.args[0] for call in client.request.call_args_list], [ENTRY, BASE + "xml"])

    @unittest.skipUnless(importlib.util.find_spec("reportlab"), "requires PDF fixture generator")
    def test_end_to_end_and_unusable_pdfs(self):
        for i, content in enumerate((article_pdf(DOI, license_line=NOTICE), article_pdf(DOI+"1", license_line=NOTICE),
                                     html(), article_pdf(DOI, license_line=NOTICE, flag="CC BY 3.0"),
                                     article_pdf(DOI, license_line="No licence"))):
            client = Mock()
            client.get_json.return_value = work()
            client.request.side_effect = [page(html()), Response(XML, "text/xml", BASE + "xml", 200),
                                          Response(content, "application/pdf", BASE + "pdf", 200)]
            folder = self.out / str(i)
            info = retrieve(self.paper, client, folder, include_pdf=True)
            self.assertEqual(info["status"], "matched_pending_review")
            self.assertEqual(info["platform"], "Frontiers")
            self.assertEqual(info["publisher_version"]["license"], "CC BY 4.0")
            self.assertEqual(info["ai_status"], "pending")
            self.assertIsNone(info["human_review"])
            self.assertEqual(info["science_approval"], "none")
            self.assertFalse(info["manifest_verified"])
            self.assertEqual((folder / "article.xml").read_bytes(), XML)
            self.assertEqual((folder / "article.pdf").exists(), i == 0)
            self.assertEqual(info["pdf"]["status"], "matched_pending_review" if i == 0 else "unavailable")
            self.assertEqual(client.request.call_args.args[0], BASE + "pdf")

    @unittest.skipUnless(importlib.util.find_spec("reportlab"), "requires PDF fixture generator")
    def test_timeout_can_only_use_the_same_pdf_as_the_pmc_inventory(self):
        import hashlib

        from tests.test_open_access import PMC, manifest

        doc = article_pdf(DOI, license_line=NOTICE)
        declared = hashlib.md5(doc, usedforsecurity=False).hexdigest()
        other = XML.replace(b"4.0/", b"3.0/")
        paper = Record(TITLE, doi=DOI, pmcid=PMC)
        choice = Choice(1, TITLE, "2020", DOI, "", PMC)
        self.assertIn(fr.HOST, preview((choice,), "auto", True))
        self.assertNotIn(fr.HOST, preview((choice,), "auto", False))
        self.assertNotIn(fr.HOST, preview((choice,), "pmc", True))
        for index, (provider, category, status, xml, actual, expected, count) in enumerate((
                ("auto", "timeout", None, XML, doc, None, 4),
                ("auto", "http", 503, XML, doc + b" ", "checksum_mismatch", 4),
                ("auto", "timeout", None, other, doc, "license_conflict", 3),
                ("pmc", "timeout", None, XML, doc, "timeout", 2),
                ("auto", "http", 403, XML, doc, "access_denied", 2),
                ("auto", "http", 429, XML, doc, "rate_limited", 2),
                ("auto", "http", 410, XML, doc, "removed", 2),
                ("auto", "cancelled", None, XML, doc, "cancelled", 2),
                ("auto", "corrupt", None, XML, doc, "checksum_mismatch", 2))):
            with self.subTest(category=category, status=status, expected=expected):
                inventory = manifest(xml)
                inventory.update(doi=DOI, pdf_url=inventory["pdf_url"].replace("a" * 32, declared))
                problem = (Response(b"bad", "application/pdf", "wrong", 200) if category == "corrupt"
                           else NetworkError("temporary", status=status, category=category))
                client = Mock()
                client.get_json.side_effect = [inventory, work()]
                client.request.side_effect = [Response(xml, "application/xml", "pmc", 200), problem,
                                              page(html()), Response(actual, "application/pdf", BASE + "pdf", 200)]
                info = retrieve(paper, client, self.out / str(index), provider=provider, include_pdf=True)
                self.assertEqual(info["platform"], "PMC Open Data")
                self.assertEqual(info["pdf"].get("reason"), expected)
                self.assertEqual(client.request.call_count, count)
                self.assertEqual(client.get_json.call_count, 1 if count == 2 else 2)
                self.assertEqual("article.pdf" in info["files"], expected is None)
                if expected is None:
                    self.assertEqual(info["pdf"]["platform"], "Frontiers")
                    self.assertTrue(info["pdf"]["inventory_verified"])
                    self.assertEqual(info["attempts"][2]["reason"], "timeout")

    def test_terminal_conflict_does_not_restart_on_a_different_service(self):
        client = Mock()
        client.get_json.return_value = work()
        client.request.return_value = page(html(doi=DOI+"1"))
        info = retrieve(self.paper, client, self.out)
        self.assertEqual(info["reason"], "identifier_conflict")
        self.assertEqual(client.get_json.call_count, 1)
        self.assertEqual(client.request.call_count, 1)

    def test_interactive_challenge_stops_this_host_even_with_a_200_response(self):
        client = ReadingClient()
        data = page(b"<!DOCTYPE html><html><head><title>Just a moment...</title></head></html>")
        with patch.object(HttpClient, "request", return_value=data) as send:
            for link in (ENTRY, BASE + "pdf"):
                with self.assertRaises(NetworkError) as caught:
                    client.request(link)
                self.assertEqual(caught.exception.category, "provider_paused")
            self.assertEqual(send.call_count, 1)
            self.assertEqual(client.paused, {fr.HOST})
