"""Existing drafts are inputs only. Exercise real audit outputs with synthetic ML claims."""
from __future__ import annotations

import contextlib
import csv
import hashlib
import importlib.util
import io
import json
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from xml.sax.saxutils import escape
from zipfile import ZipFile

from litsearch import claim_links
from litsearch.engineering import NS, digest
from litsearch.synthesis_sources import load_catalog
from tests.synthesis_fixture import fixture, outline, read, save

CLAIM = "合成测试的准确率为 82.1%。"
DOI = "10.1234/synthetic-validation"
BIB = "\nReferences\n[1] Synthetic paper. https://doi.org/" + DOI + ".\n"


class DraftLinkTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.temp.cleanup)
        network = patch("socket.socket.connect", side_effect=AssertionError("unexpected network request"))
        network.start()
        cls.addClassCleanup(network.stop)
        cls.source = fixture(Path(cls.temp.name) / "ml")
        cls.catalog = load_catalog([cls.source])
        cls.uid = next(c.uid for c in cls.catalog.claims.values() if c.data["kind"] == "quantitative")
        cls.card = cls.catalog.claims[cls.uid].data["evidence"][0]

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.doc = self.root / "draft.md"
        self.out = self.root / "report"

    def audit(self, text):
        self.doc.write_text(text, encoding="utf8")
        return claim_links.audit(self.doc, self.catalog)

    def test_sentences_before_and_after_punctuation_and_markdown_escapes(self):
        for point in ("合成测试的准确率为 82.1% [1]。", CLAIM + " [1]", CLAIM + r" \[1\]",
                      CLAIM + f" [DOI: {DOI}]", CLAIM + f" [https://doi.org/{DOI}]"):
            with self.subTest(point=point):
                report = self.audit("# 测试结果\n" + point + " " + point + BIB)
                self.assertEqual(report["counts"], {"matched": 2, "needs_review": 0, "unassessed": 1})
                self.assertEqual([r["sentence"] for r in report["sentences"]], [1, 2])
                self.assertFalse(report["scientific_approval"])
                for r in report["sentences"]:
                    self.assertEqual(r["claim_ids"], [self.uid])
                    self.assertFalse(r["candidate_ids"])
                self.assertEqual(list(report["claim_index"]), [self.uid])
                entry = report["claim_index"][self.uid]
                self.assertEqual(entry["review_runs"], [1])
                self.assertEqual(entry["record_key"], "doi:" + DOI)
                card, = entry["evidence"]
                for key in ("id", "source_text_sha256", "section", "pages", "start", "end"):
                    self.assertEqual(card[key], self.card[key])
                reading, = entry["readings"]
                self.assertEqual(reading["evidence_id"], card["id"])
                self.assertEqual(self.card["quote"][reading["start"]:reading["end"]], "82.1%")

    def test_repeated_exact_sentences_reuse_one_paragraph_hash_and_reviewed_readings(self):
        text = " ".join([CLAIM + " [1]"] * 30)
        with patch.object(claim_links, "text_digest", wraps=claim_links.text_digest) as hashes, \
             patch.object(claim_links, "readings", wraps=claim_links.readings) as reads:
            report = self.audit(text + BIB)
        self.assertEqual(hashes.call_count, 1)
        self.assertEqual(reads.call_count, 0)
        self.assertEqual(report["counts"], {"matched": 30, "needs_review": 0, "unassessed": 0})
        self.assertEqual([r["sentence"] for r in report["sentences"]], list(range(1, 31)))
        for row in report["sentences"]:
            self.assertEqual(row["paragraph_sha256"], claim_links.text_digest(text))
            self.assertEqual(row["claim_ids"], [self.uid])

    def test_bad_source_or_reading_is_never_associated_by_doi_alone(self):
        for text, error in [
            (CLAIM.replace("82.1", "2.1") + " [1]" + BIB, "numeric_hint_not_in_evidence_quote"),
            (CLAIM.replace("82.1", "92.1") + " [1]" + BIB, "context_value_or_unit_not_in_claim"),
            (CLAIM.replace("为", "不为") + " [1]" + BIB, "wording_changed"),
            (CLAIM.replace("准确率", "召回率") + " [1]" + BIB, "subject_or_condition_mismatch"),
            (CLAIM + " [1]" + BIB.replace(DOI, "10.1234/unapproved"), "source_mismatch"),
            (CLAIM + " [1]" + BIB.replace(DOI, "unknown"), "identifier_missing"),
            (CLAIM + " [1,3–5]" + BIB, "undefined_citation"),
            (CLAIM + " [1,3–2]" + BIB, "invalid_citation_group"),
            (CLAIM + " [1]" + BIB + "[2] " + DOI, "ambiguous_reference"),
            (CLAIM + " [1]" + BIB + "[1] " + DOI, "ambiguous_reference"),
            (CLAIM + " [1][1]" + BIB, "ambiguous_reference"),
            (CLAIM + " [1]" + BIB + "[2] 10.1234/another", None),
            ("[1] " + CLAIM + BIB, "citation_position"),
            (CLAIM + BIB, "missing_citation"),
        ]:
            with self.subTest(text=text):
                report = self.audit(text)
                row, = report["sentences"]
                if error is None:
                    self.assertEqual(row["claim_ids"], [self.uid])
                    continue
                self.assertIn(error, row["issues"])
                self.assertFalse(row["claim_ids"])
                self.assertEqual(report["claim_index"], {})
                self.assertIn(self.uid, row["candidate_ids"])
                self.assertEqual(report["status"], "needs_review")

    def test_missing_or_different_citations_never_borrowed_from_neighboring_sentence(self):
        result = self.audit(CLAIM + " " + CLAIM + " [1]" + BIB)
        first, second = result["sentences"]
        self.assertEqual(first["issues"], ["missing_citation"])
        self.assertEqual(second["claim_ids"], [self.uid])
        self.assertEqual(self.audit("# Article\nIntroduction")["status"], "needs_review")

    def test_identifiers_in_urls_and_unfinished_ranges_cannot_supply_a_citation(self):
        for label in ("https://example.org/data[1]", "10.1234/data[1]"):
            with self.subTest(label=label):
                report = self.audit(CLAIM.rstrip("。") + " " + label + BIB)
                row, = report["sentences"]
                self.assertFalse(row["markers"])
                self.assertIn("missing_citation", row["issues"])
                self.assertFalse(report["claim_index"])
        for display in ("[1]–[3", "[1,2", "［１、２"):
            with self.subTest(display=display):
                report = self.audit(CLAIM + " " + display + BIB)
                self.assertIn("invalid_citation_group", report["sentences"][0]["issues"])
                self.assertFalse(report["claim_index"])
        report = self.audit(CLAIM + " ［１］" + BIB.replace("https://doi.org/" + DOI,
                                                          "(https://doi.org/" + DOI + ")"))
        self.assertEqual(report["status"], "matched")

    def test_markdown_links_and_fenced_examples_are_not_evidence_for_the_body(self):
        for token in ("[1](https://example.org/a)", "[1][guide]", "[1](#target)"):
            for claim in (CLAIM, CLAIM.rstrip("。")):
                with self.subTest(claim=claim, token=token):
                    result = self.audit(claim + " " + token + BIB)
                    self.assertEqual(result["status"], "needs_review")
                    self.assertFalse(result["claim_index"])
                    self.assertFalse(any(row["claim_ids"] for row in result["sentences"]))
        for fence in ("```", "~~~", "````"):
            with self.subTest(fence=fence):
                code = f"{fence}text\n{CLAIM} [1]\nReferences\n[1] 10.1234/not-real\n{fence}\n"
                result = self.audit(code + CLAIM + " [1]" + BIB)
                self.assertEqual(result["status"], "matched")
                self.assertEqual(result["excluded_markdown_lines"], 5)
                self.assertEqual(len(result["sentences"]), 1)
                self.assertEqual(result["sentences"][0]["claim_ids"], [self.uid])
                only_code = self.audit(code)
                self.assertEqual(only_code["status"], "needs_review")
                self.assertFalse(only_code["claim_index"])
        result = self.audit(CLAIM + " [1]\n```\n" + BIB)
        self.assertIn("unclosed_markdown_fence", result["document_issues"])
        self.assertFalse(result["claim_index"])

    def test_displaying_a_qualitative_source_keeps_its_location_without_making_up_readings(self):
        other = next(c for c in self.catalog.claims.values() if c.uid != self.uid)
        result = self.audit(other.text + " [1]" + BIB)
        entry = result["claim_index"][other.uid]
        self.assertFalse(entry["readings"])
        self.assertEqual(entry["evidence"][0]["id"], other.data["evidence"][0]["id"])

    def test_identical_wording_in_different_papers_does_not_assign_a_shared_reading(self):
        second = "10.1234/another-benchmark"
        other = fixture(self.root / "second", title="Machine learning independent benchmark", doi=second)
        catalog = load_catalog([self.source, other])
        expected = {c.uid for c in catalog.claims.values() if c.data["kind"] == "quantitative"}
        self.assertEqual(len(expected), 2)
        bib = BIB + f"[2] A different experiment. doi:{second}.\n"
        for marker in ("[1,2]", "[1]–[2]", f"[{DOI}; {second}]"):
            with self.subTest(marker=marker):
                self.doc.write_text(CLAIM + " " + marker + bib, encoding="utf8")
                report = claim_links.audit(self.doc, catalog)
                row, = report["sentences"]
                self.assertEqual(report["status"], "needs_review")
                self.assertIn("multiple_sources", row["issues"])
                self.assertEqual(set(row["candidate_ids"]), expected)
                self.assertFalse(row["claim_ids"])
                self.assertFalse(report["claim_index"])
        self.doc.write_text(f"{CLAIM} [1] {CLAIM} [2]" + bib, encoding="utf8")
        separate = claim_links.audit(self.doc, catalog)
        self.assertEqual(separate["status"], "matched")
        self.assertEqual(set(separate["claim_index"]), expected)
        self.assertEqual([len(r["claim_ids"]) for r in separate["sentences"]], [1, 1])
        self.assertEqual(separate["sentences"][0]["claim_ids"], [self.uid])

    def test_bibliography_punctuation_is_resolved_against_all_known_identifiers(self):
        other = fixture(self.root / "other", title="An independent benchmark", doi=DOI + ".")
        catalog = load_catalog([self.source, other])
        self.doc.write_text(CLAIM + " [1]" + BIB, encoding="utf8")
        uncertain = claim_links.audit(self.doc, catalog)
        row, = uncertain["sentences"]
        self.assertIn("ambiguous_reference", row["issues"])
        self.assertFalse(uncertain["claim_index"])
        self.assertFalse(row["claim_ids"])
        only_dotted = load_catalog([other])
        uid = next(c.uid for c in only_dotted.claims.values() if c.data["kind"] == "quantitative")
        self.assertEqual(claim_links.audit(self.doc, only_dotted)["sentences"][0]["claim_ids"], [uid])
        for doi, expected in ((DOI, self.uid), (DOI + ".", uid)):
            with self.subTest(doi=doi):
                self.doc.write_text(f"{CLAIM} [DOI: {doi}]", encoding="utf8")
                exact = claim_links.audit(self.doc, catalog)
                self.assertEqual(exact["status"], "matched")
                self.assertEqual(exact["sentences"][0]["claim_ids"], [expected])

    def test_inconsistent_secondary_identifier_cannot_be_ignored(self):
        report = self.audit(CLAIM + " [1]" + BIB.rstrip() + " PMID: 99999999.\n")
        row, = report["sentences"]
        self.assertIn("source_mismatch", row["issues"])
        self.assertFalse(row["claim_ids"])
        self.assertFalse(report["claim_index"])

    def test_repeated_review_is_one_source_but_an_excluded_sibling_still_blocks_it(self):
        repeated = shutil.copytree(self.source, self.root / "repeated")
        self.doc.write_text(CLAIM + " [1]" + BIB, encoding="utf8")
        catalog = load_catalog([self.source, repeated])
        same = claim_links.audit(self.doc, catalog)
        self.assertEqual(same["status"], "matched")
        self.assertEqual(list(same["claim_index"]), [self.uid])
        self.assertEqual(same["claim_index"][self.uid]["review_runs"], [1, 2])
        excluded = fixture(self.root / "excluded", approved=False)
        for runs in ([self.source, repeated, excluded], [excluded, self.source]):
            with self.subTest(order=[r.name for r in runs]):
                report = claim_links.audit(self.doc, load_catalog(runs))
                row, = report["sentences"]
                self.assertEqual(report["status"], "needs_review")
                self.assertIn("withheld_source", row["issues"])
                self.assertNotIn(self.uid, report["claim_index"])
                self.assertFalse(row["claim_ids"])
                self.assertEqual(row["candidate_ids"], [self.uid])

    def test_a_quantity_hold_survives_batch_order_and_clears_only_on_a_corrected_run(self):
        from litsearch import synthesis

        held = fixture(self.root / "held", misstate_value=True)
        corrected = fixture(self.root / "corrected")
        second = "10.1234/independent-benchmark"
        other = fixture(self.root / "other", title="Independent machine learning benchmark", doi=second)
        with (held / "review_claim_checks.csv").open(encoding="utf-8-sig", newline="") as handle:
            valid, disputed = csv.DictReader(handle)
        self.assertFalse(valid["issues"])
        self.assertIn("numeric_hint_not_in_evidence_quote", disputed["issues"])
        self.assertEqual([valid["review_status"], disputed["review_status"]], ["blocked_quantity"] * 2)
        for name in ("review_ready.json", "review_references.ris", "review_references.bib",
                     "review_references.xml", "review_materials.md"):
            with self.subTest(file=name):
                self.assertNotIn(DOI, (held / name).read_text(encoding="utf-8-sig"))
                self.assertIn(DOI, (corrected / name).read_text(encoding="utf-8-sig"))

        design = read(self.source / "review_ready.json")[0]["claims"][0]["claim_id"]
        result = read(other / "review_ready.json")[0]["claims"][1]["claim_id"]
        spec = save(self.root / "outline.json", outline(design, result))
        self.doc.write_text(f"{CLAIM} [1]\n{CLAIM} [2]" + BIB + f"[2] DOI: {second}.", encoding="utf8")
        for label, runs, restored in (("earlier", (held, other, self.source), False),
                                      ("later", (self.source, other, held), False),
                                      ("unresolved_copy", (self.source, other, held, corrected), False),
                                      ("corrected_only", (self.source, other, corrected), True)):
            with self.subTest(order=label):
                catalog = load_catalog(list(runs))
                a, b = claim_links.audit(self.doc, catalog)["sentences"]
                self.assertEqual(a["claim_ids"], [self.uid] if restored else [])
                self.assertEqual("withheld_source" in a["issues"], not restored)
                self.assertEqual(b["claim_ids"], [result])
                folder = self.root / ("export-" + label)
                summary = synthesis.prepare(folder, runs=runs, outline_file=spec)
                self.assertEqual(summary["cited_papers"], 2 if restored else 1)
                for file in ("manuscript.md", "cited.bib"):
                    content = (folder / file).read_text(encoding="utf8")
                    self.assertEqual(DOI in content, restored)
                    self.assertIn(second, content)
                if summary["word"]:
                    replay = claim_links.audit(folder / "manuscript.docx", catalog)
                    self.assertEqual(replay["status"], "matched")
                    self.assertEqual(set(replay["claim_index"]), {design, result} if restored else {result})

    def test_cli_exports_stable_links_to_approved_cards_and_distinguishes_suggestions(self):
        self.doc.write_text(CLAIM + " [1]\n" + CLAIM.replace("82.1", "78.2") + " [1]" + BIB, encoding="utf8")
        args = ["--document", str(self.doc), "--run", str(self.source), "--out-dir", str(self.out)]
        before = {p: digest(p) for p in [self.doc, *self.source.iterdir()] if p.is_file()}
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(claim_links.main(args), 2)
            original = digest(self.out / "result.json")
            self.assertEqual(claim_links.main(args), 1)
            self.assertEqual(digest(self.out / "result.json"), original)
        self.assertEqual(before, {p: digest(p) for p in before})
        with (self.out / "claim_links.csv").open(encoding="utf-8-sig", newline="") as handle:
            good, wrong = csv.DictReader(handle)
        self.assertEqual(good["claim_id"], self.uid)
        self.assertEqual(good["evidence_id"], self.card["id"])
        self.assertEqual(good["审核批次"], "1")
        self.assertEqual(good["原文指纹"], self.card["source_text_sha256"])
        self.assertEqual(int(good["原句起点"]), self.card["start"])
        self.assertEqual(int(good["原句终点"]), self.card["end"])
        self.assertEqual(good["原句"], self.card["quote"])
        self.assertFalse(good["候选编号"])
        self.assertFalse(wrong["claim_id"])
        self.assertEqual(wrong["候选编号"], self.uid)
        self.assertIn("不一致", wrong["核对提示"])
        report = read(self.out / "result.json")
        self.assertEqual(report["csv_sha256"], digest(self.out / "claim_links.csv"))
        self.assertEqual(report["document_sha256"], before[self.doc])

    def test_existing_markdown_and_word_exports_round_trip_without_new_search(self):
        from litsearch import synthesis

        outline_path = save(self.root / "outline.json", outline(*self.catalog.claims))
        folder = self.root / "writing"
        result = synthesis.prepare(folder, runs=(self.source,), outline_file=outline_path)
        for name in (["manuscript.md", "manuscript.docx"] if result["word"] else ["manuscript.md"]):
            with self.subTest(name=name):
                before = digest(folder / name)
                result = claim_links.run(folder / name, [self.source], self.root / ("check-" + name))
                self.assertEqual(result["status"], "matched", result["sentences"])
                self.assertEqual(result["counts"]["matched"], 2)
                self.assertEqual(digest(folder / name), before)

    def test_multiple_runs_resolve_the_new_destination_once_and_guard_every_input(self):
        sources = [shutil.copytree(self.source, self.root / name) for name in ("one", "two", "three")]
        self.doc.write_text(CLAIM + " [1]" + BIB, encoding="utf8")
        resolve = Path.resolve
        resolved = []

        def track(path, *args, **kwargs):
            resolved.append(path)
            return resolve(path, *args, **kwargs)

        with patch.object(Path, "resolve", track):
            result = claim_links.run(self.doc, sources, self.out)
        self.assertEqual(result["counts"]["matched"], 1)
        self.assertEqual(resolved.count(self.out), 1)
        for source in sources:
            nested = self.root / "one" / ".." / source.name / "new" / "output"
            with self.subTest(source=source.name), self.assertRaisesRegex(ValueError, "输入目录外"):
                claim_links.run(self.doc, sources, nested)
            self.assertFalse((source / "new").exists())

    def test_existing_output_or_symbolic_link_stops_before_resolving_the_target(self):
        self.doc.write_text("Original draft", encoding="utf8")
        self.out.mkdir()
        with patch.object(Path, "resolve", side_effect=AssertionError("must not follow existing paths")):
            for target in (self.out, self.doc):
                with self.assertRaisesRegex(ValueError, "新输出目录"):
                    claim_links.run(self.doc, [self.source], target)
            with patch.object(Path, "is_symlink", return_value=True), self.assertRaisesRegex(ValueError, "新输出目录"):
                claim_links.run(self.doc, [self.source], self.root / "link")
        self.assertEqual(self.doc.read_text(encoding="utf8"), "Original draft")
        self.assertFalse(list(self.out.iterdir()))

    def test_changed_review_cannot_be_resurrected_by_replacing_the_export_hash(self):
        for key in ("claim_id", "quantity_check", "quote"):
            with self.subTest(key=key):
                source = shutil.copytree(self.source, self.root / key)
                self.doc.write_text(CLAIM + " [1]" + BIB, encoding="utf8")
                target = source / "review_ready.json"
                items = read(target)
                bad = items[0]["claims"][1]
                if key == "quote":
                    bad["evidence"][0]["quote"] = "Replaced with a different quote."
                else:
                    bad[key] = "0" * 24 if key == "claim_id" else {"issues": []}
                save(target, items)
                manifest = read(source / "run_manifest.json")
                manifest["reference_exports"]["sha256"][target.name] = hashlib.sha256(target.read_bytes()).hexdigest()
                save(source / "run_manifest.json", manifest)
                with self.assertRaises(ValueError):
                    claim_links.run(self.doc, [source], self.out)
                self.assertFalse(self.out.exists())

    def test_cli_identifies_the_incomplete_review_input_without_creating_a_report(self):
        self.doc.write_text(CLAIM + " [1]" + BIB, encoding="utf8")
        writing = self.root / "writing"
        writing.mkdir()
        save(writing / "synthesis_manifest.json", {})
        partial = self.root / "partial"
        partial.mkdir()
        for name in ("run_manifest.json", "topic_snapshot.json"):
            shutil.copyfile(self.source / name, partial / name)
        for path, reason in ((writing, "综述编排"), (partial, "review_ready.json"),
                             (self.root / "absent", "目录不存在"),
                             (self.source / "review_ready.json", "单个文件")):
            with self.subTest(input=path):
                args = ["--document", str(self.doc), "--run", str(self.source), "--run", str(path),
                        "--out-dir", str(self.out)]
                with contextlib.redirect_stderr(io.StringIO()) as error:
                    self.assertEqual(claim_links.main(args), 1)
                self.assertIn("第 2 个 --run", error.getvalue())
                self.assertIn("主管线", error.getvalue())
                self.assertIn(reason, error.getvalue())
                self.assertFalse(self.out.exists())
        with contextlib.redirect_stderr(io.StringIO()) as error:
            code = claim_links.main(["--run", str(self.source), "--document", str(self.root / "absent.docx"),
                                     "--out-dir", str(self.out)])
        self.assertEqual(code, 1)
        self.assertIn("--document", error.getvalue())
        self.assertNotIn("--run", error.getvalue())
        self.assertFalse(self.out.exists())

    def test_docx_split_runs_and_tracked_changes(self):
        for start in ("", "<w:ins>"):
            stop = "</w:ins>" if start else ""
            path = self.root / "draft.docx"
            xml = (f'<w:document xmlns:w="{NS["w"]}"><w:body>'
                   f'<w:p>{start}<w:r><w:t>{escape(CLAIM[:10])}</w:t></w:r>'
                   f'<w:r><w:t>{escape(CLAIM[10:])} [</w:t></w:r><w:r><w:t>1]</w:t></w:r>{stop}</w:p>'
                   f'<w:p><w:r><w:t>References</w:t></w:r></w:p><w:p><w:r><w:t>[1] {DOI}</w:t></w:r></w:p>'
                   '</w:body></w:document>')
            with ZipFile(path, "w") as archive:
                archive.writestr("word/document.xml", xml)
            before = digest(path)
            report = claim_links.audit(path, self.catalog)
            self.assertEqual(report["document_sha256"], before)
            self.assertEqual(report["status"], "needs_review" if start else "matched")
            self.assertEqual(report["sentences"][0]["claim_ids"], [] if start else [self.uid])

    @unittest.skipUnless(importlib.util.find_spec("lxml"), "optional citation verification")
    def test_word_field_conflict_prevents_trusting_matching_display(self):
        from litsearch_zotero.dynamic_citations import W, field_runs, item_binding, xml_bytes, xml_module
        from tests.extensions.test_dynamic_citations import item
        for doi in (DOI, "10.1234/wrong"):
            binding = item_binding(item(doi))
            et = xml_module()
            root = et.Element(f"{{{W}}}document", nsmap={"w": W})
            body = et.SubElement(root, f"{{{W}}}body")
            p = et.SubElement(body, f"{{{W}}}p")
            et.SubElement(et.SubElement(p, f"{{{W}}}r"), f"{{{W}}}t").text = CLAIM
            payload = {"citationID": "test", "citationItems": [
                {"uris": [binding["uri"]], "itemData": binding["itemData"]}]}
            p.extend(field_runs("ADDIN ZOTERO_ITEM CSL_CITATION " + json.dumps(payload), "[1]"))
            heading = et.SubElement(body, f"{{{W}}}p")
            et.SubElement(et.SubElement(heading, f"{{{W}}}r"), f"{{{W}}}t").text = "References"
            p = et.SubElement(body, f"{{{W}}}p")
            p.extend(field_runs("ADDIN ZOTERO_BIBL {} CSL_BIBLIOGRAPHY", "[1] Synthetic " + DOI))
            path = self.root / "field.docx"
            with ZipFile(path, "w") as archive:
                archive.writestr("word/document.xml", xml_bytes(root))
            report = claim_links.audit(path, self.catalog)
            self.assertEqual(report["status"], "matched" if doi == DOI else "needs_review")
            if doi != DOI:
                self.assertFalse(report["sentences"][0]["claim_ids"])
                self.assertIn("word_fields_uncertain", report["sentences"][0]["issues"])
