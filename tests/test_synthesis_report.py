"""Offline preview and editor behavior on synthetic report data."""
import csv
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from litsearch.synthesis import prepare
from litsearch.synthesis_editor import editor
from litsearch.synthesis_report import _claim, _source_reminders
from litsearch.synthesis_sources import Catalog, load_catalog
from tests.synthesis_fixture import fixture, outline, save
from tests.test_synthesis_reading import pointer


def editor_data(html):
    return json.loads(html.split('id="data">', 1)[1].split('</script>', 1)[0])


class ReportTests(unittest.TestCase):
    def test_each_quote_keeps_its_own_locator_when_the_abstract_and_pdf_text_are_identical(self):
        with tempfile.TemporaryDirectory() as tmp, patch("socket.socket.connect", side_effect=AssertionError):
            catalog = load_catalog([fixture(Path(tmp) / "source")])
            claim = next(iter(catalog.claims.values()))
            abstract = claim.data["evidence"][0]
            pdf = dict(abstract, id="a" * len(abstract["id"]), source_kind="pdf_results", pages=[4, 5])
            locations = {abstract["id"]: "已核验摘要", pdf["id"]: "PDF 第 4、5 页"}
            for cards in ([abstract, pdf], [pdf, abstract]):
                claim.data["evidence"] = cards
                expected = [f'{locations[c["id"]]} · 字符 {c["start"]}–{c["end"]}' for c in cards]
                self.assertEqual(claim.location, " / ".join(expected))
                choice = editor_data(editor({}, catalog, []))["choices"][0]
                self.assertEqual(choice["where"].split(" / "), expected)
                self.assertEqual([q["id"] for q in choice["quotes"]], [c["id"] for c in cards])
                quotes = _claim(claim).split("<blockquote>")[1:]
                self.assertEqual(len(quotes), len(cards))
                for block, card, position in zip(quotes, cards, expected, strict=True):
                    text = block.split("</blockquote>")[0]
                    self.assertIn(position, text)
                    self.assertIn(card["id"], text)
                    self.assertIn(card["quote"], text)

    def test_shared_claim_links_target_the_same_question_and_keep_sentence_order(self):
        with tempfile.TemporaryDirectory() as tmp, patch("socket.socket.connect", side_effect=AssertionError):
            root = Path(tmp)
            run = fixture(root / "source")
            claims = load_catalog([run]).claims
            first, second = claims
            plan = outline(first, second)
            plan["points"][0].update(id="part-A", claims=[first, second])
            plan["points"][1]["id"] = "part-a"
            start = root / "start"
            prepare(start, runs=(run,), outline_file=save(root / "plan.json", plan))
            upper, lower = (start / "draft.txt").read_text(encoding="utf-8").strip().split("\n\n")
            draft = root / "edited.txt"
            line = f"合成测试同时报告了验证设计和读数。 [@{second}, @{first}]"
            draft.write_text("\n".join([upper.splitlines()[0], line, "", lower]), encoding="utf-8")
            out = root / "next"
            prepare(out, runs=(run,), previous=start, draft=draft)
            page = (out / "index.html").read_text(encoding="utf-8")
            for point, refs in (("part-A", [second, first]), ("part-a", [second])):
                section = page.split(f'<article id="q-{point}">', 1)[1].split("</article>", 1)[0]
                sentence = section.split("<ol>", 1)[1].split("</ol>", 1)[0]
                links = [part.split('"', 1)[0] for part in sentence.split('href="#')[1:]]
                self.assertEqual(links, [f"ref-{point}-{uid}" for uid in refs])
                for uid in refs:
                    target = f'id="ref-{point}-{uid}"'
                    self.assertEqual(page.count(target), 1)
                    quotation = section.split(target, 1)[1].split("</details>", 1)[0]
                    self.assertIn(f">{uid}</code>", quotation)
                    for card in claims[uid].data["evidence"]:
                        self.assertIn(card["quote"], quotation)
                        self.assertIn(card["id"], quotation)

    def test_unknown_and_unlinked_claims_do_not_gain_links_to_other_sections(self):
        with tempfile.TemporaryDirectory() as tmp, patch("socket.socket.connect", side_effect=AssertionError):
            root = Path(tmp)
            run = fixture(root / "source")
            first, second = load_catalog([run]).claims
            start, out = root / "start", root / "out"
            prepare(start, runs=(run,), outline_file=save(root / "plan.json", outline(first, second)))
            lines = (start / "draft.txt").read_text(encoding="utf-8").splitlines()
            lines[1] = f"这句话未引用本问题的依据。 [@{second}, @{'0' * 24}]"
            draft = root / "edited.txt"
            draft.write_text("\n".join(lines), encoding="utf-8")
            result = prepare(out, runs=(run,), previous=start, draft=draft)
            self.assertEqual(result["exported_points"], 1)
            page = (out / "index.html").read_text(encoding="utf-8")
            design = page.split('<article id="q-design">', 1)[1].split("</article>", 1)[0]
            self.assertNotIn('href="#ref-', design)
            self.assertIn("未关联到本问题", design)
            self.assertIn("不是当前已审论点", design)
            self.assertIn(f'href="#ref-results-{second}"', page)
            self.assertNotIn(f'id="ref-design-{second}"', page)

    def test_filtered_preview_never_assigns_a_hidden_cards_locator_to_a_visible_quote(self):
        with tempfile.TemporaryDirectory() as tmp, patch("socket.socket.connect", side_effect=AssertionError):
            catalog = load_catalog([fixture(Path(tmp) / "source")])
            claim = next(iter(catalog.claims.values()))
            abstract = claim.data["evidence"][0]
            blocked = dict(abstract, id="b" * len(abstract["id"]), source_kind="pdf_results",
                           pages=[42], eligible=False, quote="Held quote")
            for cards in ([blocked, abstract], [abstract, blocked]):
                claim.data["evidence"] = cards
                choice = editor_data(editor({}, catalog, []))["choices"][0]
                self.assertEqual(choice["quotes"], [{"id": abstract["id"], "quote": abstract["quote"]}])
                self.assertEqual(choice["where"], f'已核验摘要 · 字符 {abstract["start"]}–{abstract["end"]}')
                self.assertIn("PDF 第 42 页", claim.location)

    def test_unlinked_approved_quotes_can_be_checked_before_choosing(self):
        with tempfile.TemporaryDirectory() as tmp, patch("socket.socket.connect", side_effect=AssertionError):
            root = Path(tmp)
            run = fixture(root / "source")
            out = root / "out"
            summary = prepare(out, runs=(run,))
            self.assertEqual((summary["unused"], summary["exported_points"], summary["network_requests"]), (2, 0, 0))
            data = editor_data((out / "index.html").read_text(encoding="utf-8"))
            claims = load_catalog([run]).claims
            self.assertEqual(len(data["choices"]), 2)
            for choice in data["choices"]:
                cards = claims[choice["id"]].data["evidence"]
                self.assertEqual(choice["quotes"], [{"id": c["id"], "quote": c["quote"]} for c in cards])
            self.assertNotIn("another synthetic test set", str(data))
            self.assertTrue(all(not q["claims"] for q in data["outline"]["points"]))

    def test_preview_excludes_held_sources_and_keeps_literal_markup_in_json(self):
        with tempfile.TemporaryDirectory() as tmp, patch("socket.socket.connect", side_effect=AssertionError):
            catalog = load_catalog([fixture(Path(tmp) / "source")])
            held, safe = catalog.claims.values()
            held.caution = "需核对"
            held.data["evidence"][0]["quote"] = "Held quotation"
            literal = "</script><em>literal text</em>"
            safe.data["evidence"][0]["quote"] = literal
            html = editor(outline(), catalog, [])
            self.assertNotIn(literal, html)
            self.assertNotIn("Held quotation", html)
            rows = {c["id"]: c for c in editor_data(html)["choices"]}
            self.assertEqual(rows[held.uid]["quotes"], [])
            self.assertEqual(rows[held.uid]["caution"], held.caution)
            self.assertEqual(rows[safe.uid]["quotes"][0]["quote"], literal)

    def test_partial_retrieval_is_visible_without_changing_the_saved_version_or_claims(self):
        with tempfile.TemporaryDirectory() as tmp, patch("socket.socket.connect", side_effect=AssertionError):
            root = Path(tmp)
            run = fixture(root / "source")
            path = run / "run_manifest.json"
            manifest = json.loads(path.read_bytes())
            manifest["status"] = "completed_with_warnings"
            plan = save(root / "outline.json", outline(*load_catalog([run]).claims))
            for status in ("bounded_retrieval_finished", "partial"):
                manifest["input"] = {"status": status, "path": "private/input/file"}
                save(path, manifest)
                prepare(root / status, runs=(run,), outline_file=plan)
            old, new = root / "bounded_retrieval_finished", root / "partial"
            for name in ("synthesis_manifest.json", "claims.csv", "reading_leads.csv", "draft.txt", "manuscript.md"):
                self.assertEqual((old / name).read_bytes(), (new / name).read_bytes(), name)
            generic = (old / "index.html").read_text(encoding="utf-8")
            partial = (new / "index.html").read_text(encoding="utf-8")
            self.assertIn("运行有提醒", generic.split("<nav>")[0])
            self.assertNotIn("只返回部分结果", generic)
            self.assertIn("原检索只返回部分结果", partial.split("<nav>")[0])
            self.assertEqual(partial.count('href="#source-1"'), 1)
            self.assertEqual(partial.count('id="source-1"'), 1)
            self.assertNotIn("private/input/file", partial)
            self.assertEqual(editor_data(generic), editor_data(partial))

    def test_source_reminders_keep_input_numbers_and_require_an_explicit_partial_marker(self):
        with tempfile.TemporaryDirectory() as tmp, patch("socket.socket.connect", side_effect=AssertionError):
            root = Path(tmp)
            runs = []
            for i, info in enumerate((None, {"status": "partial"}, ["partial"], {"status": "unknown"})):
                run = fixture(root / str(i), approved=False)
                path = run / "run_manifest.json"
                manifest = json.loads(path.read_bytes())
                manifest["status"] = "completed" if i < 2 else "completed_with_warnings"
                manifest["input"] = info
                save(path, manifest)
                runs.append(run)
            prepare(root / "mixed", runs=tuple(runs))
            page = (root / "mixed" / "index.html").read_text(encoding="utf-8")
            heading = page.split("<nav>")[0]
            self.assertIn("1 批原检索只返回部分结果", heading)
            self.assertIn("2 批运行有提醒", heading)
            self.assertNotIn('href="#source-1"', heading)
            for i in (2, 3, 4):
                self.assertIn(f'href="#source-{i}">来源 {i}</a>', heading)
                self.assertIn(f'id="source-{i}">来源 {i} · ', page)
            prepare(root / "ordinary", runs=(runs[0],))
            self.assertNotIn('href="#source-', (root / "ordinary" / "index.html").read_text(encoding="utf-8"))

    def test_long_warning_groups_have_separate_previews_and_preserve_every_source_link(self):
        notes = {n: "原检索只返回部分结果" if n % 2 else "运行有提醒" for n in range(1, 21)}
        html = _source_reminders(notes)
        for label in set(notes.values()):
            self.assertIn(f"查看其余 2 批来源（{label}）", html)
        preview, extra = html.split("<details>", 1)
        self.assertEqual(preview.count('href="#source-'), 8)
        self.assertIn('href="#source-17"', extra)
        for n in notes:
            self.assertEqual(html.count(f'href="#source-{n}"'), 1)

    def test_budget_warning_counts_shared_dois_only_once_and_leaves_the_plan_intact(self):
        value = outline()
        dois = [f"10.1234/paper-{i}" for i in range(100)]
        for point in value["points"]:
            point.update(terms=["machine learning"], dois=dois)
        with tempfile.TemporaryDirectory() as tmp, patch("socket.socket.connect", side_effect=AssertionError):
            root = Path(tmp)
            out = root / "report"
            summary = prepare(out, outline_file=save(root / "outline.json", value))
            self.assertEqual((summary["plans"], summary["planned_dois"], summary["network_requests"]), (1, 100, 0))
            batch, = json.loads((out / "synthesis_manifest.json").read_bytes())["search"]
            saved = json.loads((out / batch["file"]).read_bytes())
            self.assertEqual(saved["seeds"], [{"doi": doi} for doi in dois])
            self.assertEqual(saved["budgets"]["pages"], 30)
            self.assertEqual(batch["dois"][dois[-1]], ["design", "results"])
            html = (out / "index.html").read_text(encoding="utf-8")
            self.assertIn("首轮需 101 页", html)
            self.assertIn("最多 30 页、50 次请求", html)
            self.assertIn("seed_routes", html)

    def test_budget_warning_distinguishes_first_pages_from_possible_citation_work(self):
        value = outline()
        sources = ["crossref", "dblp", "doaj", "openalex", "openaire", "europepmc"]
        with tempfile.TemporaryDirectory() as tmp, patch("socket.socket.connect", side_effect=AssertionError):
            root = Path(tmp)

            def preview(terms, seeds):
                for point in value["points"]:
                    point.update(terms=[f"learning method {i}" for i in range(terms)],
                                 dois=[f"10.1234/seed-{i}" for i in range(seeds)])
                out = root / str(seeds)
                prepare(out, outline_file=save(root / "outline.json", value))
                html = (out / "index.html").read_text(encoding="utf-8")
                return html.split('id="search">')[1].split("</section>")[0]

            value["sources"] = sources
            first, second = preview(11, 0).split("第 2 批计划")
            self.assertIn("首轮需 36 页", first)
            self.assertNotIn("seed_routes", first)
            self.assertNotIn("预算提示", second)  # Exactly 30 routes, no DOI lookups.
            value["sources"] = ["crossref"]
            html = preview(1, 10)
            self.assertIn("若每个 DOI", html)
            self.assertIn("连同首轮共需 31 页", html)
            self.assertNotIn("首轮需 31 页", html)
            self.assertNotIn("预算提示", preview(1, 9))

    def test_search_plan_links_include_shared_doi_owners_without_moving_the_warnings(self):
        value = outline()
        doi = "10.1234/shared"
        value["points"][0].update(terms=[f"split {i}" for i in range(6)], dois=[doi])
        value["points"][1].update(terms=["confidence interval"], dois=[doi])
        value["points"].append(dict(id="empty", section="方法", question="如何验证？", dois=[doi]))
        with tempfile.TemporaryDirectory() as tmp, patch("socket.socket.connect", side_effect=AssertionError):
            root = Path(tmp)
            out = root / "report"
            result = prepare(out, outline_file=save(root / "plan.json", value))
            self.assertEqual((result["plans"], result["planned_dois"], result["network_requests"]), (2, 1, 0))
            html = (out / "index.html").read_text(encoding="utf8")
            plans = html.split('id="search">', 1)[1].split("</section>", 1)[0]
            first, second = plans.split("第 2 批计划")
            ids = ("design", "results", "empty")
            links = "、".join(f'<a href="#q-{uid}">{uid}</a>' for uid in ids)
            self.assertIn(f"指定 DOI　{doi}　→　{links}", first)
            self.assertIn('split 0　→　<a href="#q-design">design</a>', first)
            self.assertIn('confidence interval　→　<a href="#q-results">results</a>', second)
            self.assertIn("results 的检索词在其他批次", first)
            self.assertIn("empty 未填写检索词", first)
            self.assertNotIn(doi, second)
            for uid in ids:
                self.assertEqual(html.count(f'id="q-{uid}"'), 1)

    def test_many_search_owners_use_one_ordered_directory_and_keep_each_mapping(self):
        value = outline()
        ids = [f"Q_{i}-a" for i in reversed(range(30))]
        terms = [f"test point {i}" for i in range(50)]
        points = [dict(id=uid, section="实验", question=uid, terms=terms) for uid in ids]
        value["points"] = points + [dict(id="unused", section="空白", question="无检索项")]
        with tempfile.TemporaryDirectory() as tmp, patch("socket.socket.connect", side_effect=AssertionError):
            root = Path(tmp)
            for extra in (False, True):
                if extra:
                    points[0]["terms"] = terms + ["one extra"]
                out = root / str(extra)
                prepare(out, outline_file=save(root / "plan.json", value))
                html = (out / "index.html").read_text(encoding="utf8")
                plans = html.split('id="search">', 1)[1].split("</section>", 1)[0]
                links = "、".join(f'<a href="#q-{uid}">{uid}</a>' for uid in ids)
                self.assertNotIn("#q-unused", plans)
                if extra:
                    self.assertEqual(plans.count('href="#q-'), len(ids))
                    self.assertIn(links, plans.split("</details>", 1)[0])
                    self.assertIn("one extra　→　" + ids[0], plans)
                    self.assertEqual(plans.count("　→　" + "、".join(ids)), len(terms))
                else:
                    self.assertNotIn("plan-questions", plans)
                    self.assertEqual(plans.count("　→　" + links), len(terms))

    def test_shared_doi_warning_names_only_the_question_without_a_matching_search(self):
        value = outline()
        for point in value["points"]:
            point["dois"] = ["10.1234/shared"]
        value["points"][1]["terms"] = []
        with tempfile.TemporaryDirectory() as tmp, patch("socket.socket.connect", side_effect=AssertionError):
            root = Path(tmp)
            out = root / "report"
            result = prepare(out, outline_file=save(root / "plan.json", value))
            self.assertEqual((result["planned_dois"], result["deferred_dois"], result["network_requests"]), (1, 0, 0))
            html = (out / "index.html").read_text(encoding="utf-8")
            self.assertIn("results 未填写检索词", html)
            self.assertNotIn("design 未填写检索词", html)
            self.assertNotIn("results 的检索词在其他批次", html)

    def test_missing_terms_leave_a_visible_pending_doi_without_a_fake_query(self):
        value = outline()
        for point in value["points"]:
            point.update(terms=[], dois=["10.1234/synthetic"])
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            out = root / "report"
            summary = prepare(out, outline_file=save(root / "plan.json", value))
            self.assertEqual((summary["plans"], summary["planned_dois"], summary["deferred_dois"]), (0, 0, 1))
            self.assertIn("未列入补查计划的 DOI", (out / "index.html").read_text(encoding="utf8"))
            self.assertFalse((out / "search").exists())

    def long_preview(self, points, leads):
        with tempfile.TemporaryDirectory() as tmp, patch("socket.socket.connect", side_effect=AssertionError):
            root = Path(tmp)
            out = root / "report"
            spec = save(root / "outline.json", dict(outline(), points=points))
            with patch("litsearch.synthesis.load_catalog", return_value=Catalog(leads=leads)):
                summary = prepare(out, outline_file=spec)
            self.assertEqual(summary["lead_matches"], len(points) * len(leads))
            self.assertEqual((summary["gaps"], summary["exported_points"]), (len(points), 0))
            page = (out / "index.html").read_text(encoding="utf-8")
            with (out / "reading_leads.csv").open(encoding="utf-8-sig", newline="") as src:
                return page.split('id="reading">')[1].split("</section>")[0], list(csv.DictReader(src))

    def test_extra_cautions_outside_the_preview_point_to_the_original_reading_list(self):
        visible = [pointer(n, "metadata_conflict") for n in (12, 15, 23, 67, 90)]
        hidden = pointer(12, "verify", run=2, title="Machine learning hidden source")
        hidden.caution = "额外提醒 <private>"
        page, table = self.long_preview(outline()["points"], [hidden, *visible])
        self.assertEqual(len(table), 6)
        self.assertEqual((table[5]["来源组"], table[5]["总表序号"], table[5]["候选序号"]), ("2", "12", "11"))
        self.assertIn(hidden.caution, table[5]["按问题核对"])
        self.assertIn("预览外有 1 条线索带额外风险提示", page)
        self.assertIn('href="reading_leads.csv">打开完整线索表</a>', page)
        self.assertIn("按原顺序查看 L6 的“按问题核对”列", page)
        self.assertIn("L1 是完整线索表的第一条数据，表头不计", page)
        self.assertEqual(page.count("<li>"), 5)
        self.assertNotIn(hidden.title, page)
        self.assertNotIn("private", page)

    def test_extra_caution_count_excludes_previewed_rows_and_bounds_the_list(self):
        rows = [pointer(n, "verify") for n in range(90, 105)]
        for row in rows:
            row.caution = "另有警示"
        page, table = self.long_preview(outline()["points"], rows[::-1])
        self.assertEqual([int(row["总表序号"]) for row in table], list(range(90, 105)))
        self.assertIn("预览外有 10 条线索带额外风险提示", page)
        self.assertIn("按原顺序查看 L6、L7、L8、L9、L10、L11、L12、L13 的", page)
        self.assertIn("这里只列出前 8 条", page)
        self.assertNotIn("L14", page)
        self.assertEqual(page.count("另有警示"), 5)
        self.assertNotIn("额外风险提示", self.long_preview(outline()["points"], rows[:5])[0])
        other = [pointer(n, "metadata_conflict") for n in range(2, 9)]
        self.assertNotIn("额外风险提示", self.long_preview(outline()["points"], other)[0])

    def test_long_preview_keeps_holds_and_points_to_the_question_requiring_the_doi(self):
        points = [dict(id=f"p{i}", section="验证", question="测试集？", terms=["machine learning"], pdf=True)
                  for i in range(1, 10)]
        points[-1]["dois"] = ["10.1234/target"]
        hold = pointer(2, "review_abstract", doi="10.1234/target")
        hold.caution = "另一批有数值疑点，需核对 <原文>"
        preview, (first, second) = self.long_preview(points, [hold, pointer(3, "review_abstract")])
        self.assertIn("另一批有数值疑点，需核对 &lt;原文&gt;", preview)
        self.assertIn("需补全文证据", preview)
        self.assertNotIn("核对摘要", preview)
        self.assertIn('指定 DOI 的问题　<a href="#q-p9">p9</a>', preview)
        self.assertIn("共 9 个问题，其中 1 个指定此 DOI", preview)
        self.assertEqual(preview.count('href="#q-'), 16)
        self.assertEqual((first["指定 DOI 的问题"], second["指定 DOI 的问题"]), ("p9", ""))
        self.assertEqual(first["原复核清单操作"], "核对摘要")
        self.assertEqual(first["涉及问题"].split(), [p["id"] for p in points])

    def test_long_preview_does_not_give_one_instruction_for_mixed_requirements(self):
        points = [dict(id=f"p{i}", section="验证", question="测试集？", terms=["machine learning"],
                       pdf=i % 2 == 0, dois=["10.1234/target"]) for i in range(10)]
        row = pointer(2, "review_abstract", doi="10.1234/target")
        preview, (result,) = self.long_preview(points, [row])
        self.assertIn("各问题的核对要求不同", preview)
        self.assertNotIn("核对摘要", preview)
        self.assertIn("共 10 个问题", preview)
        self.assertEqual(preview.count('href="#q-'), 8)
        self.assertIn("需补全文证据", result["按问题核对"])
        self.assertIn("核对摘要", result["按问题核对"])

    def test_preview_is_bounded_and_preserves_raw_links_without_leaking_abstracts(self):
        self.spec = outline()
        leads = [pointer(i, "verify", title=f"Machine learning {i}", abstract="Private sample")
                 for i in range(2, 22)]
        leads.append(pointer(22, "review_abstract", title="Machine learning <script>alert(1)</script>"))
        with tempfile.TemporaryDirectory() as tmp, patch("socket.socket.connect", side_effect=AssertionError):
            root = Path(tmp)
            out = root / "report"
            with patch("litsearch.synthesis.load_catalog", return_value=Catalog(leads=leads)):
                summary = prepare(out, outline_file=save(root / "spec.json", self.spec))
            self.assertEqual(summary["lead_groups"], {"hold": 0, "read": 1, "verify": 20, "supply": 0, "outside": 0})
            self.assertEqual((summary["lead_rows"], summary["lead_matches"]), (21, 42))
            self.assertFalse((out / "manuscript.md").exists())
            html = (out / "index.html").read_text(encoding="utf-8")
            self.assertIn("总表第 22 条", html)
            self.assertNotIn("总表第 21 条", html)
            self.assertNotIn("<script>alert", html)
            self.assertIn("&lt;script&gt;", html)
            self.assertNotIn("Private sample", html)
            with (out / "reading_leads.csv").open(encoding="utf-8-sig", newline="") as handle:
                rows = list(csv.DictReader(handle))
            self.assertEqual(len(rows), 21)
            self.assertEqual(rows[0]["总表序号"], "22")
            self.assertNotIn("Private sample", str(rows))
