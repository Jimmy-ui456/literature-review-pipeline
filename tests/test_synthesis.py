"""Offline synthesis tests with fictitious papers and explicit, test-only decisions."""
from __future__ import annotations

import contextlib
import csv
import hashlib
import importlib.util
import io
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from litsearch import discovery, synthesis
from litsearch.synthesis_sources import load_catalog
from tests.synthesis_fixture import fixture, outline, read, save


class SynthesisTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        block = patch("socket.socket.connect", side_effect=AssertionError("unexpected network"))
        block.start()
        self.addCleanup(block.stop)
        self.run_dir = fixture(self.root / "source")
        self.ids = list(load_catalog([self.run_dir]).claims)
        self.spec = save(self.root / "plan.json", outline(*self.ids))
        self.out = self.root / "out"

    def make(self, target=None, **kwargs):
        kwargs.setdefault("runs", (self.run_dir,))
        if "previous" not in kwargs:
            kwargs.setdefault("outline_file", self.spec)
        return synthesis.prepare(target or self.out, **kwargs)

    def test_tex_doi_breaks_keep_long_identifiers_visible_and_hyphens_literal(self):
        doi = "10.1234/" + "x" * 15 + "-cohort--a" + "w" * 114
        run = fixture(self.root / "long", doi=doi)
        plan = save(self.root / "long.json", outline(*load_catalog([run]).claims))
        self.make(runs=(run,), outline_file=plan)
        tex = (self.out / "manuscript.tex").read_text(encoding="utf-8")
        self.assertIn(r"\raggedright", tex.split(r"\begin{thebibliography}")[1])
        entry, = [line for line in tex.splitlines() if line.startswith(r"\bibitem{")]
        self.assertIn(r"\mbox{10.1234/", entry)
        rendered = entry[entry.index(r"\mbox{10.1234/"):]
        parts = rendered.split(r"\allowbreak{}")
        self.assertGreater(len(parts), 1)
        self.assertTrue(all(s.startswith(r"\mbox{") and s.endswith("}") for s in parts))
        chunks = [s.removeprefix(r"\mbox{").removesuffix("}").replace("-{}", "-") for s in parts]
        self.assertTrue(all(0 < len(c) <= 34 and not c.endswith("-") for c in chunks))
        self.assertNotIn("--", rendered)
        self.assertEqual("".join(chunks), doi)
        self.assertIn(doi, (self.out / "manuscript.md").read_text(encoding="utf-8"))
        self.assertIn(doi, (self.out / "cited.bib").read_text(encoding="utf-8"))

    @unittest.skipUnless(importlib.util.find_spec("docx"), "optional Word export dependency not installed")
    def test_word_resolves_each_body_style_once_and_preserves_pending_paragraphs(self):
        from docx import Document
        from docx.parts.document import DocumentPart

        spec = outline(*self.ids)
        spec["points"].append(dict(spec["points"][0], id="pending", section="待补材料", claims=[]))
        with patch.object(DocumentPart, "get_style_id", autospec=True, side_effect=DocumentPart.get_style_id) as lookup:
            report = self.make(outline_file=save(self.spec, spec))
        self.assertTrue(report["word"])
        self.assertEqual(report["exported_points"], 2)
        paragraphs = Document(self.out / "manuscript.docx").paragraphs
        self.assertEqual([p.style.name for p in paragraphs],
                         ["Title", "Normal", "Heading 1", "Normal", "Heading 1", "Normal", "Heading 1", "Normal"])
        self.assertEqual([p.text for p in paragraphs[2::2]], ["实验设计", "结果", "待补材料"])
        self.assertIn("82.1%", paragraphs[5].text)
        self.assertIn("待补证据或核对表述 · pending", paragraphs[-1].text)
        self.assertEqual(paragraphs[-1].style.paragraph_format.line_spacing, 1.4)
        names = [call.args[1] for call in lookup.call_args_list]
        for name in ("Heading 1", "Normal"):
            self.assertEqual(names.count(name), 1, names)

    @unittest.skipUnless(importlib.util.find_spec("docx"), "optional Word export dependency not installed")
    def test_word_adds_only_one_template_per_body_style(self):
        from docx import Document
        from docx.document import Document as WordDocument
        from litsearch.synthesis_export import _word

        body = [("Heading 1" if i % 20 == 0 else "Normal", f"核对段落 {i}") for i in range(128)]
        path = self.root / "paragraphs.docx"
        with patch.object(WordDocument, "add_paragraph", autospec=True,
                          side_effect=WordDocument.add_paragraph) as add:
            self.assertTrue(_word(path, "标题", "说明", body))
        # Title and note, then one style lookup and insertion per distinct style.
        self.assertLessEqual(add.call_count, 4)
        self.assertEqual([(p.style.name, p.text) for p in Document(path).paragraphs[2:]], body)

    @unittest.skipUnless(importlib.util.find_spec("docx"), "optional Word export dependency not installed")
    def test_word_keeps_empty_runs_out_and_section_properties_last(self):
        from docx import Document
        from docx.oxml.ns import qn
        from litsearch.synthesis_export import _word

        path = self.root / "mixed.docx"
        body = [("Heading 1", ""), ("Normal", " \t 模型 A & <B> \x00\n 𠀀  "),
                ("Normal", " \ufffe\t"), ("Heading 1", "下一节"), ("Normal", "[10.5555/test]"),
                ("Normal", ""), ("Normal", "无引文")]
        self.assertTrue(_word(path, "标题", "说明", body))
        doc = Document(path)
        self.assertEqual([node.tag for node in doc.element.body],
                         [qn("w:p")] * (len(body) + 2) + [qn("w:sectPr")])
        self.assertEqual([p.text for p in doc.paragraphs],
                         ["标题", "说明", "", "模型 A & <B> 𠀀", "", "下一节", "[10.5555/test]", "", "无引文"])
        for paragraph, (style, _) in zip(doc.paragraphs[2:], body, strict=True):
            self.assertEqual(paragraph.style.name, style)
            self.assertEqual(len(paragraph.runs), int(bool(paragraph.text)))
            self.assertEqual([t.text for t in paragraph._p.iter(qn("w:t"))],
                             [paragraph.text] if paragraph.text else [])

    def test_manual_dois_with_brackets_remain_distinct_without_becoming_citations(self):
        from litsearch.citation_numbers import URL_RE
        from litsearch.core import doi_url, norm_doi

        names = ["10.1234/example[7]", "10.1234/example［7］", "10.1234/part%5b[2]#a"]
        runs = [fixture(self.root / f"manual-{i}", doi=doi) for i, doi in enumerate(names)]
        catalog = load_catalog(runs)
        spec = outline()
        spec["points"] = [dict(spec["points"][0], id=f"q{i}", claims=[uid])
                          for i, (uid, claim) in enumerate(catalog.claims.items())
                          if claim.data["kind"] == "qualitative"]
        summary = self.make(runs=tuple(runs), outline_file=save(self.spec, spec))
        self.assertEqual((summary["manual_citations"], summary["cited_papers"]), (3, 3))
        copies = [(self.out / "manuscript.md").read_text(encoding="utf8")]
        if summary["word"]:
            from docx import Document
            from litsearch_zotero.dynamic_citations import scan
            path = self.out / "manuscript.docx"
            copies.append("\n".join(p.text for p in Document(path).paragraphs))
            scanned = scan(path)
            self.assertFalse(scanned["groups"])
            self.assertFalse(scanned["unresolved_numeric"])
        for text in copies:
            self.assertEqual(text.count("请手动核对 DOI "), 3)
            shown = URL_RE.findall(text)
            self.assertCountEqual(shown, [doi_url(name) for name in names])
            self.assertCountEqual([norm_doi(value) for value in shown], names)

    def test_markdown_keeps_backticks_in_a_doi_out_of_code_spans(self):
        from litsearch.claim_links import audit

        doi = "10.5555/a`b`%60#s"
        run = fixture(self.root / "ticks", doi=doi)
        catalog = load_catalog([run])
        summary = self.make(runs=(run,), outline_file=save(self.spec, outline(*catalog.claims)))
        self.assertEqual(summary["manual_citations"], 0)
        md = self.out / "manuscript.md"
        report = audit(md, catalog)
        self.assertEqual(report["status"], "matched")
        self.assertCountEqual(report["claim_index"], catalog.claims.keys())
        self.assertEqual(md.read_text(encoding="utf8").count(r"\[10.5555/a\`b\`%60\#s\]"), 2)
        if summary["word"]:
            from litsearch_zotero.dynamic_citations import scan
            word = self.out / "manuscript.docx"
            self.assertEqual([g["dois"] for g in scan(word)["groups"]], [[doi], [doi]])
            self.assertEqual(audit(word, catalog)["claim_index"], report["claim_index"])

    def test_backticks_cannot_pair_across_two_different_sources(self):
        from litsearch.claim_links import audit
        from litsearch.outputs import _md_text
        from litsearch.synthesis_export import _cite

        names = ["10.5555/tick`one", "10.5555/tick%60one", "10.5555/tick`two"]
        runs = [fixture(self.root / f"group-{i}", doi=doi) for i, doi in enumerate(names)]
        catalog = load_catalog(runs)
        claims = {c.paper["doi"]: c for c in catalog.claims.values() if c.data["kind"] == "quantitative"}
        citation = _cite([claims[name].paper for name in names])
        self.assertEqual(citation, " [" + "; ".join(names) + "]")
        path = self.root / "group.md"
        path.write_text(_md_text(claims[names[0]].text + citation), encoding="utf8")
        row, = audit(path, catalog)["sentences"]
        self.assertEqual(row["sources"], [["doi:" + name] for name in names])
        self.assertEqual(row["issues"], ["multiple_sources"])
        self.assertCountEqual(row["candidate_ids"], [c.uid for c in claims.values()])
        self.assertFalse(row["claim_ids"])

    def test_quoted_doi_inside_an_example_remains_unlinked(self):
        from litsearch.claim_links import audit
        from litsearch.core import doi_url

        run = fixture(self.root / "example", doi="10.5555/tick`one%60")
        catalog = load_catalog([run])
        claim = next(iter(catalog.claims.values()))
        marker = "[" + doi_url(claim.paper["doi"]) + "]"
        sample = self.root / "example.md"
        for example in ("`" + marker + "`", "``" + marker + "``", marker + "(#example)"):
            with self.subTest(example=example):
                sample.write_text(f"{claim.text} {example}", encoding="utf8")
                report = audit(sample, catalog)
                self.assertEqual(report["status"], "needs_review")
                self.assertFalse(report["claim_index"])

    def test_tex_checks_both_cjk_fonts_and_keeps_the_ctex_fallback(self):
        self.make()
        tex = (self.out / "manuscript.tex").read_text(encoding="utf-8")
        preamble, body = tex.split(r"\begin{document}")
        self.assertIn(r"\documentclass[UTF8,11pt]{ctexart}", preamble)
        guarded = (r"\ifdefined\XeTeXversion\IfFontExistsTF{SimSun}{\IfFontExistsTF{SimHei}"
                   r"{\setCJKmainfont[BoldFont=SimHei]{SimSun}}{}}{}\fi")
        self.assertIn(guarded, "".join(preamble.replace("%\n", "").split()))
        self.assertNotIn(r"\setCJKmainfont", body)
        self.assertIn("机器学习验证方法", body)

    def test_cross_section_links_and_export(self):
        before = {p.name: p.read_bytes() for p in self.run_dir.iterdir() if p.is_file()}
        summary = self.make()
        self.assertEqual((summary["points"], summary["linked"], summary["cited_papers"]), (2, 2, 1))
        self.assertEqual((summary["gaps"], summary["exported_points"], summary["plans"]), (0, 2, 0))
        self.assertEqual(summary["network_requests"], 0)
        self.assertEqual(before, {p.name: p.read_bytes() for p in self.run_dir.iterdir() if p.is_file()})
        self.assertNotIn("synthetic-pending", (self.out / "index.html").read_text(encoding="utf-8"))
        self.assertIn("82.1", (self.out / "comparison.csv").read_text(encoding="utf-8-sig"))
        self.assertEqual((self.out / "cited.bib").read_text(encoding="utf-8").count("@"), 1)
        tex = (self.out / "manuscript.tex").read_text(encoding="utf-8")
        self.assertEqual(tex.count(r"\cite{"), 2)
        self.assertEqual(tex.count(r"\bibitem{"), 1)
        self.assertIn(r"\mbox{10.1234/synthetic-validation}", tex)
        self.assertIn(r"82.1\%", tex)
        if summary["word"]:
            from litsearch_zotero.dynamic_citations import scan
            report = scan(self.out / "manuscript.docx")
            self.assertEqual([r["dois"] for r in report["groups"]], [["10.1234/synthetic-validation"]] * 2)
        self.assertEqual(self.ids, [row["claim_id"] for row in read(self.run_dir / "review_ready.json")[0]["claims"]])

    def test_suggestions_do_not_credit_questions_or_generate_text(self):
        summary = self.make(outline_file=save(self.spec, outline()))
        self.assertEqual((summary["gaps"], summary["unused"], summary["planned_terms"]), (2, 2, 2))
        self.assertFalse((self.out / "manuscript.md").exists())
        manifest = read(self.out / "synthesis_manifest.json")
        self.assertEqual(manifest["points"][1]["suggested"], self.ids[1:])
        self.assertEqual(manifest["search"][0]["terms"]["machine learning"], ["design", "results"])
        plan = self.out / manifest["search"][0]["file"]
        self.assertEqual(read(plan.parent / "discovery.json")["status"], "offline_plan")
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(discovery.main(["--from-plan", str(plan), "--out-dir", str(self.root / "copy")]), 0)
        self.assertEqual(read(plan), read(self.root / "copy/plan.json"))

    def test_long_title_and_reference_like_heading_never_change_word_citations(self):
        spec = outline(*self.ids)
        spec["title"] = "机器学习" * 80 + " [10.1234/foreign]"
        spec["points"][0]["section"] = "References"
        spec["points"][1]["section"] = "比较 [7]"
        summary = self.make(outline_file=save(self.spec, spec))
        self.assertEqual(read(self.out / "outline.json")["title"], spec["title"])
        md = (self.out / "manuscript.md").read_text(encoding="utf8")
        self.assertIn("正文 · References", md)
        self.assertIn("比较 〔7〕", md)
        if summary["word"]:
            from docx import Document
            from litsearch_zotero.dynamic_citations import scan
            doc = Document(self.out / "manuscript.docx")
            self.assertIn("机器学习" * 80, doc.paragraphs[0].text)
            report = scan(self.out / "manuscript.docx")
            self.assertEqual([g["dois"] for g in report["groups"]], [["10.1234/synthetic-validation"]] * 2)
            self.assertFalse(report["unresolved_numeric"])

    def test_fullwidth_and_invisible_heading_text_cannot_supply_or_hide_citations(self):
        from litsearch.claim_links import audit

        catalog = load_catalog([self.run_dir])
        for i, (title, first, second) in enumerate([
            ("比较［7］", "验证［2–4］", "题目 [\u200b8]"),
            ("\u200b References", "参考文献 \u200b", "图示［样例］"),
        ]):
            with self.subTest(title=title):
                spec = outline(*self.ids)
                spec["title"] = title
                spec["points"][0]["section"] = first
                spec["points"][1]["section"] = second
                out = self.root / f"case-{i}"
                summary = self.make(out, outline_file=save(self.spec, spec))
                saved = read(out / "outline.json")
                self.assertEqual(saved["title"], title)
                self.assertEqual([p["section"] for p in saved["points"]], [first, second])
                self.assertEqual((summary["exported_points"], summary["cited_papers"]), (2, 1))
                for ext in (["md", "docx"] if summary["word"] else ["md"]):
                    report = audit(out / f"manuscript.{ext}", catalog)
                    self.assertEqual([r["claim_ids"] for r in report["sentences"]], [[k] for k in self.ids])
                    self.assertFalse(report["document_issues"])
                md = (out / "manuscript.md").read_text(encoding="utf8")
                self.assertIn("比较〔7〕" if i == 0 else "图示［样例］", md)
                tex = (out / "manuscript.tex").read_text(encoding="utf8")
                self.assertNotIn("\u200b", tex)
                self.assertIn(r"\allowbreak{}", tex.split(r"\begin{thebibliography}")[0])
                if summary["word"]:
                    from litsearch_zotero.dynamic_citations import scan
                    scanned = scan(out / "manuscript.docx")
                    self.assertFalse(scanned["existing_bibliography"])
                    self.assertFalse(scanned["unresolved_numeric"])
                    self.assertEqual(len(scanned["groups"]), 2)

    def test_claim_reorder_is_stable_and_wrong_role_withheld(self):
        new = fixture(self.root / "new", reverse=True)
        self.assertEqual(self.ids[::-1], list(load_catalog([new]).claims))
        self.assertEqual(self.make(runs=(new,))["gaps"], 0)
        other = fixture(self.root / "other", role="background")
        self.assertEqual(self.make(self.root / "other-report", runs=(other,))["exported_points"], 1)
        self.assertEqual(self.make(self.root / "both", runs=(other, new))["withheld"], 2)

    def test_duplicate_papers_and_cross_run_exclusions_do_not_inflate_counts(self):
        second = fixture(self.root / "second", subject="validation")
        ids = list(load_catalog([second]).claims)
        plan = outline(*self.ids)
        plan["points"][0].update(min_papers=2, claims=[self.ids[0], ids[0]])
        result = self.make(runs=(self.run_dir, second), outline_file=save(self.spec, plan))
        self.assertEqual(result["gaps"], 1)
        self.assertIn("共用", (self.out / "audit.csv").read_text(encoding="utf-8-sig"))
        ex = fixture(self.root / "ex", approved=False)
        summary = self.make(self.root / "excluded", runs=(self.run_dir, ex))
        self.assertEqual((summary["withheld"], summary["exported_points"]), (2, 0))

    def test_missing_changed_or_inadequate_evidence_is_not_substituted(self):
        other = fixture(self.root / "other", claim="另一条已审表述。")
        plan = outline(*self.ids)
        plan["points"][1].update(pdf=True, dois=["10.1234/missing"])
        result = self.make(runs=(other,), outline_file=save(self.spec, plan))
        self.assertEqual((result["exported_points"], result["blocked_links"]), (0, 2))
        self.assertNotIn("另一条", (self.out / "draft.txt").read_text(encoding="utf-8"))
        self.assertIn("10.1234/missing", read(self.out / "synthesis_manifest.json")["search"][0]["dois"])

    def test_invalidated_quote_is_rejected_even_when_export_digest_is_updated(self):
        ready = self.run_dir / "review_ready.json"
        rows = read(ready)
        rows[0]["claims"][0]["evidence"][0]["quote"] = "Wrong quote."
        save(ready, rows)
        with self.assertRaises(ValueError):
            self.make()
        path = self.run_dir / "run_manifest.json"
        meta = read(path)
        meta["reference_exports"]["sha256"][ready.name] = hashlib.sha256(ready.read_bytes()).hexdigest()
        save(path, meta)
        with self.assertRaises(ValueError):
            self.make()
        self.assertFalse(self.out.exists())

    def test_edits_require_review_and_locks_protect_whole_question(self):
        self.make()
        edit = self.root / "edit.txt"
        original = (self.out / "draft.txt").read_text(encoding="utf-8")
        adjusted = original.replace("合成测试使用了", "示例使用了")
        edit.write_text(adjusted, encoding="utf-8")
        second, third = self.root / "v2", self.root / "v3"
        with self.assertRaises(ValueError):
            self.make(second, previous=self.out, draft=edit, lock=("design",))
        result = self.make(second, previous=self.out, draft=edit)
        self.assertEqual(result["exported_points"], 1)
        self.assertNotIn("示例使用了", (second / "manuscript.md").read_text(encoding="utf-8"))
        result = self.make(third, previous=second, lock=("design",))
        self.assertEqual((result["locked"], result["exported_points"]), (1, 2))
        self.assertIn("示例使用了", (third / "manuscript.md").read_text(encoding="utf-8"))
        edit.write_text(original, encoding="utf-8")
        with self.assertRaises(ValueError):
            self.make(self.root / "v4", previous=third, draft=edit)
        result = self.make(self.root / "v4", previous=third, draft=edit, unlock=("design",))
        self.assertEqual(result["locked"], 0)
        plan = outline(*self.ids)
        plan["points"].pop(0)
        with self.assertRaises(ValueError):
            self.make(self.root / "lost", previous=third, outline_file=save(self.spec, plan))
        edit.write_text(adjusted.replace("82.1", "92.1"), encoding="utf-8")
        fourth = self.root / "v4a"
        self.assertEqual(self.make(fourth, previous=third, draft=edit)["exported_points"], 1)
        self.assertNotIn("92.1", (fourth / "manuscript.md").read_text(encoding="utf-8"))
        with self.assertRaises(ValueError):
            self.make(self.root / "forced", previous=fourth, lock=("results",))

    def test_rejects_missing_and_extra_tags_cross_references_and_units(self):
        self.make()
        original = (self.out / "draft.txt").read_text(encoding="utf-8")
        for n, (a, b, error) in enumerate([
            (" [@" + self.ids[0] + "]", "", "句末缺少"),
            (self.ids[0], self.ids[1], "未关联到本问题"),
            (self.ids[1], "0" * 24, "不是当前已审论点"),
            (self.ids[1], self.ids[1] + ", @" + self.ids[1], "重复标注"),
            ("82.1%", "82.1‰", "数字或单位"),
            ("82.1%", "−82.1%", "数字或单位"),
            ("。 [@", "。未标注的推断。 [@", "多句话"),
            ("独立验证集", "独立验证集 [10.1234/bad]", "额外引文"),
        ]):
            with self.subTest(error=error):
                edit = self.root / "edit.txt"
                edit.write_text(original.replace(a, b, 1), encoding="utf-8")
                out = self.root / str(n)
                self.assertEqual(self.make(out, draft=edit)["exported_points"], 1)
                self.assertIn(error, (out / "audit.csv").read_text(encoding="utf-8-sig"))

    def test_extra_citation_check_preserves_raw_and_zero_width_readings(self):
        from litsearch.synthesis_draft import has_citation

        for value in ("[\u200b8]", "［\u200b2–4］", "[10.\u200b1234/example]", "[PM\u200bID \u200b42]",
                      "[\u200b@other]", "[A\u200bPMID 42]"):
            with self.subTest(value=value):
                self.assertTrue(has_citation(value))
        for value in ("[对\u200b照组]", "分\u200b组 8", "ML [test set]", "使用过 2–4 个类别"):
            with self.subTest(value=value):
                self.assertFalse(has_citation(value))

    def test_extra_doi_hidden_by_zero_width_space_stays_in_draft_only(self):
        from litsearch.claim_links import audit
        from litsearch.synthesis_draft import read_previous

        claim = "合成测试使用了独立验证集 [10.\u200b5555/extra]。"
        source = fixture(self.root / "other", claim=claim)
        catalog = load_catalog([source])
        first, second = catalog.claims
        spec = save(self.spec, outline(first, second))
        result = self.make(runs=(source,), outline_file=spec)
        self.assertEqual((result["linked"], result["exported_points"]), (2, 1))
        prior = read_previous(self.out)
        self.assertEqual(prior.lines["design"], [f"{claim} [@{first}]"])
        point = read(self.out / "synthesis_manifest.json")["points"][0]
        self.assertFalse(point["exported"])
        problem, = [row for row in point["issues"] if "额外引文" in row["reason"]]
        self.assertEqual((problem["level"], problem["line"]), ("阻止", 1))
        self.assertIn("零宽空格", problem["reason"])
        self.assertIn("U+200B", (self.out / "audit.csv").read_text(encoding="utf-8-sig"))
        for ext in (["md", "docx"] if result["word"] else ["md"]):
            report = audit(self.out / f"manuscript.{ext}", catalog)
            self.assertEqual([s["claim_ids"] for s in report["sentences"]], [[second]])
            self.assertFalse(report["document_issues"])
        with self.assertRaisesRegex(ValueError, "design.*锁定"):
            self.make(self.root / "locked", runs=(source,), previous=self.out, lock=("design",))
        self.assertFalse((self.root / "locked").exists())
        self.assertEqual(read_previous(self.out), prior)

    def test_shared_quotation_not_counted_as_two_independent_papers(self):
        plan = outline(*self.ids)
        plan["points"][0]["claims"] = self.ids
        result = self.make(outline_file=save(self.spec, plan))
        self.assertEqual((result["linked"], result["cited_papers"]), (2, 1))
        with (self.out / "comparison.csv").open(encoding="utf-8-sig", newline="") as f:
            rows = list(csv.DictReader(f))
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["使用位置"], "design results")
        self.assertIn("重复出现", (self.out / "audit.csv").read_text(encoding="utf-8-sig"))

    def test_mask_unsafe_html_tex_and_formula_input(self):
        other = fixture(self.root / "other", claim=r"=1+2 </script><script>bad()</script> \input{foo} & X")
        keys = list(load_catalog([other]).claims)
        plan = outline(*keys)
        plan["points"][0]["section"] = "=1+1"
        self.make(runs=(other,), outline_file=save(self.spec, plan))
        html = (self.out / "index.html").read_text(encoding="utf-8")
        self.assertNotIn("<script>bad()", html)
        self.assertNotIn(r"\input{foo}", (self.out / "manuscript.tex").read_text(encoding="utf-8"))
        with (self.out / "evidence_map.csv").open(encoding="utf-8-sig", newline="") as f:
            row = next(csv.DictReader(f))
        self.assertEqual(row["章节"], "'=1+1")
        self.assertTrue(row["已审表述"].startswith("'="))

    def test_refuse_mutated_snapshot_or_previously_edited_version(self):
        self.make()
        with self.assertRaises(ValueError):
            self.make()
        path = self.out / "draft.txt"
        path.write_text(path.read_text(encoding="utf-8").replace("82.1", "75.0"), encoding="utf-8")
        with self.assertRaises(ValueError):
            self.make(self.root / "tampered", previous=self.out)
        path = self.run_dir / "all_screened_records.json"
        path.write_bytes(path.read_bytes()+b" ")
        with self.assertRaises(ValueError):
            self.make(self.root / "wrong")
        with self.assertRaises(ValueError):
            self.make(self.run_dir / "inside")
        self.assertFalse((self.root / "wrong").exists())

    def test_no_partial_outputs_on_renderer_failure(self):
        with patch("litsearch.synthesis.write_report", side_effect=OSError("disk full")), self.assertRaises(OSError):
            self.make()
        self.assertFalse(self.out.exists())
        self.assertFalse(list(self.root.glob(".synthesis-*")))

    def test_desktop_roundtrip_and_blank_project(self):
        from litsearch.library_actions import synthesize
        parent = str(self.root)
        result = synthesize((), parent, title="规划阶段")
        self.assertTrue(result.attention)
        self.assertTrue(result.report.exists())
        result = synthesize((str(self.run_dir),), parent, outline=str(self.spec))
        self.assertFalse(result.attention)
        locked = synthesize((str(self.run_dir),), parent, previous=str(result.report.parent), lock="results")
        self.assertEqual(read(locked.report.parent / "synthesis_manifest.json")["state"]["locked"], ["results"])
        self.assertNotEqual(result.report.parent, locked.report.parent)
