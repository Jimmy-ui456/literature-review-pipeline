"""First-party publication pages and PDF checks. All examples are synthetic."""
from __future__ import annotations

import copy
import importlib.util
import json
import tempfile
import unittest
from io import BytesIO
from pathlib import Path
from unittest.mock import Mock, patch

from litsearch import access_paper_sites as sites
from litsearch.access_batch import Choice, preview
from litsearch.access_checks import AccessIssue
from litsearch.access_pdf import publisher_pdf
from litsearch.access_report import platform_results
from litsearch.access_transport import ReadingClient, _endpoint, reading_redirect
from litsearch.models import Record
from litsearch.net import NetworkError, Response
from litsearch.open_access import retrieve
from tests.test_access_scielo import registry

J = sites.site("10.21105/joss.01234")
A = sites.site("10.18653/v1/2021.example-main.123")
TITLE = "Image classification using sparse graphs"
VENUE = "Proceedings of the Sample Conference"
LICENSE = "https://creativecommons.org/licenses/by/4.0/"
AUTHORS = ["Ada Brooks", "Jo Lee"]


def citation(site):
    return Record(TITLE, doi=site.doi, authors=list(AUTHORS), year="2021" if site.conference else "2020")


def registration(site):
    data = registry()
    work = data["message"]
    work.update({"DOI": site.doi, "URL": "https://doi.org/" + site.doi, "prefix": site.doi.split("/")[0],
                 "resource": {"primary": {"URL": site.page.rstrip("/")}}, "title": [TITLE],
                 "author": [{"given": "Ada", "family": "Brooks"}, {"given": "Jo", "family": "Lee"}]})
    if site.conference:
        for key in ("link", "alternative-id", "license", "ISSN"):
            del work[key]
        work.update({"member": "1643", "publisher": sites.ACL, "type": "proceedings-article", "page": "33-34",
                     "container-title": [VENUE], "published": {"date-parts": [[2021]]}})
    else:
        work.update({"member": "8722", "publisher": "The Open Journal", "container-title": [sites.JOSS],
                     "volume": "5", "issue": "44", "page": "1234", "alternative-id": [site.doi],
                     "ISSN": ["2475-9066"], "published": {"date-parts": [[2020, 1, 1]]}})
        work["link"][0]["URL"] = site.pdf
    return data


def html(site, **changes):
    fields = dict(doi=site.doi, title=TITLE, firstpage="1234", pdf_url=site.pdf)
    if site.conference:
        fields.update(firstpage="33", lastpage="34", conference_title=VENUE, publication_date="2021/7")
        license_text = ("Publisher: " + sites.ACL + " Materials published in or after 2016 are licensed "
                        "on a Creative Commons Attribution 4.0 International License")
    else:
        fields.update(journal_title=sites.JOSS, volume="5", issue="44", publication_date="2020/01/01",
                      issn="2475-9066", abstract_html_url=site.page)
        license_text = "This work is licensed under a Creative Commons Attribution 4.0 International License"
    fields.update(changes)
    meta = "".join(f'<meta name="citation_{name}" content="{value}">' for name, value in fields.items())
    authors = "".join(f'<meta name="citation_author" content="{name}">' for name in AUTHORS)
    return (f'<html><head>{meta}{authors}<meta property="og:url" content="{site.page}">'
            f'<meta property="og:title" content="{TITLE}"><link rel="canonical" href="{site.page}">'
            f'</head><body><a href="{site.pdf}">PDF</a><a href="https://doi.org/{site.doi}">DOI</a>'
            f'<a rel="license" href="{LICENSE}">{license_text}</a></body></html>').encode()


