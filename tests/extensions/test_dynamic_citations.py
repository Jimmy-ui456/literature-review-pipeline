from __future__ import annotations

import json
import importlib.util
from pathlib import Path
import tempfile
import unittest
from zipfile import ZipFile

from litsearch_zotero.dynamic_citations import (
    LocalAPI, convert, document_root, field_runs, item_binding, numeric_refs,
    paragraph_text, prepare, rendered_numbers, scan, sha256, verify, W, xml_bytes, xml_module,
)


def item(doi="10.1000/test", key="ABCD1234"):
    return {"key": key, "version": 1, "data": {"DOI": doi, "itemType": "journalArticle"},
            "links": {"alternate": {"href": "https://www.zotero.org/users/100/items/" + key}},
            "csljson": json.dumps([{"id": "a-citekey", "DOI": doi, "type": "article-journal",
                                    "title": "Synthetic reference", "author": [{"family": "Example"}],
                                    "issued": {"date-parts": [[2000]]}}])}


def docx(path, fragments=None, *, table=False):
    fragments = fragments or ["Before [Example, DOI: 10.1000/test] after."]
    et = xml_module()
    root = et.Element(f"{{{W}}}document", nsmap={"w": W})
    body = et.SubElement(root, f"{{{W}}}body")
    parent = body
    if table:
        parent = et.SubElement(et.SubElement(et.SubElement(body, f"{{{W}}}tbl"), f"{{{W}}}tr"), f"{{{W}}}tc")
    p = et.SubElement(parent, f"{{{W}}}p")
    for fragment in fragments:
        r = et.SubElement(p, f"{{{W}}}r")
        et.SubElement(et.SubElement(r, f"{{{W}}}rPr"), f"{{{W}}}i")
        et.SubElement(r, f"{{{W}}}t").text = fragment
    et.SubElement(body, f"{{{W}}}sectPr")
    with ZipFile(path, "w") as z:
        z.writestr("word/document.xml", xml_bytes(root))
        z.writestr("[Content_Types].xml", '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"/>')
        z.writestr("_rels/.rels", '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"/>')
        z.writestr("word/media/untouched.bin", b"unchanged")


