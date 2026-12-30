"""Local reading shelves may reference only independently rechecked files."""
from __future__ import annotations

import csv
import hashlib
import io
import json
import shutil
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
from unittest.mock import patch
from urllib.parse import unquote, urlsplit

from litsearch.access_shelf import Request, build
from litsearch.open_access import main
from tests.test_access_batch import Links
from tests.test_access_history import ReadingLists


class ShelfTests(ReadingLists):
    def shelf(self, *folders):
        result = build(Request(self.catalog, folders))
        self.assertEqual(result.network, 0)
        directory = result.directory
        self.assertEqual({p.name for p in directory.iterdir()}, {"shelf.csv", "shelf.json", "index.html"})
        parser = Links()
        parser.feed(result.report.read_text("utf8"))
        self.assertNotIn("script", parser.tags)
        for link in parser.links:
            parts = urlsplit(link)
            self.assertFalse(parts.scheme or parts.netloc or parts.query)
            if parts.path:
                path = (directory / unquote(parts.path)).resolve()
                self.assertTrue(path.is_file(), path)
                self.assertTrue(any(path.is_relative_to(root) for root in (*folders, directory)))
        obj = json.loads((directory / "shelf.json").read_bytes())
        self.assertEqual((obj["ai_status"], obj["science_approval"], obj["human_review"]),
                         ("pending", "none", None))
        return obj, parser.links, directory

    def test_shelf_keeps_the_publication_issue_when_a_fallback_pauses(self):
        receipt = self.directory / "paper-0003" / "access.json"
        self._set_reason(receipt, "provider_paused")
        row, data = json.loads(receipt.read_bytes()), json.loads(self.index.read_bytes())
        summary = data["items"][1]
        row["attempts"] = summary["attempts"] = [
            {"stage": "article", "status": "unconfirmed", "reason": "license_unconfirmed"},
            {"stage": "identifier", "status": "unconfirmed", "reason": "provider_paused"}]
        receipt.write_text(json.dumps(row), encoding="utf8")
        summary["receipt_sha256"] = hashlib.sha256(receipt.read_bytes()).hexdigest()
        self.index.write_text(json.dumps(data), encoding="utf8")
        shelf, _, _ = self.shelf(self.directory)
        item = shelf["items"][1]
        self.assertEqual(item["group"], "empty")
        self.assertIn("开放许可", item["note"])
        self.assertIn("暂停", item["note"])
        self.assertEqual(self.inspect().interrupted, {3})
        summary["attempts"] = []
        self.index.write_text(json.dumps(data), encoding="utf8")
        self.assertNotIn("开放许可", self.shelf(self.directory)[0]["items"][1]["note"])

    def _unavailable(self, reason, attempts=None):
        other = self.parent / reason
        shutil.copytree(self.directory, other)
        receipt = other / "paper-0002/access.json"
        details = json.loads(receipt.read_bytes())
        summary = json.loads(self.original)
        row = summary["items"][0]
        for data in (details, row):
            data.update(status="unavailable", reason=reason)
            if attempts is not None:
                data["attempts"] = attempts
        row["files"], details["files"] = [], {}
        receipt.write_text(json.dumps(details), encoding="utf8")
        row["receipt_sha256"] = hashlib.sha256(receipt.read_bytes()).hexdigest()
        (other / "summary.json").write_text(json.dumps(summary), encoding="utf8")
        return other

    def test_a_readable_copy_does_not_clear_a_separate_license_caveat(self):
        other = self._unavailable("provider_paused", [
            {"stage": "article", "status": "unconfirmed", "reason": "license_unconfirmed"},
            {"stage": "identifier", "status": "unconfirmed", "reason": "provider_paused"}])
        twin = self.parent / "again"
        shutil.copytree(other, twin)
        for folders, source in (((other, self.directory), "清单 1"), ((self.directory, other, twin), "清单 2、3")):
            obj, links, directory = self.shelf(*folders)
            item = obj["items"][0]
            self.assertEqual((obj["counts"]["readable"], item["group"]), (1, "body"))
            self.assertEqual(sum(u.endswith("/article.xml") for u in links), 1)
            self.assertIn(source, item["note"])
            self.assertEqual(item["note"].count("开放许可"), 1)
            self.assertNotIn("补选", item["note"])
            for name in ("index.html", "shelf.csv"):
                self.assertIn(item["note"], (directory / name).read_text("utf8"))
        summary = json.loads((other / "summary.json").read_bytes())
        summary["items"][0]["attempts"] = []
        (other / "summary.json").write_text(json.dumps(summary), encoding="utf8")
        item = self.shelf(self.directory, other)[0]["items"][0]
        self.assertIn("中断前", item["note"])
        self.assertNotIn("开放许可", item["note"])

    def test_pdf_license_check_and_conflict_have_distinct_effects(self):
        good = self._pdf_variant("good", {"status": "matched_pending_review"}, raw=b"%PDF-example")
        other = self._unavailable("license_unconfirmed")
        item = self.shelf(other, good)[0]["items"][0]
        self.assertEqual(item["group"], "pdf")
        self.assertIn("开放许可", item["note"])
        for code, readable in (("license_unconfirmed", 1), ("license_conflict", 0)):
            other = self._pdf_variant("pdf-" + code, {"status": "unavailable", "reason": code}, reason=code)
            obj, links, _ = self.shelf(good, other)
            self.assertEqual(obj["counts"]["readable"], readable)
            self.assertEqual(sum(u.endswith("/article.pdf") for u in links), readable)
            self.assertIn("许可", obj["items"][0]["note"])

    def test_duplicate_dois_do_not_multiply_readable_counts(self):
        variant = self._pdf_variant("清单 #2 % &", {"status": "matched_pending_review"}, raw=b"%PDF-exact")
        twin = self._pdf_variant("again", {"status": "matched_pending_review"}, raw=b"%PDF-exact")
        summary, links, directory = self.shelf(self.directory, variant, twin, variant)
        self.assertEqual(summary["counts"], dict(selected=2, published=1, readable=1, lists=3,
                                                pdf=1, body=0, alternate=0, hold=0, empty=1))
        for name in ("article.pdf", "reading.txt", "article.xml"):
            self.assertEqual(sum(link.endswith("/" + name) for link in links), 1)
        self.assertEqual([r["number"] for r in summary["items"]], [2, 3])
        self.assertEqual(self.index.read_bytes(), self.original)
        with (directory / "shelf.csv").open(encoding="utf-8-sig", newline="") as f:
            rows = list(csv.DictReader(f))
        self.assertEqual(len(rows), 2)
        self.assertFalse(rows[1]["题名"].startswith("="))
        self.assertNotIn(str(self.parent), (directory / "index.html").read_text("utf-8"))

    def test_distinct_copies_keep_their_source_not_an_arbitrary_winner(self):
        one, two = [self._pdf_variant(str(n), {"status": "matched_pending_review"}, raw=f"%PDF-{n}".encode())
                    for n in (1, 2)]
        obj, links, _ = self.shelf(one, two)
        self.assertEqual(obj["counts"]["pdf"], 1)
        self.assertEqual(sum(u.endswith("/article.pdf") for u in links), 2)
        self.assertIn("内容不同", obj["items"][0]["note"])

    def test_an_existing_pdf_does_not_hide_a_separate_identity_failure(self):
        good = self._pdf_variant("good", {"status": "matched_pending_review"}, raw=b"%PDF-valid")
        failed = self._pdf_variant("other", {"status": "unavailable", "reason": "pdf_identity"},
                                   reason="pdf_identity")
        for folders in [(good, failed), (failed, good)]:
            obj, links, directory = self.shelf(*folders)
            self.assertEqual(obj["counts"]["pdf"], 1)
            self.assertEqual(sum(u.endswith("/article.pdf") for u in links), 1)
            note = obj["items"][0]["note"]
            self.assertIn("另有记录", note)
            for name in ("index.html", "shelf.csv"):
                self.assertIn(note, (directory / name).read_text("utf-8"))
        retry = self._pdf_variant("timeout", {"status": "unavailable", "reason": "timeout"}, reason="timeout")
        obj, _, _ = self.shelf(good, retry)
        self.assertEqual(obj["items"][0]["note"], "")

    def test_hash_failure_is_local_and_unlisted_files_never_get_links(self):
        path = self.paper / "reading.txt"
        path.write_bytes(b"x" * path.stat().st_size)
        (self.paper / "article.pdf").write_bytes(b"%PDF-unlisted")
        obj, links, _ = self.shelf(self.directory)
        self.assertEqual(obj["counts"]["body"], 1)
        self.assertFalse(any(link.endswith(("article.pdf", "reading.txt")) for link in links))
        self.assertTrue(any(link.endswith("article.xml") for link in links))
        (self.paper / "article.xml").write_bytes(b"<changed/>")
        obj, links, _ = self.shelf(self.directory)
        self.assertEqual(obj["counts"]["hold"], 1)
        self.assertFalse(any(link.startswith("../") for link in links))
        self.assertEqual(obj["counts"]["readable"], 0)

    def test_withdrawal_alert_takes_precedence_even_if_an_earlier_copy_exists(self):
        other = self._unavailable("retracted")
        for a, b in ((other, self.directory), (self.directory, other)):
            obj, links, _ = self.shelf(a, b)
            self.assertEqual(obj["counts"]["readable"], 0)
            self.assertIn("撤稿", obj["items"][0]["note"])
            self.assertFalse(any(link.startswith("../") for link in links))

    def test_different_screens_non_siblings_and_existing_destinations_are_rejected(self):
        plan = Request(self.catalog, (self.directory,))
        target = self.parent / "new"
        for invalid in (self.directory, self.run / "out", self.directory / ".." / "new"):
            with self.subTest(out=invalid), self.assertRaises(ValueError):
                build(plan, invalid)
        with self.assertRaises(ValueError):
            build(Request(self.catalog, (self.directory, self.run / "sub")), target)
        with self.assertRaises(ValueError):
            build(replace(plan, catalog=replace(self.catalog, source_sha256="0" * 64)), target)
        self.index.write_text(json.dumps({**json.loads(self.original), "source_sha256": "a" * 64}), "utf8")
        with self.assertRaises(ValueError):
            build(plan, target)
        self.assertFalse(target.exists())

    def test_cli_allowlist_and_no_network_even_on_usage_errors(self):
        target = self.parent / "shelf"
        args = ["--run", str(self.run), "--previous", str(self.directory), "--shelf", "--out-dir", str(target)]
        with patch("litsearch.open_access.ReadingClient") as factory, \
                redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            for bad in (["--online"], ["--number", "2"], ["--with-pdf"], ["--list"], ["--check-archives"]):
                with self.subTest(args=bad), self.assertRaises(SystemExit):
                    main(args + bad)
            self.assertFalse(target.exists())
            self.assertEqual(main(args), 0)
            with self.assertRaises(SystemExit):
                main(args)
            factory.assert_not_called()
        self.assertTrue((target / "index.html").is_file())