def pdf(site, *, title=TITLE, authors="Ada Brooks and Jo Lee", venue=VENUE, start=33, last=34, count=2,
        mark="", missing_doi=False, cc_link=LICENSE, no_license=False, wrong_footer=False, no_body=False,
        compact=False, legacy=False):
    from reportlab.lib.pagesizes import A4
    from reportlab.pdfgen.canvas import Canvas

    dest = BytesIO()
    c = Canvas(dest, pagesize=A4, invariant=1)
    for i in range(count):
        c.setFont("Helvetica", 9)
        if i == 0:
            if site.conference:
                c.drawString(42, 80, f"{venue}, pages {start}-{last} ©2021 {sites.ACL}")
            c.saveState()
            if legacy:
                c.translate(50, 770)
            c.setFont("Helvetica-Bold", 15)
            c.drawString(0 if legacy else 50, -20 if legacy else 750, title)
            c.setFont("Helvetica-Bold", 12)
            c.drawString(0 if legacy else 50, -63 if legacy else 707, authors)
            c.restoreState()
            c.setFont("Helvetica", 9)
            c.drawString(50, 687, mark)
            if not site.conference:
                if not missing_doi:
                    c.drawString(50, 672, f"DOI: {site.doi} Software")
                if legacy and not no_license:
                    for offset, line in enumerate(("License Authors of papers retain copy-",
                                                   "right and release the work un-", "der a Creative Commons Attri-",
                                                   "bution 4.0 International License (CC-BY).")):
                        c.drawString(50, 662 - 11 * offset, line)
                elif not no_license:
                    c.drawString(50, 652, "License Authors of papers retain copyright and release the work under a")
                    label = "(CC BY 4.0)." if compact else "( CC BY 4.0 )."
                    c.drawString(50, 640, "Creative Commons Attribution 4.0 International License " + label)
            if cc_link:
                c.linkURL(cc_link, (50, 635, 340, 648))
            c.drawString(50, 611, "Abstract")
        if not i or not no_body:
            for n in range(24):
                c.drawString(50, 585 - 16 * n, f"Test data, results and model parameters in run {n} on page {i}.")
        if site.conference:
            c.setFont("Helvetica", 11)
            c.drawString(288, 52, str(start + i + int(i > 0 and wrong_footer)))
        else:
            num = i + 1 + int(i > 0 and wrong_footer)
            footer = f"{sites.JOSS}, 5(44), 1234. https://doi.org/{site.doi}"
            if legacy:
                c.drawString(30, 42, footer)
                c.drawString(288, 31, str(num))
            else:
                c.drawString(30, 42, f"{footer}. {num}")
        c.showPage()
    c.save()
    return dest.getvalue()


class PaperSiteTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.out = Path(temp.name) / "read"

    def test_fixed_urls_and_no_redirects(self):
        for site in (A, J):
            for url in (site.registry, site.page, site.pdf):
                self.assertTrue(_endpoint(url), url)
                self.assertFalse(reading_redirect(url, site.pdf))
                for bad in (url + "?key=secret", url + "#1", url + "../", url.replace("https:", "http:"),
                            url.replace(".org/", ".org.fake/"), url.replace(".org/", ".org@other.org/")):
                    self.assertFalse(_endpoint(bad), bad)
        for doi in ("10.21105/joss.00000", "10.21105/joss.1234", "10.21105/jose.12345", A.doi + "/file",
                    "10.18653/v1/2018.example.3", "10.18653/v1/2023.example-main.0", A.doi + "%2F"):
            self.assertIsNone(sites.site(doi))
        self.assertFalse(_endpoint(A.page.rstrip("/")))
        self.assertFalse(_endpoint(J.page + "/"))
        self.assertFalse(_endpoint(A.pdf + ".pdf"))

    def test_offline_preview_matches_pdf_and_selection(self):
        for source, via, host in ((A, "acl", "aclanthology.org"), (J, "joss", "joss.theoj.org")):
            items = (Choice(1, TITLE, "", source.doi, "", ""),)
            self.assertNotIn(host, preview(items, "auto", False))
            for name in (via, "auto", "publisher"):
                shown = preview(items, name, True)
                self.assertIn(host, shown)
                self.assertIn("api.crossref.org", shown)
            self.assertNotIn("ncbi.", preview(items, via, True))
            self.assertNotIn("ebi.", preview(items, via, True))

    def test_explicit_wrong_or_indexed_selection_does_not_send(self):
        client = Mock()
        for i, (via, source, want, pmcid, pmid) in enumerate((
                ("acl", J, True, "", ""), ("joss", A, True, "", ""), ("acl", A, False, "", ""),
                ("joss", J, False, "", ""), ("acl", A, True, "PMC1234", ""), ("joss", J, True, "", "1234"))):
            r = citation(source)
            r.pmcid, r.pmid = pmcid, pmid
            result = retrieve(r, client, self.out.with_name(str(i)), provider=via, include_pdf=want)
            self.assertEqual(result["reason"], "not_applicable" if want else "missing_file")
        self.assertFalse(client.mock_calls)

    def test_legacy_joss_deposit_pair_is_metadata_only(self):
        data = registration(J)
        work = data["message"]
        old_page = J.page.replace("https://", "http://")
        old_pdf = "http://www.theoj.org/joss-papers/joss.01234/10.21105.joss.01234.pdf"
        work["resource"]["primary"]["URL"] = old_page
        work["link"][0]["URL"] = old_pdf
        verified = sites.registration(data, citation(J))
        self.assertEqual(verified.site.page, J.page)
        self.assertEqual(verified.site.pdf, J.pdf)
        self.assertFalse(sites.endpoint(old_pdf))
        self.assertFalse(sites.endpoint(old_page))
        for landing, pdf_url in ((old_page, J.pdf), (J.page, old_pdf), (old_page + "/", old_pdf),
                                 (old_page, old_pdf.replace("01234", "01235", 1)),
                                 (old_page, old_pdf + "?key=1"), (old_page, old_pdf.replace("www.", "other."))):
            work["resource"]["primary"]["URL"] = landing
            work["link"][0]["URL"] = pdf_url
            with self.subTest(pdf_url=pdf_url), self.assertRaises(AccessIssue):
                sites.registration(data, citation(J))

    @unittest.skipUnless(importlib.util.find_spec("reportlab"), "reportlab")
    def test_legacy_joss_requires_registered_layout_full_terms_and_each_footer(self):
        data = registration(J)
        data["message"]["resource"]["primary"]["URL"] = J.page.replace("https:", "http:")
        data["message"]["link"][0]["URL"] = "http://www.theoj.org/joss-papers/joss.01234/10.21105.joss.01234.pdf"
        record = citation(J)
        paper = sites.registration(data, record)
        modern = sites.registration(registration(J), record)
        raw = pdf(J, legacy=True)
        notes = []
        self.assertEqual(publisher_pdf(raw, record, journal_notes=notes, paper=paper), 2)
        self.assertTrue(any("旧版" in note for note in notes))
        with self.assertRaises(AccessIssue):
            publisher_pdf(raw, record, journal_notes=[], paper=modern)
        for change in ({"no_license": True}, {"cc_link": ""}, {"mark": "CC BY-ND 4.0"},
                       {"wrong_footer": True}, {"authors": "Ada Brooks and Jo Li"}, {"title": TITLE + " Data"}):
            with self.subTest(change=change), self.assertRaises(AccessIssue):
                publisher_pdf(pdf(J, legacy=True, **change), record, journal_notes=[], paper=paper)

    def test_registry_authority_title_identity_and_grants_are_independent(self):
        for site in (A, J):
            data = registration(site)
            self.assertEqual(sites.registration(data, citation(site)).site, site)
            for name, value in (("DOI", A.doi if site == J else J.doi), ("resource", None), ("author", [{}]),
                                ("author", list(reversed(data["message"]["author"]))), ("publisher", "other"),
                                ("source", "Untrusted"), ("container-title", [None]), ("page", "34-33"),
                                ("resource", {"primary": {"URL": site.pdf}}), ("member", False),
                                ("published", {"date-parts": [[2021, True]]}), ("issued", None),
                                ("license", []), ("update-to", []), ("relation", {"is-retracted-by": []}),
                                ("title", [TITLE + " v2"]), ("error", True)):
                changed = copy.deepcopy(data)
                changed["message"][name] = value
                with self.subTest(site=site, field=name), self.assertRaises(AccessIssue):
                    sites.registration(changed, citation(site))
        changed = registration(J)
        changed["message"]["link"][0]["URL"] = A.pdf
        with self.assertRaises(AccessIssue):
            sites.registration(changed, citation(J))

    def test_registration_rejects_conflicting_selected_record(self):
        for site in (A, J):
            for name, value in (("year", "2019"), ("pages", "40-42"), ("authors", ["Jo Lee"]),
                                ("journal", "Other"), ("standard_numbers", ["1111-1111"]), ("issue", "x")):
                rec = citation(site)
                setattr(rec, name, value)
                with self.subTest(site=site, field=name), self.assertRaises(AccessIssue):
                    sites.registration(registration(site), rec)

    def test_publisher_page_and_links_must_agree(self):
        for site in (A, J):
            paper = sites.registration(registration(site), citation(site))
            original = html(site)
            sites.confirm_page(original, paper)
            for raw in (html(site, doi="10.1000/bad"), html(site, publication_date="2019/01"),
                        html(site, firstpage="666"), html(site, title=TITLE.lower()), html(site, pdf_url=site.page),
                        original.replace(b"Ada Brooks", b"AdaBrooks"), original.replace(b'rel="license"', b""),
                        original.replace(b"by/4.0", b"by-nc/4.0"), original.replace(b"licensed", b"unlicensed"),
                        original + b"<p>Paper withdrawn</p>", original + b'<meta name="citation_doi" content="extra">',
                        original + b'<link rel="canonical" href="https://example.org/other">',
                        original.replace(b'<a href=', b'<a href="bad" href=', 1), original + b"\xff",
                        original + b"<script>"):
                with self.subTest(site=site, data=raw[-60:]), self.assertRaises(AccessIssue):
                    sites.confirm_page(raw, paper)

    def test_html_entities_decoded_once_and_no_conflicting_metadata(self):
        data = registration(J)
        rec = citation(J)
        rec.title += " & Images"
        data["message"]["title"] = [TITLE + " &amp;\nImages"]
        self.assertEqual(sites.registration(data, rec).title, rec.title)
        data["message"]["title"] = [TITLE + " &amp;amp; Images"]
        with self.assertRaises(AccessIssue):
            sites.registration(data, rec)
        paper = sites.registration(registration(A), citation(A))
        for tag in (b'<meta name="citation_volume" content="4">', b'<meta name="citation_pmid" content="123">',
                    b'<meta name="ignored" property="citation_doi" content="bad">', b"All rights reserved"):
            with self.assertRaises(AccessIssue):
                sites.confirm_page(html(A) + tag, paper)

    def test_conference_tracks_and_date_ranges_preserve_printed_group_and_year(self):
        from litsearch.access_site_pdf import _conference_marker
        from dataclasses import replace
        paper = replace(sites.registration(registration(A), citation(A)),
                        site=sites.site("10.18653/v1/2021.acl-long.12"),
                        venue=VENUE + " (Volume 1: Long Papers)")
        tail = ", pages 33–34 July 27 - August 1, 2021 ©2021 " + sites.ACL
        for heading in ("V olume 1: Long Papers", "(Long Papers)", "(Volume 1: Long Papers)"):
            self.assertTrue(_conference_marker(VENUE + " " + heading + tail, paper, []))
        for heading in ("Volume 2: Long Papers", "(Short Papers)", "(Volume 1: Long Paper)", "Long Papers"):
            self.assertFalse(_conference_marker(VENUE + " " + heading + tail, paper, []))
        for bad in ("July 33", "July 22, 2020", "June 3 (superseded)", "Published"):
            self.assertFalse(_conference_marker(paper.venue + tail.replace("July 27 - August 1", bad), paper, []))

    def test_initial_spacing_does_not_hide_case_order_or_missing_letters(self):
        self.assertEqual(sites.author_spacing("Mary J.R. Li"), "Mary J. R. Li")
        self.assertEqual(sites.author_spacing("J.R.P. Brooks"), "J. R. P. Brooks")
        for other in ("J.r. Li", "J.R Li", "R.J. Li", "J. Li", "J.R.Li"):
            self.assertNotEqual(sites.author_spacing(other), "J. R. Li")

    def test_page_conflict_stops_auto_before_file_or_fallback(self):
        client = Mock()
        client.get_json.return_value = registration(A)
        client.request.return_value = Response(html(A, lastpage="99"), "text/html", A.page, 200)
        report = retrieve(citation(A), client, self.out, include_pdf=True)
        self.assertEqual(report["reason"], "version_conflict")
        client.get_json.assert_called_once()
        client.request.assert_called_once()
        self.assertEqual([p.name for p in self.out.iterdir()], ["access.json"])

    @unittest.skipUnless(importlib.util.find_spec("reportlab"), "reportlab")
    def test_both_strict_routes_through_real_client_offline(self):
        for source, via in ((A, "auto"), (J, "publisher"), (A, "acl"), (J, "joss")):
            target = self.out.with_name(via)
            content = pdf(source, compact=via == 'joss')
            files = [(source.registry, json.dumps(registration(source)).encode(), "application/json"),
                     (source.page, html(source), "text/html"), (source.pdf, content, "application/pdf")]
            client = ReadingClient()

            def send(url, **options):
                client._next.clear()
                requested, raw, kind = files.pop(0)
                self.assertEqual((url, options["accept"]), (requested, kind))
                return Response(raw, kind, url, 200)

            with self.subTest(source=source, via=via), patch.object(client, "_send", side_effect=send):
                result = retrieve(citation(source), client, target, provider=via, include_pdf=True)
                self.assertFalse(files)
                self.assertEqual(result["status"], "matched_pending_review")
                self.assertEqual((target / "article.pdf").read_bytes(), content)
                self.assertEqual(result["platform"], source.name)
                tally = {p["platform"]: p for p in platform_results([dict(result, number=1)])}
                self.assertEqual(tally["Crossref"]["information"], [1])
                self.assertFalse(tally["Crossref"]["published"])
                self.assertEqual(tally[source.name]["published"], [1])
                self.assertEqual(result["text_origin"], "none")
                self.assertEqual(result["license_url"], LICENSE)
                self.assertEqual(result["pdf"]["license_record"]["registry"], source.registry)
                self.assertEqual(result["pdf"]["printed_doi"], source == J)
                self.assertEqual(result["pdf"]["printed_license"], source == J)
                self.assertEqual(result["pdf"]["pages"], 2)
                self.assertFalse(result["manifest_verified"])
                self.assertEqual(result["ai_status"], "pending")
                self.assertEqual(result["science_approval"], "none")
                self.assertIsNone(result["human_review"])

    @unittest.skipUnless(importlib.util.find_spec("reportlab"), "reportlab")
    def test_no_printed_doi_exception_outside_confirmed_acl(self):
        rec = citation(A)
        with self.assertRaises(AccessIssue):
            publisher_pdf(pdf(A), rec, journal_notes=[])
        paper = sites.registration(registration(A), rec)
        for issue in ("doi: 10.1000/other", "PMID: 999", "10.1234%2Fother", "doi: " + A.doi):
            with self.subTest(issue=issue), self.assertRaises(AccessIssue):
                publisher_pdf(pdf(A, mark=issue), rec, journal_notes=[], paper=paper)
        with self.assertRaises(AccessIssue):
            publisher_pdf(pdf(A), citation(J), journal_notes=[], paper=paper)

    @unittest.skipUnless(importlib.util.find_spec("reportlab"), "reportlab")
    def test_no_partial_wrong_edition_or_conflicting_terms(self):
        for source in (A, J):
            rec = citation(source)
            paper = sites.registration(registration(source), rec)
            cases = [{"authors": "Jo Lee and Ada Brooks"}, {"authors": "Ada Brooks and Jo Lee and Sam Gray"},
                     {"title": TITLE + " Appendix"}, {"no_body": True}, {"wrong_footer": True},
                     {"cc_link": LICENSE.replace("4.0", "3.0")}, {"mark": "All rights reserved"},
                     {"mark": "CC BY-NC 4.0"}, {"mark": "RETRACTED"}, {"mark": "CC BY 3.0"}]
            cases += ([{"count": 3}, {"start": 31}, {"venue": "Another conference"}] if source == A else
                      [{"missing_doi": True}, {"no_license": True}, {"cc_link": ""}])
            for case in cases:
                with self.subTest(site=source, case=case), self.assertRaises(AccessIssue):
                    publisher_pdf(pdf(source, **case), rec, journal_notes=[], paper=paper)

    @unittest.skipUnless(importlib.util.find_spec("reportlab"), "reportlab")
    def test_page_middle_initial_needs_ordered_identifiers_and_the_longer_pdf_name(self):
        work = registration(J)
        labels = ("Ada C. Brooks", "Jo I. Lee")
        ids = ("0000-0000-0000-001X", "0000-0000-0000-0028")
        anchors = []
        markup = html(J)
        for i, (label, key) in enumerate(zip(labels, ids)):
            work["message"]["author"][i]["ORCID"] = "https://orcid.org/" + key
            markup = markup.replace(AUTHORS[i].encode(), label.encode())
            anchors.append((f'<a href="/papers/by/{label.replace(".", "%2E")}">{label}</a> '
                            f'(<a href="http://orcid.org/{key}">{key}</a>)').encode())
        page = markup.replace(b"</body>", b", ".join(anchors) + b"</body>")
        registered = sites.registration(work, citation(J))
        edition, notes = sites.confirm_edition(page, registered)
        self.assertIn("ORCID", notes[0])
        self.assertEqual(edition.authors, tuple(AUTHORS))
        self.assertEqual(edition.pdf_authors, labels)
        self.assertEqual(publisher_pdf(pdf(J, authors=" and ".join(labels)), citation(J),
                                       journal_notes=[], paper=edition), 2)
        for bad in ("Ada Brooks and Jo Lee", "Ada B. Brooks and Jo I. Lee", "Jo I. Lee and Ada C. Brooks"):
            with self.assertRaises(AccessIssue):
                publisher_pdf(pdf(J, authors=bad), citation(J), journal_notes=[], paper=edition)
        for wrong in (page.replace(anchors[1], b""), page.replace(b"0028", b"001X"),
                      page.replace(b"0028", b"001X", 1), page.replace(b"C.", b"Clare"),
                      page.replace(b"Ada", b"Ava"), page.replace(b"Ada C.", b"Ada J.", 1),
                      page.replace(b", ".join(anchors), b", ".join(reversed(anchors))),
                      page.replace(anchors[0], anchors[0] * 2)):
            with self.assertRaises(AccessIssue):
                sites.confirm_edition(wrong, registered)
        work["message"]["author"][0]["given"] = "Ada J."
        record = citation(J)
        record.authors[0] = "Ada J. Brooks"
        with self.assertRaises(AccessIssue):
            sites.confirm_edition(page, sites.registration(work, record))

    def test_joss_second_initial_needs_the_same_orcid_at_that_position(self):
        record = citation(J)
        record.authors = ["Ada J. R. Brooks", "Jo Lee"]
        work = registration(J)
        key = "0000-0000-0000-001X"
        work["message"]["author"][0].update(given="Ada J. R.", ORCID="https://orcid.org/" + key)
        paper = sites.registration(work, record)
        label = "Ada J.r. Brooks"
        anchor = (f'<a href="/papers/by/Ada J%2Er%2E Brooks">{label}</a> '
                  f'(<a href="http://orcid.org/{key}">{key}</a>)').encode()
        page = html(J).replace(b"Ada Brooks", label.encode()).replace(b"</body>", anchor + b"</body>")
        self.assertIn("ORCID", sites.confirm_page(page, paper)[0])
        for bad in (page.replace(anchor, b""), page.replace(b"001X", b"0009", 1),
                    page.replace(b"J.r.", b"J.s."), page.replace(b"J.r.", b"j.R."),
                    page.replace(b"Ada J.r.", b"AdA J.r."), page.replace(b"J%2Er", b"J%2Et"),
                    page.replace(b"Jo Lee", b"Jo Lui")):
            with self.assertRaises(AccessIssue):
                sites.confirm_page(bad, paper)
        work["message"]["author"][0].pop("ORCID")
        with self.assertRaises(AccessIssue):
            sites.confirm_page(page, sites.registration(work, record))

    def test_workshop_requires_matching_event_and_exact_proceedings(self):
        work = registration(A)
        name = "The First Workshop on Examples"
        month = {"date-parts": [[2021, 7]]}
        work["message"].update({"container-title": [name], "event": {"name": name, "start": month, "end": month}})
        paper = sites.registration(work, citation(A))
        volume = "Proceedings of the First Workshop on Examples"
        body = f"<p>Volume: {volume} Month: July Year: 2021 Editors: J</p>".encode()
        page = html(A, conference_title=volume).replace(b"</body>", body + b"</body>")
        self.assertTrue(sites.confirm_page(page, paper))
        for bad in (page.replace(body, b""), page.replace(b"First", b"Other"), page.replace(b"July", b"April"),
                    page.replace(b"2021/7", b"2021/8"), page.replace(b'content="34"', b'content="35"')):
            with self.assertRaises(AccessIssue):
                sites.confirm_page(bad, paper)
        for bad in (None, {}, {"name": name, "start": month, "end": {"date-parts": [[2021, 8]]}},
                    {"name": "Other", "start": month, "end": month}):
            work["message"]["event"] = bad
            with self.assertRaises(AccessIssue):
                sites.confirm_page(page, sites.registration(work, citation(A)))

    def test_workshop_heading_only_rejoins_a_confirmed_kern_in_the_footer(self):
        from dataclasses import replace
        from litsearch.access_site_pdf import _workshop_heading
        paper = replace(sites.registration(registration(A), citation(A)),
                        venue="The First Workshop on Examples", event_month=7)
        text = "The F irst Workshop on Examples, pages 33–34"
        page = Mock()
        for kern, y, corrected in ((105, 37, True), (-250, 37, False), (105, 650, False), (310, 37, False)):
            def emit(visitor_operand_before):
                visitor_operand_before(b"TJ", [[b"The", -250, b"F", kern, b"irst"]],
                                        [1, 0, 0, 1, 0, 0], [1, 0, 0, 1, 42, y])
            page.extract_text.side_effect = emit
            notes = []
            self.assertEqual(_workshop_heading(page, text, paper, notes),
                             text.replace("F irst", "First") if corrected else text)
            self.assertEqual(bool(notes), corrected)

    @unittest.skipUnless(importlib.util.find_spec("reportlab"), "reportlab")
    def test_acl_printed_surname_in_capitals_still_needs_full_ordered_names(self):
        record = citation(A)
        paper = sites.registration(registration(A), record)
        notes = []
        count = publisher_pdf(pdf(A, authors="Ada BROOKS and Jo Lee"), record, journal_notes=notes, paper=paper)
        self.assertEqual(count, 2)
        self.assertTrue(any("大写" in note for note in notes))
        for bad in ("ADA Brooks and Jo Lee", "Ada BROOK and Jo Lee", "Ada BrooKs and Jo Lee",
                    "Brooks ADA and Jo Lee", "Ada LEE and Jo Brooks", "Ada BROOKS and J. Lee"):
            with self.subTest(bad=bad), self.assertRaises(AccessIssue):
                publisher_pdf(pdf(A, authors=bad), record, journal_notes=[], paper=paper)
        with self.assertRaises(AccessIssue):
            sites.confirm_page(html(A).replace(b"Ada Brooks", b"Ada BROOKS"), paper)

    def test_no_fallback_on_denial(self):
        client = Mock()
        client.get_json.side_effect = NetworkError("denied", status=403)
        report = retrieve(citation(A), client, self.out, include_pdf=True)
        self.assertEqual(report["reason"], "access_denied")
        client.get_json.assert_called_once()
        client.request.assert_not_called()