@unittest.skipUnless(importlib.util.find_spec("lxml"), "optional citations dependencies not installed")
class DynamicCitationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.source = self.root / "source.docx"
        self.output = self.root / "output.docx"
        docx(self.source)

    def test_cross_run_citations_preserve_other_text_styles_and_archive_members(self):
        docx(self.source, ["Before [Ex", "ample, DOI: 10.1000/", "test] after [unrelated]."])
        root = document_root(self.source)
        p = root.find(f".//{{{W}}}p")
        p.insert(1, xml_module().Element(f"{{{W}}}proofErr"))
        with ZipFile(self.source) as z:
            members = {n: z.read(n) for n in z.namelist()}
        members["word/document.xml"] = xml_bytes(root)
        with ZipFile(self.source, "w") as z:
            for name, raw in members.items():
                z.writestr(name, raw)
        before = sha256(self.source)
        plan = prepare(self.source, [item()])
        result = convert(plan, self.output)
        self.assertEqual(before, sha256(self.source))
        self.assertEqual(result["citation_groups"], 1)
        self.assertEqual(result["unique_references"], 1)
        self.assertTrue(result["structural_valid"])
        root = document_root(self.output)
        p = root.find(f".//{{{W}}}p")
        self.assertEqual(paragraph_text(p), "Before [1] after [unrelated].")
        self.assertEqual(len(p.findall(f"{{{W}}}r")), len(p.findall(f"{{{W}}}r/{{{W}}}rPr/{{{W}}}i")))
        with ZipFile(self.output) as z:
            self.assertEqual(z.read("word/media/untouched.bin"), b"unchanged")
            self.assertIn(b"ZOTERO_PREF_1", z.read("docProps/custom.xml"))
            self.assertIn(b"custom-properties", z.read("_rels/.rels"))

    def test_grouping_deduplication_repeated_references_and_table(self):
        docx(self.source, ["[DOI: 10.1000/test; DOI: 10.1000/other] middle [DOI: 10.1000/test]"], table=True)
        plan = prepare(self.source, [item(), item("10.1000/other", "EFGH5678")])
        convert(plan, self.output)
        result = verify(self.output)
        self.assertEqual(result["citation_groups"], 2)
        self.assertEqual(result["unique_references"], 2)
        self.assertEqual(result["number_to_doi"], {"1": "10.1000/test"})
        self.assertTrue(result["pending_refresh"])
        self.assertFalse(result["numeric_correspondence_verified"])

    def test_missing_and_ambiguous_bindings_block(self):
        for rows in ([], [item(), item(key="EFGH5678")]):
            plan = prepare(self.source, rows)
            self.assertFalse(plan["ready"])
            with self.assertRaises(ValueError):
                convert(plan, self.output)
            self.assertFalse(self.output.exists())
        plan = prepare(self.source, [item(), item(key="EFGH5678")], {"10.1000/test": "EFGH5678"})
        self.assertTrue(plan["ready"])
        self.assertEqual(plan["bindings"]["10.1000/test"]["key"], "EFGH5678")

    def test_no_overwrite_and_stale_plan(self):
        plan = prepare(self.source, [item()])
        with self.assertRaises(ValueError):
            convert(plan, self.source)
        docx(self.source, ["changed [DOI: 10.1000/test]"])
        with self.assertRaises(ValueError):
            convert(plan, self.output)
        self.assertFalse(self.output.exists())

    def test_existing_dynamic_fields_are_not_reconverted(self):
        convert(prepare(self.source, [item()]), self.output)
        with self.assertRaises(ValueError):
            prepare(self.output, [item()])

    def test_numeric_input_requires_explicit_mapping(self):
        docx(self.source, ["Before [1–2] and [2]."])
        self.assertFalse(scan(self.source)["groups"])
        with self.assertRaises(ValueError):
            scan(self.source, {"1": "10.1000/test"})
        plan = prepare(self.source, [item(), item("10.1000/other", "EFGH5678")],
                       references={"1": "10.1000/test", "2": "10.1000/other"})
        self.assertTrue(plan["ready"])
        self.assertEqual(numeric_refs("[2,4–6]"), ["2", "4", "5", "6"])
        self.assertEqual(rendered_numbers("[1], [2], [4]–[6]"), ["1", "2", "4", "5", "6"])
        with self.assertRaises(ValueError):
            numeric_refs("[6–2]")

    def test_separate_bracket_range_requires_interior_mapping_and_keeps_neighbors(self):
        docx(self.source, ["Left [1]", "–", "[3], [5] right."])
        refs = {str(n): f"10.1000/r{n}" for n in (1, 2, 3, 5)}
        self.assertEqual(scan(self.source)["unresolved_numeric"], ["[1]–[3], [5]"])
        with self.assertRaisesRegex(ValueError, "mapping"):
            scan(self.source, {k: v for k, v in refs.items() if k != "2"})
        plan = prepare(self.source, [item(v, "ABCD000" + k) for k, v in refs.items()], references=refs)
        self.assertEqual(plan["groups"][0]["dois"], list(refs.values()))
        convert(plan, self.output)
        body = document_root(self.output).find(f".//{{{W}}}p")
        self.assertEqual(paragraph_text(body), "Left [1,2,3,4] right.")

    def test_distinct_numeric_ids_must_never_collapse_onto_one_reference(self):
        refs = {"1": "10.1000/Test", "2": "https://doi.org/10.1000/test"}
        for line in ("Claim [1,2].", "Claim [1] then [2].", "Claim [1]–[2]."):
            with self.subTest(line=line):
                docx(self.source, [line])
                with self.assertRaisesRegex(ValueError, "Multiple reference numbers"):
                    prepare(self.source, [item()], references=refs)
        docx(self.source, ["Same reference [1] then [1]."])
        plan = prepare(self.source, [item()], references=refs)
        self.assertTrue(plan["ready"])
        self.assertEqual(len(plan["groups"]), 2)

    def test_url_indices_wrapped_dois_and_unclosed_clusters(self):
        docx(self.source, ["See https://example.org/a[4] and 10.1234/x[7] then ",
                           "[DOI: (https://doi.org/10.1000/foo(2024))]."])
        result = scan(self.source)
        self.assertFalse(result["unresolved_numeric"])
        self.assertEqual(result["dois"], ["10.1000/foo(2024)"])
        for display in ("[1,3", "[1]–[3", "[2,4–5."):
            with self.subTest(display=display):
                docx(self.source, ["Use [DOI: 10.1000/test] and ", display])
                with self.assertRaisesRegex(ValueError, "Unclosed"):
                    prepare(self.source, [item()])
        docx(self.source, ["Model [0.91] and estimate [0.81, 0.92] are unrelated."])
        self.assertFalse(scan(self.source)["unresolved_numeric"])

    def test_explicit_doi_never_selects_a_different_suffix_or_case_variant(self):
        for display, expected, wrong in (
            ("10.1234/Study.", "10.1234/study.", "10.1234/study"),
            ("10.1234/Study,", "10.1234/study,", "10.1234/study"),
            ("10.1234/Study，", "10.1234/study，", "10.1234/study"),
            ("10.1234/Study)", "10.1234/study)", "10.1234/study"),
            ("10.1234/ÄBC", "10.1234/Äbc", "10.1234/äbc"),
            ("https://doi.org/10.1234/A%23B", "10.1234/a#b", "10.1234/a%23b"),
            ("https://doi.org/10.1234/A%3BB", "10.1234/a;b", "10.1234/a"),
            ("https://doi.org/10.1234/A%2CB", "10.1234/a,b", "10.1234/a"),
            ("https://doi.org/10.1234%2FA%2523B", "10.1234/a%23b", "10.1234/a#b"),
            ("10.1234/A%23B", "10.1234/a%23b", "10.1234/a#b"),
        ):
            with self.subTest(display=display):
                docx(self.source, [f"Use [DOI: {display}]."])
                self.assertEqual(scan(self.source)["dois"], [expected])
                self.assertFalse(prepare(self.source, [item(wrong)])["ready"])
                plan = prepare(self.source, [item(wrong), item(expected, "BCDE2345")])
                self.assertTrue(plan["ready"])
                self.assertEqual(plan["bindings"][expected]["key"], "BCDE2345")
                docx(self.source, ["Use [1]."])
                self.assertEqual(scan(self.source, {"1": display})["dois"], [expected])

    def test_chinese_url_boundaries_and_mixed_brackets_do_not_produce_partial_plans(self):
        from litsearch.engineering import _citations
        for token in ("https://example.org/abc[4]", "10.1234%2Fdata[4]", "10.1234/abc<1:X[4]>",
                      "https://doi.org/10.1234/abc<1:X[4]>"):
            with self.subTest(token=token):
                text = f"参见 {token}。另一个结论［1］。"
                docx(self.source, [text])
                self.assertEqual(scan(self.source)["unresolved_numeric"], ["［1］"])
                self.assertEqual(_citations(text), {"1"})
        for display in ("［1]", "[1］", "[1]–［3]", "[1]–3", "[1]–3]"):
            with self.subTest(display=display):
                docx(self.source, ["[DOI: 10.1000/test] and " + display])
                with self.assertRaises(ValueError):
                    prepare(self.source, [item()], references={"1": "10.1000/test"})
        docx(self.source, ["[DOI: https://doi.org/10.1234/abc%GG]"])
        with self.assertRaises(ValueError):
            scan(self.source)
        for joined in ("10.1234/a,10.1234/b", "10.1234/a;10.1234/b"):
            with self.subTest(joined=joined):
                docx(self.source, ["Use [1]."])
                with self.assertRaises(ValueError):
                    scan(self.source, {"1": joined})
        docx(self.source, ["[DOI: 10.1234/a,10.1234/b]"])
        with self.assertRaises(ValueError):
            scan(self.source)

    def test_huge_or_illegal_groups_are_rejected_before_mapping(self):
        for display in ("[" + ",".join(["1"] * 4200) + "]", "[1–502]", "[1]–[502]", "[3–4]–[5]"):
            with self.subTest(length=len(display)), self.assertRaises(ValueError):
                rendered_numbers(display)
        self.assertEqual(len(rendered_numbers("[1–501]")), 501)

    def test_same_five_paper_document_in_word_and_report_preflight(self):
        from litsearch.engineering import audit_report, load_protocol
        catalog = self.root / "sources.json"
        bindings = {i: item_binding(item(f"10.1234/ml-{i}", f"ABCD000{i}")) for i in range(1, 6)}
        sources = [{"id": str(i), "doi": row["doi"], "kind": "research", "access_level": "abstract",
                    "urls": ["https://example.org/paper/" + str(i)], "citation": "Synthetic benchmark",
                    "audit_note": "offline fixture"} for i, row in bindings.items()]
        catalog.write_text(json.dumps({"schema_version": 1, "sources": sources}), encoding="utf8")
        et = xml_module()
        for display in ("[1,3–5]", "[1], [3–5]", "[1], [3]–[5]"):
            with self.subTest(display=display):
                root = et.Element(f"{{{W}}}document", nsmap={"w": W})
                body = et.SubElement(root, f"{{{W}}}body")
                for label, numbers in ((display, (1, 3, 4, 5)), ("[2]", (2,))):
                    p = et.SubElement(body, f"{{{W}}}p")
                    items = [{"uris": [bindings[i]["uri"]], "itemData": bindings[i]["itemData"]} for i in numbers]
                    payload = {"citationID": "test" + str(numbers[0]), "citationItems": items}
                    p.extend(field_runs("ADDIN ZOTERO_ITEM CSL_CITATION " + json.dumps(payload), label))
                heading = et.SubElement(body, f"{{{W}}}p")
                et.SubElement(et.SubElement(heading, f"{{{W}}}r"), f"{{{W}}}t").text = "参考文献"
                for i, binding in bindings.items():
                    p = et.SubElement(body, f"{{{W}}}p")
                    runs = field_runs("ADDIN ZOTERO_BIBL {} CSL_BIBLIOGRAPHY",
                                      f"[ {i} ] Synthetic benchmark. doi:{binding['doi']}.")
                    p.extend(runs[0 if i == 1 else 3:None if i == 5 else -1])
                with ZipFile(self.output, "w") as archive:
                    archive.writestr("word/document.xml", xml_bytes(root))
                before = sha256(self.output)
                result = verify(self.output)
                self.assertTrue(result["numeric_correspondence_verified"], result["errors"])
                self.assertEqual(result["number_to_doi"], {str(i): b["doi"] for i, b in bindings.items()})
                report = audit_report(self.output, catalog, load_protocol("wet_etch"))
                self.assertEqual(report["hard_issues"], [])
                self.assertEqual(report["uncited_reference_numbers"], [])
                self.assertEqual(report["inputs"]["document"]["sha256"], before)
                self.assertEqual(sha256(self.output), before)

    def test_identity_and_remote_api_guard(self):
        broken = item()
        broken["csljson"] = json.dumps([{"DOI": "10.1000/wrong"}])
        with self.assertRaises(ValueError):
            item_binding(broken)
        for url in ("https://localhost:23119", "http://example.org:23119", "http://localhost:23119/other",
                    "http://localhost:80", "http://user@localhost:23119"):
            with self.subTest(url=url), self.assertRaises(ValueError):
                LocalAPI(url)

    def test_unbalanced_fields_fail_verification(self):
        et = xml_module()
        with ZipFile(self.source) as z:
            members = {n: z.read(n) for n in z.namelist()}
        root = document_root(self.source)
        p = root.find(f".//{{{W}}}p")
        for run in field_runs("ADDIN ZOTERO_BIBL {} CSL_BIBLIOGRAPHY", "ref")[:-1]:
            p.append(run)
        members["word/document.xml"] = xml_bytes(root)
        with ZipFile(self.output, "w") as z:
            for name, raw in members.items():
                z.writestr(name, raw)
        self.assertIn("unclosed_fields", verify(self.output)["errors"])


if __name__ == "__main__":
    unittest.main()
