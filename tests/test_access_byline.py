"""A name format difference needs independent registry and publication evidence."""
from __future__ import annotations

import copy
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock

from litsearch import access_byline, access_openaire as lookup
from litsearch.access_batch import catalog
from litsearch.access_checks import AccessIssue, manifest_url
from litsearch.open_access import retrieve
from tests.test_access_batch import save
from tests.test_access_integrity import response
from tests.test_access_openaire import ARTICLE, DOI, PMC, RECORD, TITLE, graph, manifest
from tests.test_access_scielo import registry


PAPER = replace(RECORD, issue="2", pages="10", source_ids=["DOAJ:" + "a"*32])
ID = "0000-0000-0000-001X"
URI = "https://orcid.org/" + ID


def index():
    data = graph()
    row = data["results"][0]
    row["container"].pop("ep")
    row["authors"][0].update(fullName="Ana Fox 0003", pid={"id": {"scheme": "orcid_pending", "value": ID}})
    return data


def registered():
    data = registry()
    data["message"].update({"DOI": DOI, "URL": "https://doi.org/" + DOI, "prefix": "10.1000",
                            "publisher": "Test Publisher", "title": [TITLE], "author": [
                                {"given": "Ana", "family": "Fox", "ORCID": URI}],
                            "issued": {"date-parts": [[2023]]}, "container-title": [RECORD.journal],
                            "volume": "3", "issue": "2", "page": "10"})
    return data


def publication():
    info = (f'<contrib-group><contrib contrib-type="author"><name><surname>Fox</surname>'
            f'<given-names>Ana</given-names></name><contrib-id contrib-id-type="orcid" authenticated="true">'
            f'{URI}</contrib-id></contrib></contrib-group><pub-date><year>2023</year></pub-date>'
            f'<volume>3</volume><issue>2</issue><elocation-id>10</elocation-id>')
    return (ARTICLE.replace(b"<front>", b"<front><journal-meta><issn>1234-5679</issn></journal-meta>")
            .replace(b"</article-meta>", info.encode() + b"</article-meta>"))


class BylineTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.out = Path(temp.name)

    def collect(self, tag, *, data=None, work=None, xml=None, record=PAPER):
        xml = xml or publication()
        client = Mock()
        client.get_json.side_effect = [data or index(), work or registered(), dict(manifest(xml), pmid=1001)]
        client.request.return_value = response(xml)
        original = copy.deepcopy(record)
        result = retrieve(record, client, self.out / tag, provider="openaire")
        self.assertEqual(record, original)
        return result, [call.args[0] for call in client.get_json.call_args_list]

    def test_numbers_are_only_a_hint_and_cannot_authorize_an_id_lookup_by_themselves(self):
        self.assertTrue(access_byline.valid_orcid(ID))
        self.assertFalse(access_byline.valid_orcid(ID[:-1] + "0"))
        with self.assertRaises(AccessIssue):
            lookup.match(index(), PAPER)
        save(self.out / "search/screen", [PAPER.to_dict()])
        plan = catalog(self.out / "search").select([1], provider="openaire").preview()
        self.assertIn("api.crossref.org", plan)
        self.assertNotIn("Ana Fox", plan)
        info, urls = self.collect("confirmed")
        self.assertEqual(urls, [lookup.url(DOI), lookup.registry_url(DOI), manifest_url(PMC)])
        self.assertEqual(info["byline_confirmation"]["orcid_positions"], [1])
        self.assertEqual(info["status"], "matched_pending_review")
        self.assertIsNone(info["human_review"])
        self.assertNotIn("serial_confirmation", info)

    def test_no_publication_lookup_if_author_incomplete_or_changed(self):
        for i, patch in enumerate(({"fullName": "A Fox 0003"}, {"fullName": "Ana Fox 0000"},
                                   {"fullName": "Ana Fox 0003a"}, {"fullName": "Ana Fox 123"},
                                   {"fullName": "Anna Fox 0003"}, {"pid": {"id": {"value": ID}}},
                                   {"pid": {"id": {"scheme": "orcid", "value": ID[:-1]+"0"}}}, {"pid": None})):
            data = index()
            data["results"][0]["authors"][0].update(patch)
            info, urls = self.collect(f"changed{i}", data=data)
            self.assertFalse(info["files"])
            self.assertEqual(urls, [lookup.url(DOI)])
        for i, fields in enumerate(({"source_ids": []}, {"volume": ""}, {"issue": ""}, {"pages": ""})):
            info, urls = self.collect(f"incomplete{i}", record=replace(PAPER, **fields))
            self.assertFalse(info["files"])
            self.assertEqual(urls, [lookup.url(DOI)])

    def test_registration_needs_exact_identifiers_byline_and_license(self):
        for i, correction in enumerate(({"author": [{"given": "Ana", "family": "Fox"}]},
                                        {"author": [{"given": "Ana", "family": "Fox", "ORCID": "other"}]},
                                        {"license": []}, {"update-to": []}, {"issue": "3"},
                                        {"container-title": ["Other Journal"]}, {"ISSN": ["9876-5434"]})):
            reg = registered()
            reg["message"].update(correction)
            info, urls = self.collect(f"registry{i}", work=reg)
            self.assertFalse(info["files"])
            self.assertEqual(urls, [lookup.url(DOI), lookup.registry_url(DOI)])

    def test_publisher_xml_must_attest_the_complete_ordered_byline_and_citation(self):
        for i, (old, new) in enumerate(((URI, URI[:-1]+"4"), ("authenticated=\"true\"", "authenticated=\"false\""),
                                        ("Fox", "Fox Jr"), ("Ana", "Anna"), ("1234-5679", "1234-5678"),
                                        ("by/4.0/", "by/3.0/"), ("issue>2", "issue>5"),
                                        ("year>2023", "year>2024"), ("elocation-id>10", "elocation-id>11"),
                                        ("</contrib>", '</contrib><contrib contrib-type="author"/>'))):
            xml = publication().replace(old.encode(), new.encode())
            self.assertNotEqual(xml, publication(), old)
            info, urls = self.collect(f"xml{i}", xml=xml)
            self.assertFalse(info["files"])
            self.assertNotIn("byline_confirmation", info)
            self.assertEqual(len(urls), 3)

    def test_family_first_requires_exact_fields_and_does_not_reverse_the_byline(self):
        data = index()
        data["results"][0]["authors"] = [{"rank": 1, "fullName": "FOX, Ana"}]
        info, _ = self.collect("comma", data=data)
        self.assertIn("article.xml", info["files"])
        self.assertTrue(info["byline_confirmation"]["family_first"])
        self.assertEqual(info["byline_confirmation"]["orcid_positions"], [])
        self.assertEqual(info["byline_confirmation"]["article_number"], "10")
        for i, label in enumerate(("Fox, A", "Fox, Ana, Jr", "Ana, Fox", "Ana Fóx 0021", "Fox Ana", "Fox, Anna")):
            broken = copy.deepcopy(data)
            broken["results"][0]["authors"][0]["fullName"] = label
            mismatch, urls = self.collect(f"comma_bad{i}", data=broken)
            self.assertFalse(mismatch["files"], label)
            self.assertEqual(len(urls), 1)
        for authors in ([{"rank": 1, "fullName": "Li, Bo"}, {"rank": 2, "fullName": "Fox, Ana"}],
                        [{"rank": 1, "fullName": "Fox, Ana"}, {"rank": 2, "fullName": "Li, B."}]):
            record = replace(PAPER, authors=["Ana Fox", "Bo Li"])
            indexed = replace(PAPER, authors=[a["fullName"] for a in authors])
            self.assertIsNone(access_byline.proposal(authors, record, indexed))
        wrong = publication().replace(b"<surname>Fox", b"<surname>Ana").replace(b"<given-names>Ana", b"<given-names>Fox")
        self.assertFalse(self.collect("xml_changed", data=data, xml=wrong)[0]["files"])

    def test_if_elocation_absent_in_both_indexes_registry_and_xml_must_prove_it(self):
        data = index()
        data["results"][0]["authors"] = [{"rank": 1, "fullName": "Fox, Ana"}]
        data["results"][0]["container"].pop("sp")
        reg = registered()
        reg["message"].pop("page")
        reg["message"]["article-number"] = "10"
        reg["message"]["license"][0]["URL"] = "https://creativecommons.org/licenses/by/4.0"
        record = replace(PAPER, pages="")
        info, _ = self.collect("elocation", data=data, work=reg, record=record)
        self.assertIn("article.xml", info["files"])
        for i, bad in enumerate(("?other", "#other", "//", "a", ".1/", "/../")):
            wrong = copy.deepcopy(reg)
            wrong["message"]["license"][0]["URL"] += bad
            info, urls = self.collect(f"url{i}", data=data, work=wrong, record=record)
            self.assertFalse(info["files"])
            self.assertEqual(len(urls), 2)
        reg["message"]["article-number"] = "11"
        info, _ = self.collect("bad_elocation", data=data, work=reg, record=record)
        self.assertFalse(info["files"])

    def test_unprinted_first_issue_needs_epub_date_collection_and_exact_elocation(self):
        data = index()
        data["results"][0]["authors"] = [{"rank": 1, "fullName": "Fox, Ana"}]
        data["results"][0]["container"].pop("sp")
        reg = registered()
        reg["message"].pop("page")
        date = {"date-parts": [[2023, 11, 3]]}
        reg["message"].update({"article-number": "10", "issue": "1", "published-online": date,
                               "issued": date, "published": date})
        record = replace(PAPER, pages="", issue="1")
        dates = (b'<pub-date pub-type="epub"><day>3</day><month>11</month><year>2023</year></pub-date>'
                 b'<pub-date pub-type="collection"><year>2023</year></pub-date>'
                 b'<issue-id pub-id-type="pmc-issue-id">11123</issue-id>')
        journal = b'<journal-title-group><journal-title>Test Journal</journal-title></journal-title-group>'
        xml = (publication().replace(b"<issue>2</issue>", b"").replace(b"<pub-date><year>2023</year></pub-date>", dates)
               .replace(b"<journal-meta>", b"<journal-meta>" + journal))
        info, _ = self.collect("journal", data=data, work=reg, record=record, xml=xml)
        self.assertIn("article.xml", info["files"])
        for i, (original, change) in enumerate(((b"<day>3", b"<day>2"), (b"Test Journal", b"Wrong Journal"),
                                                (b"<volume>", b"<issue>2</issue><volume>"),
                                                (b"pmc-issue-id", b"other"), (b"collection", b"epub"),
                                                (b"elocation-id>10", b"elocation-id>11"))):
            wrong, _ = self.collect(f"date{i}", data=data, work=reg, record=record,
                                    xml=xml.replace(original, change))
            self.assertFalse(wrong["files"])

    def deposit(self):
        data, work = index(), registered()
        product = data["results"][0]
        dated = "2023-01-01"
        product["authors"] = [{"rank": 1, "fullName": "Fox, Ana"}]
        product["pids"].pop()
        product["publicationDate"] = dated
        cr, med = product["instances"]
        doi = "https://doi.org/" + DOI
        cr.update(urls=[doi], collectedFrom={"key": "openaire____::081b82f96300b6a6e3d282bad31cb6e2",
                                            "value": "Crossref"}, publicationDate=dated)
        med["pids"].pop()
        med.pop("accessRight")
        owner = {"key": "opendoar____::eda80a3d5b344bc40f3bc04f65b7a357", "value": "PubMed Central"}
        product["instances"].append(dict(
            type="Article", alternateIdentifiers=[{"scheme": "doi", "value": DOI}],
            hostedBy=owner, collectedFrom=owner, publicationDate=dated, license="CC BY",
            accessRight=product["bestAccessRight"], urls=[doi, "https://pubmed.ncbi.nlm.nih.gov/1001/",
                                                        "https://pmc.ncbi.nlm.nih.gov/articles/PMC123/"]))
        day = {"date-parts": [[2023, 1, 1]]}
        work["message"].update({"published": day, "issued": day, "published-online": day})
        work["message"]["license"][0].update({"delay-in-days": 4, "start": {
            "date-parts": [[2023, 1, 5]], "date-time": "2023-01-05T00:00:00Z", "timestamp": 1672876800000}})
        return data, work

    def test_deposit_needs_independent_registration_inventory_and_xml(self):
        data, work = self.deposit()
        info, urls = self.collect("deposit", data=data, work=work)
        self.assertEqual(urls, [lookup.url(DOI), lookup.registry_url(DOI), manifest_url(PMC, 1)])
        self.assertIn("article.xml", info["files"])
        self.assertEqual(info["byline_confirmation"]["effective"], "2023-01-05T00:00:00Z")
        self.assertEqual(info["pmcid_hint"], "openaire_pmc_deposit")
        self.assertEqual(info["ai_status"], "pending")
        with self.assertRaises(AccessIssue):
            lookup.match(data, PAPER)
        other, _ = self.collect("xml-id", data=data, work=work, xml=publication().replace(b"1001", b"1009"))
        self.assertFalse(other["files"])
        # A date on an unrelated path cannot activate a delayed licence.
        self.assertFalse(self.collect("other", work=work)[0]["files"])

    def test_do_not_follow_graph_links_or_mix_deposits(self):
        for n, mutate in enumerate((
                lambda a, b, c: c["urls"].append("https://pmc.ncbi.nlm.nih.gov/articles/PMC100/"),
                lambda a, b, c: c["urls"].__setitem__(0, "https://doi.org/10.1000/other"),
                lambda a, b, c: c["urls"].__setitem__(1, "https://pubmed.ncbi.nlm.nih.gov/1002/"),
                lambda a, b, c: c["urls"].__setitem__(2, c["urls"][2] + "?foo"),
                lambda a, b, c: c["urls"].__setitem__(2, c["urls"][2].replace(".gov/", ".gov.example/")),
                lambda a, b, c: c.update(urls=[None, [], {}]),
                lambda a, b, c: c.update(pids=[{"scheme": "pmcid", "value": "PMC100"}]),
                lambda a, b, c: c.update(license="CC BY-NC"),
                lambda a, b, c: c.update(hostedBy=a["collectedFrom"]),
                lambda a, b, c: c.update(accessRight={"label": "CLOSED"}),
                lambda a, b, c: c.update(publicationDate="2023-01-02"),
                lambda a, b, c: b.update(accessRight={"label": "CLOSED"}),
                lambda a, b, c: b.update(alternateIdentifiers=[]),
                lambda a, b, c: a.update(license="CC BY-NC"),
                lambda a, b, c: a.update(refereed="nonPeerReviewed"))):
            data, work = self.deposit()
            mutate(*data["results"][0]["instances"])
            info, urls = self.collect(f"graph{n}", data=data, work=work)
            self.assertFalse(info["files"], n)
            self.assertEqual(urls, [lookup.url(DOI)], n)

    def test_delay_must_match_all_publication_dates_and_have_elapsed(self):
        for n, mutate in enumerate((
                lambda w, g: g.update({"delay-in-days": 3}),
                lambda w, g: g.update({"delay-in-days": -4}),
                lambda w, g: g.update({"delay-in-days": 4.0}),
                lambda w, g: g.update({"delay-in-days": True}),
                lambda w, g: w.pop("published-online"),
                lambda w, g: w.update(issued={"date-parts": [[2023, 1, 2]]}),
                lambda w, g: w.update(published={"date-parts": [[2023, True, 1]]}),
                lambda w, g: w.update({"published-print": {"date-parts": [[2023, 1, 2]]}}),
                lambda w, g: g.update({"delay-in-days": 28124, "start": {
                    "date-parts": [[2100, 1, 1]], "date-time": "2100-01-01T00:00:00Z", "timestamp": 4102444800000}}))):
            data, work = self.deposit()
            mutate(work["message"], work["message"]["license"][0])
            info, urls = self.collect(f"grant{n}", data=data, work=work)
            self.assertFalse(info["files"], n)
            self.assertEqual(urls, [lookup.url(DOI), lookup.registry_url(DOI)], n)
