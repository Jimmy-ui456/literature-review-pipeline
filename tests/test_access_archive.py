"""A repository link is a separate result, never proof of a published PDF."""
from __future__ import annotations

import csv
from dataclasses import replace
import hashlib
import importlib.util
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from litsearch import access_archive as archive, access_batch as batch
from litsearch.access_checks import AccessIssue
from litsearch.access_index import alex_work
from litsearch.access_transport import ReadingClient
from litsearch.models import Record
from litsearch.net import HttpClient, NetworkError
from litsearch.open_access import retrieve
from tests.test_access_batch import save
from tests.test_access_index import article_pdf, index
from tests.test_access_integrity import LICENSE, response, with_meta
from tests.test_open_access import DOI, TITLE

RECORD = Record(TITLE, doi=DOI, authors=["Test Author"])
RESOLVER = "https://doi.org/" + DOI
HAL = archive.Reference("HAL", "hal-00000123v2")
ZEN = archive.Reference("Zenodo", "910712", "paper_123")
PAGE = "https://zenodo.org/records/910712"
HAL_PAGE = "https://hal.science/hal-00000123"
PUBLIC = with_meta(LICENSE.replace(b"by-nc-nd", b"by"))


def work(ref=ZEN):
    data = index(DOI, None)
    data["locations"][0].update(doi=RESOLVER, is_oa=False, license=None, license_id=None)
    hal = ref == HAL
    data["locations"].append(dict(
        id=("pmh:oai:HAL:" if hal else "pmh:oai:zenodo.org:") + ref.identifier,
        is_oa=True, is_accepted=False, is_published=False, version="submittedVersion",
        landing_page_url=HAL_PAGE if hal else PAGE, doi=None,
        pdf_url=None if hal else PAGE + "/files/paper_123.pdf",
        source=dict(id="https://openalex.org/" + ("S4306402512" if hal else "S4306400562"), type="repository"),
        license="cc-by", license_id="https://openalex.org/licenses/cc-by"))
    return data


def hal_meta():
    row = dict(halId_s="hal-00000123", version_i=2, uri_s=HAL_PAGE + "v2", doiId_s=DOI.upper(),
               title_s=[TITLE], docType_s="ART", submitType_s="file", authFullName_s=["Test Äuthor"],
               fileMain_s=HAL_PAGE + "/document")
    return dict(response=dict(numFound=1, start=0, numFoundExact=True, docs=[row]))


def inventory(xml=PUBLIC, pdf=b"bad pdf"):
    files = []
    for suffix, raw in (("xml", xml), ("pdf", pdf)):
        name = "paper_123." + suffix
        files.append({"key": name, "links": {"self": ZEN.api + "/files/" + name + "/content"},
                      "size": len(raw), "checksum": "md5:" + hashlib.md5(raw, usedforsecurity=False).hexdigest()})
    return {"status": "published", "state": "done", "submitted": True, "id": 910712, "recid": "910712",
            "doi": DOI, "doi_url": RESOLVER, "title": TITLE, "files": files,
            "links": {"self_html": PAGE, "self": ZEN.api, "doi": RESOLVER},
            "metadata": {"doi": DOI, "title": TITLE, "access_right": "open", "license": {"id": "cc-by-4.0"},
                         "creators": [{"name": "Author, Test"}], "relations": {"version": [{"is_last": True}]},
                         "resource_type": {"type": "publication", "subtype": "article"}}}


def client(item, metadata):
    c = Mock()
    c.get_json.side_effect = [{"records": []}, {"hitCount": 0, "resultList": {"result": []}}, item, metadata]
    return c


class DepositTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def _graph_case(self, raw=b"%PDF-example"):
        from urllib.parse import quote

        record = Record(TITLE, doi=DOI, year="2023", journal="Example Journal", authors=["Test Author"],
                        source_ids=["OpenAIRE:doi_dedup___::" + "a" * 32, "OpenAIRE-Zenodo:910712"])
        data = inventory(pdf=raw)
        data["metadata"].update(publication_date="2023-07-04", journal={"title": record.journal})
        data["metadata"]["relations"]["version"][0]["index"] = 0
        file = data["files"].pop()
        file["key"] = "Study of “machine learning”.pdf"
        file["links"] = {"self": ZEN.api + "/files/" + quote(file["key"], safe="") + "/content"}
        data["files"] = [file]
        return record, data

    def _paused(self, data):
        return client(NetworkError("paused", category="provider_paused"), data)

    def test_graph_metadata_only_stays_optional_and_uses_one_number(self):
        record, data = self._graph_case()
        for n, ids in enumerate((record.source_ids, record.source_ids[1:], record.source_ids + ["OpenAIRE-Zenodo:12"],
                                 record.source_ids[:1] + ["OpenAIRE-Zenodo:123/../2"])):
            c = self._paused(data)
            result = retrieve(replace(record, source_ids=ids), c, self.root / str(n), check_archives=n > 0)
            self.assertNotIn("archive", result)
            self.assertEqual(c.get_json.call_count, 3)
            c.request.assert_not_called()
        data["metadata"]["creators"][0]["name"] = record.authors[0] = "Author, Test"
        c = self._paused(data)
        result = retrieve(record, c, self.root / "link", check_archives=True)
        self.assertEqual(c.get_json.call_args.args[0], ZEN.api)
        self.assertEqual(result["archive"]["status"], "linked")
        self.assertEqual(result["archive"]["url"], PAGE)
        self.assertFalse(result["files"])
        c.request.assert_not_called()

    def test_graph_metadata_holds_and_disagreeing_identifiers_prevent_files(self):
        record, data = self._graph_case()
        record.pages = "21-36"
        for n, (field, val) in enumerate((
            ("journal", {"title": record.journal, "pages": "21-46"}),
            ("journal", {"title": record.journal, "pages": False}),
            ("journal", {"title": "Unrelated"}), ("publication_date", "2022-01-01"),
            ("publication_date", "2023-02-31"), ("is_retracted", True), ("related_identifiers", ["other"]),
            ("license", {"id": "cc-by-nc-4.0"}), ("creators", [{"name": "Other Author"}]),
            ("version", "draft"), ("relations", {"version": [{"index": 1, "is_last": True}]}),
        )):
            c = self._paused(dict(data, metadata=dict(data["metadata"], **{field: val})))
            result = retrieve(record, c, self.root / str(n), include_pdf=True, check_archives=True)
            c.request.assert_not_called()
            self.assertFalse(result["files"])
        record.source_ids[-1] = "OpenAIRE-Zenodo:910713"
        c = client(work(), data)
        result = retrieve(record, c, self.root / "disagree", include_pdf=True, check_archives=True)
        self.assertEqual(result["archive"]["reason"], "identifier_conflict")
        self.assertEqual(c.get_json.call_count, 3)
        c.request.assert_not_called()

    def test_current_repository_conflict_cannot_be_cleared_by_an_older_graph_hint(self):
        record, data = self._graph_case()
        for n, mutation in enumerate(({"is_oa": False}, {"version": "unknown"},
                                      {"landing_page_url": PAGE + "?alternate=1"})):
            index_item = work()
            index_item["locations"][1].update(mutation)
            c = client(index_item, data)
            result = retrieve(record, c, self.root / str(n), include_pdf=True, check_archives=True)
            self.assertEqual(c.get_json.call_count, 3)
            c.request.assert_not_called()
            self.assertFalse(result["files"])
            self.assertEqual(result["archive"]["status"], "conflict")
        c = client(dict(work(), is_retracted=True), data)
        result = retrieve(record, c, self.root / "notice", include_pdf=True, check_archives=True)
        self.assertEqual(result["reason"], "retracted")
        self.assertNotIn("archive", result)
        self.assertEqual(c.get_json.call_count, 3)
        c.request.assert_not_called()

    def test_graph_pdf_path_and_checksum_come_from_verified_inventory_only(self):
        record, data = self._graph_case()
        one, = data["files"]
        url = one["links"]["self"]
        self.assertTrue(archive.endpoint(url))
        for name in ("../file.pdf", ".pdf", "file.pdf/extra", "file%2Ftest.pdf", "bad%0a.pdf", "x%5Cy.pdf",
                     "a%2520b.pdf", "a.xml.pdf", "file%3Fquery.pdf", "a%2Eb.pdf", "doc%20name.exe"):
            self.assertFalse(archive.endpoint(ZEN.api + "/files/" + name + "/content"), name)
        for n, files in enumerate(([one, one], [dict(one, links={"self": url + "?token=bad"})],
                                    [dict(one, key="other.pdf")], [dict(one, size=True)],
                                    [dict(one, checksum="md5:1234")])):
            c = self._paused(dict(data, files=files))
            result = retrieve(record, c, self.root / str(n), include_pdf=True, check_archives=True)
            c.request.assert_not_called()
            self.assertFalse(result["files"])
        c = self._paused(data)
        c.request.return_value = response(b"%PDF-changed")
        result = retrieve(record, c, self.root / "changed", include_pdf=True, check_archives=True)
        self.assertFalse(result["files"])
        self.assertEqual(result["archive"]["reason"], "checksum_mismatch")
        self.assertNotIn("url", result["archive"])

    @unittest.skipUnless(importlib.util.find_spec("reportlab"), "reportlab")
    def test_graph_single_pdf_is_only_an_archive_even_if_openalex_is_unavailable(self):
        raw = article_pdf(DOI)
        record, data = self._graph_case(raw)
        save(self.root / "search/screen", [record.to_dict()])
        cat = batch.catalog(self.root / "search")
        plan = cat.select([1], include_pdf=True, check_archives=True)
        self.assertIn("Zenodo", plan.preview())
        c = self._paused(data)
        c.request.return_value = response(raw)
        with patch.object(batch, "ReadingClient", return_value=c):
            result = batch.run(plan, self.root, online=True)
        manifest = json.loads((result.directory / "summary.json").read_bytes())
        self.assertEqual([manifest["counts"][k] for k in ("matched", "pdf", "readable", "archive_copies")],
                         [0, 0, 1, 1])
        row, = manifest["items"]
        self.assertEqual(row["archive"]["status"], "archive_pending_review")
        self.assertEqual(row["archive"]["index"], "OpenAIRE")
        self.assertEqual(row["files"], ["archive.pdf"])
        self.assertEqual((result.directory / "paper-0001/archive.pdf").read_bytes(), raw)
        self.assertIn("存档 PDF", result.report.read_text("utf8"))
        with (result.directory / "access.csv").open(encoding="utf-8-sig", newline="") as f:
            self.assertEqual(next(csv.DictReader(f))["可本地阅读"], "是")
        c.request.assert_called_once()
        self.assertEqual(c.request.call_args.args[0], data["files"][0]["links"]["self"])
        self.assertIn("*/*", c.request.call_args.kwargs["accept"])
        from litsearch.access_history import inspect

        history = inspect(cat, result.directory)
        self.assertEqual(history.archives, {1})
        self.assertIn("存档", history.label(1))
        self.assertEqual(history.skip, {1})
        self.assertFalse(history.published | history.unchecked | history.missing_pdf)
        self.assertFalse(cat.suggest(history=history))
        self.assertEqual(cat.suggest(history=history, keep=[1]), (1,))
        summary = result.directory / "summary.json"
        original = summary.read_bytes()
        for key, value in (("check_archives", False), ("with_pdf", False)):
            altered = json.loads(original)
            altered[key] = value
            summary.write_text(json.dumps(altered), encoding="utf-8")
            self.assertEqual(inspect(cat, result.directory).unchecked, {1})
        altered = json.loads(original)
        altered["items"][0]["archive"]["identifier"] = "10001"
        summary.write_text(json.dumps(altered), encoding="utf-8")
        self.assertEqual(inspect(cat, result.directory).unchecked, {1})
        summary.write_bytes(original)
        local = result.directory / "paper-0001/archive.pdf"
        local.write_bytes(b"x" + raw[1:])
        self.assertEqual(inspect(cat, result.directory).unchecked, {1})
        self.assertEqual(inspect(cat, result.directory).skip, set())

    @unittest.skipUnless(importlib.util.find_spec("reportlab"), "reportlab")
    def test_deposit_does_not_overrule_a_different_printed_license(self):
        for i, line in enumerate(("This open access article is licensed CC BY 3.0.",
                                  "This open access article is licensed CC BY 4.01.",
                                  "This open access article is CC BY (https://creativecommons.org/licenses/by/2.0/)")):
            with self.subTest(notice=line):
                raw = article_pdf(DOI, license_line=line)
                record, data = self._graph_case(raw)
                c = self._paused(data)
                c.request.return_value = response(raw)
                result = retrieve(record, c, self.root / str(i), include_pdf=True, check_archives=True)
                self.assertFalse(result["files"])
                self.assertEqual(result["archive"]["reason"], "license_conflict")

    def test_reference_needs_both_primary_and_repository(self):
        for ref in (HAL, ZEN):
            self.assertEqual(alex_work(work(ref), RECORD).archive, ref)
            for i, change in [(0, {"doi": None}), (0, {"is_published": False}), (1, {"id": "misc"}),
                              (1, {"version": "acceptedVersion"}), (1, {"is_oa": 1}), (1, {"doi": "other"}),
                              (1, {"source": {}}), (1, {"is_accepted": 0}), (1, {"landing_page_url": PAGE + "?x=1"}),
                              (1, {"pdf_url": PAGE + "/files/../paper_123.pdf"})]:
                data = work(ref)
                data["locations"][i].update(change)
                self.assertIsNone(alex_work(data, RECORD).archive)
            data = work(ref)
            data["locations"].append(data["locations"][-1])
            self.assertIsNone(alex_work(data, RECORD).archive)

    def test_only_metadata_and_public_inventory_file_endpoints(self):
        c = ReadingClient()
        file = ZEN.api + "/files/paper_123.pdf/content"
        with patch.object(HttpClient, "request") as send, patch.object(c.cancelled, "wait", return_value=False):
            send.return_value.body = b""
            for url in (HAL.api, ZEN.api, file):
                c.request(url)
            for url in (HAL.api + "&fl=*", HAL.api.replace("rows=2", "rows=10"), ZEN.api + "?token=secret",
                        file + "?download=1", file.replace("paper_123", "../xx"), file.replace(".pdf", ".zip"),
                        HAL_PAGE + "/document", PAGE):
                with self.assertRaises(NetworkError):
                    c.request(url)
            self.assertEqual(send.call_count, 3)

    def test_hal_requires_versioned_file_metadata_and_current_id(self):
        for key, invalid in (("numFound", True), ("numFoundExact", 1), ("start", False)):
            data = hal_meta()
            data["response"][key] = invalid
            with self.assertRaises(AccessIssue):
                archive.verify(data, HAL, RECORD)
        for change in ({"version_i": 3}, {"doiId_s": "10.1234/other"}, {"title_s": ["Something"]},
                       {"docType_s": "PREPRINT"}, {"submitType_s": "notice"}, {"fileMain_s": "bad"},
                       {"uri_s": HAL_PAGE}, {"authFullName_s": ["Other author"]}, {"error": True}):
            data = hal_meta()
            data["response"]["docs"][0].update(change)
            with self.assertRaises(AccessIssue):
                archive.verify(data, HAL, RECORD)

    def test_hal_never_follows_an_unversioned_download(self):
        c = client(work(HAL), hal_meta())
        result = retrieve(RECORD, c, self.root / "hal", include_pdf=True, check_archives=True)
        self.assertEqual(result["archive"]["url"], HAL_PAGE + "v2")
        self.assertEqual(c.get_json.call_args.args[0], HAL.api)
        self.assertEqual(result["status"], "unavailable")
        c.request.assert_not_called()

    def test_no_archive_without_explicit_selection(self):
        c = client(work(), inventory())
        res = retrieve(RECORD, c, self.root / "none", check_arxiv=True, include_pdf=True)
        self.assertNotIn("archive", res)
        self.assertEqual(c.get_json.call_count, 3)
        c.request.assert_not_called()
        for opts in (dict(check_archives=True, provider="pmc"), dict(check_archives=1)):
            with self.assertRaises(ValueError):
                retrieve(RECORD, c, self.root / "invalid", **opts)

    def test_removed_record_never_becomes_a_link(self):
        c = client(work(), NetworkError("removed", status=410, category="http"))
        res = retrieve(RECORD, c, self.root / "removed", check_archives=True)
        self.assertNotIn("url", res["archive"])
        self.assertEqual(res["archive"]["reason"], "removed")
        c.request.assert_not_called()

    def test_inconsistent_deposit_or_ambiguous_rights_do_not_download(self):
        for n, (key, change) in enumerate((
            ("", {"status": "error"}), ("", {"error": "bad"}), ("", {"title": "other"}),
            ("", {"id": True}), ("", {"submitted": 1}), ("", {"state": "draft"}), ("", {"links": {}}),
            ("metadata", {"access_right": "restricted"}), ("metadata", {"embargo_date": "future"}),
            ("metadata", {"license": {"id": "cc-by-nd-4.0"}}), ("metadata", {"creators": []}),
            ("metadata", {"doi": "other"}), ("metadata", {"resource_type": {"type": "dataset"}}),
            ("metadata", {"related_identifiers": ["other"]}), ("metadata", {"relations": {}}),
            ("file", {"size": True}), ("file", {"links": {"self": "https://other.example"}}),
            ("file", {"key": "other.pdf"}), ("file", {"checksum": "123"}))):
            with self.subTest(i=n):
                data = inventory()
                where = data["files"][1] if key == "file" else data[key] if key else data
                where.update(change)
                c = client(work(), data)
                result = retrieve(RECORD, c, self.root / str(n), include_pdf=True, check_archives=True)
                self.assertFalse(result["files"])
                c.request.assert_not_called()

    def test_archive_does_not_clear_an_earlier_publication_caveat(self):
        from litsearch import access_history, access_report, access_shelf

        save(self.root / "search/screen", [RECORD.to_dict()])
        cat = batch.catalog(self.root / "search")
        c = client(work(), inventory())
        c.request.return_value = response(PUBLIC)
        with patch.object(batch, "ReadingClient", return_value=c):
            dest = batch.run(cat.select([1], check_archives=True), self.root, online=True).directory
        receipt = dest / "paper-0001/access.json"
        data = json.loads(receipt.read_bytes())
        summary = json.loads((dest / "summary.json").read_bytes())
        row, = summary["items"]
        for record in (row, data):
            record["attempts"].insert(0, dict(stage="article", status="unconfirmed", reason="license_unconfirmed"))
        receipt.write_text(json.dumps(data), encoding="utf8")
        row["receipt_sha256"] = hashlib.sha256(receipt.read_bytes()).hexdigest()
        (dest / "summary.json").write_text(json.dumps(summary), encoding="utf8")
        note = access_report.publication_caveat(row)
        self.assertTrue(note)
        result = access_shelf.build(access_shelf.Request(cat, (dest,)))
        item, = json.loads((result.directory / "shelf.json").read_bytes())["items"]
        self.assertEqual(item["group"], "alternate")
        self.assertIn(note, item["note"])
        self.assertIn("比对正式版本", item["note"])
        self.assertEqual(access_history.inspect(cat, dest).archives, {1})

    def test_bad_xml_does_not_trigger_pdf_or_save_files(self):
        for n, (listed, body) in enumerate(((PUBLIC, PUBLIC + b" "), (PUBLIC, PUBLIC[:-1] + b"?"),
                                           (with_meta(LICENSE),) * 2, (PUBLIC.replace(TITLE.encode(), b"other"),) * 2)):
            c = client(work(), inventory(listed))
            c.request.return_value = response(body)
            result = retrieve(RECORD, c, self.root / str(n), include_pdf=True, check_archives=True)
            self.assertFalse(result["files"])
            self.assertFalse(result["archive"].get("url"))
            c.request.assert_called_once()

    def test_pdf_failure_preserves_only_the_checked_xml(self):
        c = client(work(), inventory())
        c.request.side_effect = [response(PUBLIC), NetworkError("timeout", category="timeout")]
        r = retrieve(RECORD, c, self.root / "reading", include_pdf=True, check_archives=True)
        self.assertEqual(set(r["files"]), {"archive.xml", "archive-reading.txt"})
        self.assertEqual(r["archive"]["reason"], "timeout")
        self.assertEqual(r["archive"]["status"], "archive_pending_review")
        self.assertEqual(r["status"], "unavailable")

    @unittest.skipUnless(importlib.util.find_spec("reportlab"), "reportlab")
    def test_archive_is_readable_but_never_a_published_copy(self):
        book = self.root / "snapshot" / "screen"
        save(book, [RECORD.to_dict()])
        catalog = batch.catalog(book)
        with self.assertRaises(ValueError):
            catalog.select([1], provider="pmc", check_archives=True)
        self.assertNotIn("zenodo.org", catalog.select([1]).preview())
        plan = catalog.select([1], include_pdf=True, check_archives=True)
        for site in ("api.archives-ouvertes.fr", "zenodo.org"):
            self.assertIn(site, plan.preview())
        pdf = article_pdf(DOI)
        c = client(work(), inventory(pdf=pdf))
        c.request.side_effect = [response(PUBLIC), response(pdf)]
        with patch.object(batch, "ReadingClient", return_value=c):
            result = batch.run(plan, self.root, online=True)
        dest = result.directory
        counts = json.loads((dest / "summary.json").read_bytes())["counts"]
        self.assertEqual([counts[k] for k in ("matched", "xml", "pdf", "readable", "archive_links", "archive_copies")],
                         [0, 0, 0, 1, 1, 1])
        self.assertEqual((dest / "paper-0001/archive.pdf").read_bytes(), pdf)
        self.assertFalse((dest / "paper-0001/article.pdf").exists())
        self.assertIn(PAGE, result.report.read_text("utf8"))
        with (dest / "access.csv").open(encoding="utf-8-sig", newline="") as f:
            self.assertEqual(next(csv.DictReader(f))["存档入口"], PAGE)
        from litsearch.access_history import inspect

        saved = inspect(catalog, dest)
        self.assertEqual(saved.archives, {1})
        self.assertFalse(saved.with_pdf)
        (dest / "paper-0001/archive.xml").write_bytes(b"tampered")
        self.assertEqual(inspect(catalog, dest).unchecked, {1})
