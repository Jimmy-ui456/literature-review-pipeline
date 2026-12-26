"""Independent keyword searches must not inherit a previous subject's vocabulary."""
from __future__ import annotations

import csv
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from litsearch import cli, discovery
from litsearch.core import classify_and_score, keyword_hits, merge_records, passes_final_scope
from litsearch.discovery_bridge import load_discovery_run
from litsearch.evidence import apply_review_decisions, build_evidence_cards, review_template
from litsearch.models import Record
from litsearch.topics import keyword_topic, load_topic
from scripts.run_synthetic_demo import network_blocked
from tests.test_discovery import FakeClient, article, crossref_article, crossref_page, page


class KeywordTopicTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)

    def test_many_keywords_keep_order_boundaries_separators_and_unicode(self):
        from litsearch.core import _keyword_pattern
        from unicodedata import normalize

        terms = ["fiber", "fıber", "fİber", "a b", "a  b", "read-out", "read - out", "cm2",
                 "β-熊果苷", "测试", "optical sensor", "α carrier", "STRASSE", "σ", "K c",
                 "D-panthenol", "i", "β", "µs", "fiber", "a-b", "x y!", "ø", "ſample"]
        for fields in [
            ("FİBER FIBER FıBER", "A—B read‑out.  A‐‐B.", "试验β 熊果苷. Ｋ　c. SS α‑carrier."),
            ("使用２０ cm²: ς.  μs. Straße.   A B.  DLPanthenol.",),
            ("nonfiber read out D‑panthenol", "xxsamplex β测试", "X Y!", "同一处样本"),
            ("opticAL", "sensorium optical", "sensor", "a b", "read out", "K", "c"),
            ("",), (),
        ]:
            expected = [term for term in terms
                        if any(_keyword_pattern(term).search(normalize("NFKC", s)) for s in fields)]
            self.assertEqual(keyword_hits(iter(terms), *fields), expected)
            self.assertEqual(keyword_hits(terms, *fields), expected)

    def test_numeric_subscripts_match_literal_searches_without_joining_free_numbers(self):
        terms = ["B5", "IC50", "H2O", "MoS2", "CO2", "B50", "102", "A23"]
        text = ("B<sub>5</sub> and IC<jats:sub>50</jats:sub> in H<sub>2</sub>O. "
                "MoS₂, CO 2, 10<sub>2</sub>, A<sub>2</sub>3.")
        self.assertEqual(keyword_hits(terms, text), terms[:4])
        self.assertEqual(keyword_hits(terms + ["z" + str(i) for i in range(10)], text), terms[:4])
        row = Record("Example study", abstract=text)
        classify_and_score(row, keyword_topic(["IC50"]))
        self.assertNotEqual(row.relevance_status, "out_of_scope")
        self.assertEqual(row.abstract, text)

    def test_line_wrapped_formula_indices_are_searchable_without_merging_free_numbers(self):
        terms = ["MoS2", "LiFePO4", "Li3PO4", "LiPF6", "CO2", "B50", "102", "A23", "Part2", "Table4"]
        text = ("MoS\n   <sub>2</sub>\n   layers and LiFePO\r\n   <jats:sub>4</jats:sub>.\n"
                "Li\n   <sub>3</sub>\n   PO\n   <sub>4</sub> and LiPF\n   <sub>6</sub>.\n"
                "CO 2, B5 0, 10\n   <sub>2</sub>, A\n   <sub>2</sub>3,\n"
                "Part\n   <sub>2</sub>, Table\n   <sub>4</sub>.")
        self.assertEqual(keyword_hits(terms, text), terms[:4])
        self.assertEqual(keyword_hits(terms[:4], "MoS 2 or LiFePO 4, Li3 PO4, LiPF\n  6"), [])
        row = Record("Studies", abstract=text)
        classify_and_score(row, keyword_topic(["Li3PO4"]))
        self.assertNotEqual(row.relevance_status, "out_of_scope")
        self.assertEqual(row.abstract, text)

    def test_search_preserves_powers_and_fractions_without_losing_unit_variants(self):
        for field, hits, misses in (
            ("at 10² mg", ["10² mg"], ["102 mg", "102", "10"]),
            ("at 102 mg", ["102 mg"], ["10² mg", "10²", "10"]),
            ("at 10<sup>2</sup> mg", ["10² mg"], ["102 mg", "10"]),
            ("at 10^-3 mg", ["10⁻³ mg"], ["10−3 mg", "10", "3 mg"]),
            ("含１０⁻³ mg", ["10⁻³ mg"], ["10−3 mg", "10", "3 mg"]),
            ("1½ mg", ["1½ mg"], ["11", "11⁄2 mg", "2 mg"]),
            ("H₂O and B₁₂", ["H2O", "B12"], ["H²O", "B¹²"]),
            ("H²O", ["H²O"], ["H2O", "H₂O"]),
            ("使用２０ cm²，体积 5 mm³", ["20 cm2", "mm3", "mm³"], ["mm²", "cm3"]),
            ("2₃ or 2³", ["2₃", "2³"], ["23"]),
        ):
            with self.subTest(field=field):
                for padding in ([], ["unrelated" + str(i) for i in range(16)]):
                    self.assertEqual(keyword_hits(hits + misses + padding, field), hits)

    def test_shared_words_do_not_force_a_full_scan_of_every_variant(self):
        from litsearch.core import _keyword_pattern

        terms = [f"color filter {i} fiber" for i in range(100)]
        text = "color filter fiber " * 100 + "color-filter 67 fiber."
        with patch("litsearch.core._keyword_pattern", wraps=_keyword_pattern) as exact:
            self.assertEqual(keyword_hits(terms, text), [terms[67]])
            self.assertEqual(exact.call_count, 1)

    def test_dedup_preserves_a_shorter_source_with_the_only_keyword_hit(self):
        full = Record(title="Study of beta-arbutin", doi="10.1000/study", pmid="1234",
                      abstract="A longer description that only reports the analytical approach.",
                      source_ids=["source A"])
        short = Record(title="Study of β-arbutin", doi=full.doi, abstract="Optical sensor.",
                       source_ids=["source B"])
        for term in ("optical sensor", "β-arbutin"):
            topic = keyword_topic([term])
            for order in ([full, short], [short, full]):
                with self.subTest(term=term, order=order[0].title):
                    merged, = merge_records(order, topic)
                    self.assertTrue(passes_final_scope(merged))
                    self.assertEqual((merged.title, merged.abstract), (short.title, short.abstract))
                    self.assertEqual(merged.pmid, full.pmid)
                    self.assertEqual(merged.source_ids, ["source A", "source B"])
                    self.assertTrue(any("其他来源" in reason for reason in merged.screening_reasons))
                    build_evidence_cards(merged, topic)
                    self.assertFalse(any(c["eligible"] for c in merged.evidence))
                    merged.identity_status, merged.verified_abstract = "verified", "An unrelated measurement."
                    classify_and_score(merged, topic)
                    build_evidence_cards(merged, topic)
                    self.assertNotIn("Optical sensor.", json.dumps(merged.evidence))
        neutral, = merge_records([short, full], keyword_topic(["study"]))
        self.assertEqual(neutral.abstract, full.abstract)
        self.assertEqual(full.title, "Study of beta-arbutin")
        self.assertEqual(short.pmid, "")

    def test_keyword_dedup_never_borrows_a_hit_from_a_conflicting_record(self):
        a = Record(title="An ordinary title", doi="10.1000/one", abstract="Longer unrelated background.")
        b = Record(title=a.title, doi="10.1000/two", abstract="Optical sensor.")
        c = Record(title=a.title, doi=a.doi, abstract="Another unrelated text.")
        results = merge_records([a, b, c], keyword_topic(["optical sensor"]))
        self.assertEqual([r.doi for r in results if passes_final_scope(r)], [b.doi])
        self.assertEqual(len(results), 2)

    def test_topic_is_a_round_trippable_protocol_without_default_vocabulary(self):
        topic = keyword_topic([" Beta-Arbutin ", "β-arbutin", "beta-arbutin"])
        self.assertEqual(topic.products, ("beta-arbutin", "β-arbutin"))
        self.assertFalse(topic.pathway_terms or topic.interventions or topic.hosts)
        for source in ("europepmc", "pubmed", "openalex"):
            query = topic.query(source)
            self.assertIn("β-arbutin", query)
            self.assertNotIn("pantothen", query)
        path = self.root / "topic.json"
        path.write_text(json.dumps(topic.to_dict()), encoding="utf-8")
        self.assertEqual(load_topic(str(path)).fingerprint, topic.fingerprint)
        self.assertNotEqual(keyword_topic(["salicylic acid"]).fingerprint, topic.fingerprint)
        for malformed in ([], [" "], ["*"], ["OR"], ['a" OR X'], ["a\nX"], [None], ["x"] * 101):
            with self.subTest(malformed=malformed), self.assertRaises(ValueError):
                keyword_topic(malformed)

    def test_keyword_matches_do_not_make_out_of_domain_production_claims(self):
        topic = keyword_topic(["β-arbutin", "beta-arbutin", "熊果苷"])
        for title, status in (
            ("β‑Arbutin in analytical standards", "manual_review"),
            ("Beta arbutin optical purity", "manual_review"),
            ("熊果苷的测定方法", "manual_review"),
            ("A review of β-arbutin", "background_review"),
            ("Correction to β-arbutin detection", "excluded_document"),
            ("Alpha-arbutin in standards", "out_of_scope"),
            ("New betaarbutinase system", "out_of_scope"),
            ("Panthenol review", "out_of_scope"),
        ):
            with self.subTest(title=title):
                row = Record(title=title)
                classify_and_score(row, topic)
                self.assertEqual(row.relevance_status, status)
                self.assertNotIn("代谢工程", row.category)
                self.assertNotIn("泛酸", str(row.screening_reasons))

    def test_keyword_plan_has_one_route_per_term_and_provider_and_replays(self):
        terms = ["salicylic acid", "2-hydroxybenzoic acid"]
        plan = discovery.build_plan(keyword_topic(terms), [], [], discovery.Budgets(),
                                    sources=["europepmc", "crossref"])
        fake = FakeClient(lambda url: crossref_page() if "crossref.org" in url else page())
        out = self.root / "discovery"
        with network_blocked():
            first = discovery.execute(plan, out, online=True, client=fake)
            second = discovery.execute(plan, self.root / "replayed", replay_dir=out)
        self.assertEqual(first["coverage"], second["coverage"])
        self.assertEqual(len(fake.urls), 4)
        self.assertCountEqual([parse_qs(urlsplit(url).query)["query"][0] for url in fake.urls],
                              terms + [f'TITLE_ABS:"{term}"' for term in terms])
        self.assertTrue(all(row["route"]["route_class"] == "user_keyword" for row in first["coverage"]))
        self.assertEqual(first["counts"]["requests"], 4)
        self.assertFalse(first["exhaustive_recall"])

    def test_prefixes_do_not_bridge_fields_and_cards_use_the_same_matching_rules(self):
        topic = keyword_topic(["D-panthenol"])
        for title, abstract, hit in (
            ("Optical series D", "Panthenol is mentioned in the next field.", False),
            ("DL-panthenol", "The sample was labelled L-panthenol only.", False),
            ("Standards", "A reference material labelled D‑panthenol was used.", True),
            ("Standards", "A reference material labelled d panthenol was used.", True),
        ):
            with self.subTest(title=title, abstract=abstract):
                row = Record(title=title, abstract=abstract)
                classify_and_score(row, topic)
                build_evidence_cards(row, topic)
                self.assertEqual(row.relevance_status, "manual_review" if hit else "out_of_scope")
                self.assertEqual(row.evidence[0]["target_mentions"], ["d-panthenol"] if hit else [])

    def test_keyword_edges_allow_han_prose_but_reject_longer_latin_tokens(self):
        for term, positive, negative in (
            ("D-panthenol", "测定D-panthenol含量", "测定DL-panthenol含量"),
            ("β-arbutin", "比较β‑arbutin的读数", "比较testβ-arbutin的读数"),
            ("D-泛醇", "记录D-泛醇样品", "记录XD-泛醇样品"),
            ("C++", "使用C++编程", "使用ABC++编程"),
            ("Salicylic acid", "测定salicylic acid含量", "测定acetylsalicylic acid含量"),
            ("2-hydroxybenzoic acid", "测定2-Hydroxybenzoic acid浓度", "测定12-hydroxybenzoic acid浓度"),
        ):
            with self.subTest(term=term):
                self.assertEqual(keyword_hits([term], positive), [term])
                self.assertEqual(keyword_hits([term], negative), [])
        self.assertEqual(keyword_hits(["熊果苷"], "论文中包含熊果苷的分析"), ["熊果苷"])

    def test_keyword_screening_shows_which_field_matched_after_identity_checks(self):
        topic = keyword_topic(["optical fiber", "waveguide"])
        row = Record(title="An optical-fiber study", abstract="We measured the waveguide.",
                     verified_abstract="The optical fiber was independently tested.")
        classify_and_score(row, topic)
        self.assertIn("题名命中：optical fiber", row.screening_reasons)
        self.assertIn("摘要命中：waveguide", row.screening_reasons)
        row.identity_status = "verified"
        classify_and_score(row, topic)
        self.assertIn("核验摘要命中：optical fiber", row.screening_reasons)
        self.assertFalse(any("waveguide" in reason for reason in row.screening_reasons))
        self.assertEqual(row.relevance_score, 5)

    def test_non_biological_keyword_exports_use_neutral_labels_even_with_no_hits(self):
        from openpyxl import load_workbook
        src = self.root / "input.json"
        src.write_text(json.dumps([{"title": "Optical fiber measurement",
                                    "abstract": "We measured a signal in an optical fiber."}]), encoding="utf-8")
        for index, term in enumerate(("optical fiber", "waveguide")):
            dest = self.root / f"screen-{index}"
            with self.subTest(term=term), network_blocked():
                self.assertEqual(cli.main(["--from-json", str(src), "--keyword", term,
                                           "--out-dir", str(dest), "--skip-pdf-extraction"]), 0)
                with (dest / "literature_candidates.csv").open(encoding="utf-8-sig", newline="") as stream:
                    header, *rows = csv.reader(stream)
                self.assertTrue({"检索主题", "数值核对状态", "证据核对提示"}.issubset(header))
                self.assertEqual(len(rows), 1 - index)
                workbook = load_workbook(dest / "literature_candidates.xlsx", read_only=True)
                try:
                    self.assertEqual(list(next(workbook.active.values)), header)
                finally:
                    workbook.close()
                for name in ("results_digest.md", "literature_candidates.csv", "evidence_cards.json"):
                    self.assertNotRegex((dest / name).read_text(encoding="utf-8"), "培养条件|产量|敲除|增产")
                self.assertFalse((dest / "query_coverage.csv").exists())

    def test_technical_correction_title_is_retained_for_inspection_but_cannot_auto_clear(self):
        topic = keyword_topic(["optical fiber"])
        for title in ("Error correction in optical fiber sensors", "Phase correction for optical fiber imaging",
                      "Correction factors for optical fiber measurements",
                      "Correction f actors for optical fiber measurements",
                      "Cor rection algorithm for optical fiber imaging"):
            row = Record(title, identity_status="verified",
                         verified_abstract="The optical fiber measurements appear in the recorded table.")
            classify_and_score(row, topic)
            self.assertTrue(passes_final_scope(row))
            self.assertEqual(row.relevance_status, "document_type_check")
            build_evidence_cards(row, topic)
            self.assertFalse(row.evidence[0]["eligible"])
            payload = review_template([row], topic)
            payload["decisions"][0].update(decision="include", reviewer="reader", reason="Read abstract")
            self.assertEqual(apply_review_decisions([row], topic, payload=payload), [])
            self.assertEqual(row.review_status, "blocked_document_type")
        # If the authoritative abstract loses the only term, a manual rescue
        # must not turn the same title into an unguarded article.
        row = Record("Error correction", abstract="Optical fiber sensors", identity_status="verified")
        classify_and_score(row, topic)
        self.assertEqual(row.relevance_status, "excluded_document")

    def test_explicit_notice_titles_and_types_cannot_be_independent_articles(self):
        topic = keyword_topic(["fiber"])
        for prefix, types in (
            ("RETRACTED:", []), ("Statement of Retraction:", []),
            ("Expression of Concern:", []), ("Notice of withdrawal:", []),
            ("Author Correction:", []), ("Publisher Correction to", []),
            ("Correction to", []), ("[Correction]", []),
            ("", ["Published Erratum"]), ("", ["Retraction of Publication"]),
            ("", ["Retracted Publication"]), ("", ["Expression of Concern"]),
        ):
            with self.subTest(prefix=prefix, types=types):
                row = Record(f"{prefix} Fiber sensors", publication_types=types)
                classify_and_score(row, topic)
                self.assertEqual(row.relevance_status, "excluded_document")
                self.assertFalse(passes_final_scope(row))

    def test_journal_errata_without_a_colon_do_not_become_article_titles(self):
        from litsearch.access_checks import eligible
        from litsearch.core import title_notice

        for title in ('Corrigendum to "Graph methods" [Methods 2, 2025]', "Erratum for Graph methods",
                      "Publisher’s Corrigendum to Graph methods", "Author erratum regarding Graph methods",
                      "Corri gendum to Graph methods", "Erratum in: Graph methods",
                      "Graph methods [Corrigendum]", "Corrigenda to Graph methods"):
            with self.subTest(title=title):
                self.assertEqual(title_notice(title), "notice")
                self.assertFalse(eligible(Record(title, doi="10.5555/graph")))
        for title in ("Detection of errata in graph research", "Corrigendum frequency by year",
                      "Error correction for graph methods", "Retraction of a mechanical probe"):
            self.assertEqual(title_notice(title), "")

    def test_retraction_statement_stays_an_editorial_label_after_export(self):
        from litsearch.core import title_notice

        for title in ("Statement of Retraction: Fiber sensors", "State ment of Retraction：Fiber sensors",
                      "Retraction Statement — Fiber sensors", "Statement of Withdrawal: Fiber sensors"):
            with self.subTest(title=title):
                self.assertEqual(title_notice(title), "notice")
        for title in ("Statement of retraction rates for fiber studies", "Retraction statement analysis",
                      "A statement of withdrawal criteria", "Correction factor for fiber sensors"):
            self.assertEqual(title_notice(title), "")

    def test_explicit_editorial_markers_block_approval_without_dropping_technical_terms(self):
        from litsearch.core import has_retraction_label

        topic = keyword_topic(["光纤", "fiber"])
        labels = ("【已撤稿】光纤传感", "光纤传感（已撤回）", "撤稿：光纤测量", "Optical fiber [Withdrawn]",
                  "撤稿 - 光纤测量", "〈已撤回〉光纤传感", "WITHDRAWN — Fiber sensors",
                  "R E T R A C T E D: Fiber sensors", "With\u200bdrawn publication: Fiber sensors",
                  "Article retracted: Fiber sensors", "This paper has been withdrawn: Fiber sensors",
                  "撤稿文章：光纤测量", "撤回论文：光纤传感", "Fiber sensors [Withdrawn publication]",
                  "R ETRA CTED: Fiber sensors", "【已 撤 稿】光纤测量", "RE-\nTRACTED: Fiber study")
        notices = ("撤稿声明：《光纤传感》", "关于《光纤传感》的更正声明", "勘误：光纤传感",
                   "光纤读数【勘误】", "作者更正：光纤传感", "《光纤测量》撤稿公告", "撤回《光纤传感》的声明",
                   "《光纤读数》勘誤", "撤稿声明—光纤传感", "编者更正：光纤测量",
                   "Editor's note of concern: Fiber sensors", "Publisher’s Correction: Fiber readings",
                   "Notice of correction: Fiber sensors", "C O R R E C T I O N: Fiber measurements",
                   "Corr igendum: Fiber sensors", "撤 稿 声 明：光纤传感", "Correction factors for fiber [Correction]")
        articles = ("光纤相位误差更正算法", "光纤论文撤稿现象研究", "基于光纤的撤回动作监测",
                    "关于光纤传感论文中撤稿声明的讨论", "Load on the withdrawn optical fiber",
                    "Withdrawn-fiber surface measurements", "Withdrawn publication patterns in fiber research",
                    "Article retracted counts in optical fiber reviews", "撤稿文章数量与光纤文献研究")
        for title in labels + notices + articles:
            with self.subTest(title=title):
                row = Record(title, doi="10.1234/optics-example", identity_status="verified",
                             verified_abstract="The optical fiber measurements appear in the table.")
                classify_and_score(row, topic)
                self.assertIs(has_retraction_label(row), title in labels)
                self.assertIs(passes_final_scope(row), title in articles)
                build_evidence_cards(row, topic)
                self.assertIs(row.evidence[0]["eligible"], title in articles)
                payload = review_template([row], topic)
                payload["decisions"][0].update(
                    decision="include", reviewer="Test reviewer", reason="Synthetic fixture",
                    claims=[{"kind": "qualitative", "text": "The item discusses optical fiber.",
                             "evidence_ids": [row.evidence[0]["id"]]}])
                ready = apply_review_decisions([row], topic, payload=payload)
                self.assertIs(bool(ready), title in articles)
                if title not in articles:
                    self.assertEqual(row.review_status, "blocked_document_type")

    def test_notice_marker_survives_same_identifier_merge_in_either_order(self):
        from litsearch.core import norm_title, title_key

        for marked, plain in (("Fiber loss [Withdrawn]", "Fiber loss withdrawn"),
                              ("Withdrawn publication: Fiber study", "Withdrawn publication Fiber study"),
                              ("Article withdrawn: Fiber sensors", "Article withdrawn Fiber sensors"),
                              ("撤稿文章：光纤测量", "撤稿文章 光纤测量"),
                              ("更正：光纤传感", "更正 光纤传感")):
            self.assertEqual(title_key(marked), title_key(plain))
            rows = [Record(marked, doi="10.1234/optics-example"),
                    Record(plain, doi="10.1234/optics-example", year="2024", abstract="Fiber data")]
            for series in (rows, rows[::-1]):
                merged, = merge_records(series, keyword_topic(["fiber", "光纤"]))
                self.assertEqual(merged.title, norm_title(marked))
                self.assertEqual(merged.relevance_status, "excluded_document")
                self.assertEqual(rows[1].title, plain)

    def test_keyword_coverage_counts_visible_matches_without_removing_broader_candidates(self):
        plan = discovery.build_plan(keyword_topic(["D-panthenol"]), [], [], discovery.Budgets(),
                                    sources=["europepmc", "crossref"])

        def handler(url):
            if "crossref.org" in url:
                return crossref_page([crossref_article("1", "DL-panthenol"),
                                      {**crossref_article("2", "<i>D</i>-panthenol"),
                                       "abstract": "Testing D‑panthenol."}])
            return page(rows=[article("1", "Panthenol"),
                              article("2", "Optical series D", abstractText="Panthenol in standards."),
                              article("3", "Standards", abstractText="The D‑panthenol test.")])

        out = self.root / "coverage"
        report = discovery.execute(plan, out, online=True, client=FakeClient(handler))
        self.assertEqual(report["counts"]["observations"], 5)
        rows = {row["route"]["provider"]: row["term_matches"] for row in report["coverage"]}
        self.assertEqual(rows["crossref"], {"term": "d-panthenol", "checked": 2, "title": 1,
                                            "abstract": 1, "either": 1, "missing_abstract": 1})
        self.assertEqual(rows["europepmc"], {"term": "d-panthenol", "checked": 3, "title": 0,
                                             "abstract": 1, "either": 1, "missing_abstract": 1})
        self.assertEqual(discovery.execute(plan, self.root / "coverage-replay", replay_dir=out), report)

    def test_coverage_only_counts_consumed_rows_and_distinguishes_unattempted(self):
        plan = discovery.build_plan(keyword_topic(["sensor", "camera"]), [], [], discovery.Budgets(records=1))
        report = discovery.execute(plan, self.root / "budget", online=True, client=FakeClient(
            lambda _: page(rows=[article("1", "camera"), article("2", "sensor")],
                           count=2)))
        first, second = report["coverage"]
        self.assertEqual(first["returned"], 2)
        self.assertEqual(first["term_matches"]["checked"], 1)
        self.assertEqual(first["term_matches"]["either"], 0)
        self.assertEqual(second["term_matches"]["checked"], 0)
        self.assertEqual(report["status"], "partial")

    def test_legacy_keyword_replay_keeps_the_original_cursor_pagination(self):
        plan = discovery.build_plan(keyword_topic(["camera"]), [], [], discovery.Budgets(page_size=1),
                                    sources=["crossref"])
        src = self.root / "legacy"
        discovery.execute(plan, src, online=True, client=FakeClient(lambda url: crossref_page(
            [crossref_article(parse_qs(urlsplit(url).query)["offset"][0], "Camera")], count=2)))
        index = json.loads((src / "responses.json").read_bytes())
        for row, cursor in zip(index, ("%2A", "next"), strict=True):
            row["url"] = row["url"].split("&offset=")[0] + "&cursor=" + cursor
        (src / "responses.json").write_text(json.dumps(index), encoding="utf-8")
        with network_blocked():
            replayed = discovery.execute(plan, self.root / "legacy-replay", replay_dir=src)
        self.assertEqual(replayed["status"], "bounded_retrieval_finished")
        self.assertEqual(replayed["counts"]["candidates"], 2)

    def test_offline_keyword_cli_and_tampered_plan(self):
        out = self.root / "plan"
        with network_blocked():
            self.assertEqual(discovery.main(["--keyword", "optical sensor", "--keyword", "sensor array",
                                             "--out-dir", str(out)]), 0)
        plan = json.loads((out / "plan.json").read_bytes())
        self.assertEqual(plan["sources"], ["europepmc"])
        self.assertEqual(plan["queries"], ['TITLE_ABS:"optical sensor"', 'TITLE_ABS:"sensor array"'])
        plan["topic"]["terms"][0] = "wrong topic"
        with self.assertRaises(ValueError):
            discovery.validate_plan(plan)

    def test_multiple_keyword_pages_use_ranked_offsets_and_reject_repeated_works(self):
        plan = discovery.build_plan(keyword_topic(["optical sensor"]), [], [], discovery.Budgets(page_size=2),
                                    sources=["crossref"])
        for outcome in ("ok", "repeated", "wrong_offset", "wrong_total"):
            def handler(url):
                params = parse_qs(urlsplit(url).query)
                self.assertEqual(params["sort"], ["score"])
                self.assertEqual(params["order"], ["desc"])
                self.assertNotIn("cursor", params)
                start = int(params["offset"][0])
                ids = ["1", "2"] if start == 0 else ["2" if outcome == "repeated" else "3", "4"]
                data = crossref_page([crossref_article(i) for i in ids], count=4, query="optical sensor")
                data["message"].pop("next-cursor")
                data["message"]["query"]["start-index"] = start
                if start and outcome == "wrong_offset":
                    data["message"]["query"]["start-index"] = 0
                if start and outcome == "wrong_total":
                    data["message"]["total-results"] = 5
                return data

            with self.subTest(outcome=outcome):
                client = FakeClient(handler)
                out = self.root / outcome
                report = discovery.execute(plan, out, online=True, client=client)
                self.assertEqual([parse_qs(urlsplit(url).query)["offset"] for url in client.urls], [["0"], ["2"]])
                self.assertEqual(report["counts"]["candidates"], 4 if outcome == "ok" else 2)
                self.assertEqual(report["status"], "bounded_retrieval_finished" if outcome == "ok" else "partial")
                self.assertEqual(discovery.execute(plan, self.root / (outcome + "-replay"), replay_dir=out), report)

    def test_crossref_journal_filter_is_opt_in_bound_to_the_plan_and_checked_each_page(self):
        topic = keyword_topic(["optical sensor"])
        with self.assertRaises(ValueError):
            discovery.build_plan(topic, [], [], discovery.Budgets(), crossref_journal_only=True)
        plan = discovery.build_plan(topic, [], [], discovery.Budgets(page_size=1),
                                    sources=["crossref"], crossref_journal_only=True)
        self.assertEqual(discovery.validate_plan(plan)["crossref_filter"], "type:journal-article")
        with self.assertRaises(ValueError):
            discovery.validate_plan(dict(plan, crossref_filter="type:component"))

        def handler(url):
            params = parse_qs(urlsplit(url).query)
            self.assertEqual(params["filter"], ["type:journal-article"])
            i = params["offset"][0]
            return crossref_page([{**crossref_article(i), "type": "journal-article" if i == "0" else "standard"}],
                                 count=2)

        folder = self.root / "filtered"
        report = discovery.execute(plan, folder, online=True, client=FakeClient(handler))
        self.assertEqual(report["status"], "partial")
        self.assertEqual(report["counts"]["candidates"], 1)
        self.assertEqual(report["counts"]["requests"], 2)
        self.assertEqual(report["coverage"][0]["crossref_types"], {"journal-article": 1})
        self.assertEqual(discovery.execute(plan, self.root / "filtered-replay", replay_dir=folder), report)

    def test_titleless_component_cannot_discard_a_whole_page_or_become_an_article(self):
        plan = discovery.build_plan(keyword_topic(["optical sensor"]), [], [], discovery.Budgets(),
                                    sources=["crossref"])
        rows = [
            {**crossref_article("paper", "Optical sensor"), "type": "journal-article"},
            {"DOI": "10.1234/fig", "type": "component", "description": "Optical sensor figure"},
            {**crossref_article("table", "Optical sensor table"), "type": "component",
             "issued": {"date-parts": [[None]]}},
            {**crossref_article("book", "Optical sensor book"), "type": "book-chapter",
             "issued": {"date-parts": [[None]]}},
        ]
        folder = self.root / "components"
        fake = FakeClient(lambda _: crossref_page(rows))
        report = discovery.execute(plan, folder, online=True, client=fake)
        self.assertNotIn("filter", parse_qs(urlsplit(fake.urls[0]).query))
        self.assertEqual(report["counts"]["observations"], 4)
        self.assertEqual(report["counts"]["unresolved"], 1)
        self.assertEqual(report["unresolved_references"][0]["payload"], rows[1])
        self.assertEqual(report["coverage"][0]["crossref_types"],
                         {"component": 2, "journal-article": 1, "book-chapter": 1})
        self.assertEqual(report["coverage"][0]["term_matches"]["either"], 3)
        topic, records, provenance = load_discovery_run(folder)
        self.assertEqual(len(records), 3)
        for rec in records:
            classify_and_score(rec, topic)
        self.assertEqual([r.title for r in records if r.relevance_status == "excluded_document"],
                         ["Optical sensor table"])
        self.assertEqual([r.year for r in records], ["", "", ""])
        self.assertEqual(provenance["original_unresolved_references"][0]["payload"], rows[1])
        self.assertEqual(discovery.execute(plan, self.root / "component-replay", replay_dir=folder), report)

    def test_blank_patent_title_is_accounted_for_without_discarding_the_page(self):
        import csv
        from litsearch.review_queue import write_import_issues

        plan = discovery.build_plan(keyword_topic(["sensor"]), [], [], discovery.Budgets(page_size=2))
        patent = {"source": "PAT", "id": "XX1234", "title": " ", "pubTypeList": {"pubType": ["Patent"]},
                  "abstractText": "Sensor measurement"}
        first = page(rows=[article("1", "Sensor measurements"), patent], count=3)
        last = page(rows=[article("2", "Another sensor")], count=3)
        fake = FakeClient(lambda url: last if "cursorMark=next" in url else first)
        folder = self.root / "patent"
        report = discovery.execute(plan, folder, online=True, client=fake)
        self.assertEqual(report["status"], "bounded_retrieval_finished")
        self.assertEqual(report["coverage"][0]["pages_validated"], 2)
        self.assertEqual(report["coverage"][0]["term_matches"]["checked"], 3)
        self.assertEqual(report["counts"]["observations"], 3)
        self.assertEqual(report["counts"]["unresolved"], 1)
        missing, = report["unresolved_references"]
        self.assertEqual(missing["payload"], patent)
        self.assertEqual(missing["reason"], "europepmc_patent_without_title")
        _, records, provenance = load_discovery_run(folder)
        self.assertEqual([r.pmid for r in records], ["1", "2"])
        issues = write_import_issues(self.root, provenance)
        with (self.root / issues["file"]).open(encoding="utf-8-sig", newline="") as f:
            row, = csv.DictReader(f)
        self.assertEqual(row["问题"], "无题名专利")
        self.assertIn("XX1234", row["下一步"])
        self.assertEqual((row["题名"], row["PMID"], row["DOI"]), ("", "", ""))
        self.assertEqual(discovery.execute(plan, self.root / "patent-replay", replay_dir=folder), report)

    def test_patent_exception_cannot_accept_broken_pages_or_hide_article_markers(self):
        plan = discovery.build_plan(keyword_topic(["sensor"]), [], [], discovery.Budgets())
        patent = {"source": "PAT", "id": "XX1234", "title": " ", "pubTypeList": {"pubType": ["Patent"]}}
        variants = ({"source": "MED", "id": "123"}, {"source": "PPR"}, {"source": "pat"},
                    {"title": {}}, {"title": None}, {"id": ""}, {"status": "failed"},
                    {"doi": "10.1234/one"}, {"DOI": "bad"}, {"pmid": "123"}, {"pmcid": "PMC123"},
                    {"commentCorrectionList": {}}, {"pubTypeList": {"pubType": ["Journal Article"]}},
                    {"pubTypeList": {"pubType": ["Patent", "Retracted Publication"]}})
        for pos, change in enumerate(variants):
            with self.subTest(change=change):
                rows = [article("1"), {**patent, **change}]
                report = discovery.execute(plan, self.root / f"bad-patent-{pos}", online=True,
                                           client=FakeClient(lambda _: page(rows=rows)))
                self.assertEqual(report["status"], "partial")
                self.assertEqual(report["counts"]["observations"], 0)
                self.assertTrue(report["errors"])

    def test_missing_article_title_or_invalid_type_is_still_an_error(self):
        plan = discovery.build_plan(keyword_topic(["optical sensor"]), [], [], discovery.Budgets(),
                                    sources=["crossref"])
        for index, item in enumerate(({"DOI": "10.1234/z", "type": "journal-article"},
                                      {"DOI": "?", "type": "component"},
                                      {**crossref_article("a"), "type": ["component"]})):
            with self.subTest(item=item):
                report = discovery.execute(plan, self.root / f"rejected-{index}", online=True,
                                           client=FakeClient(lambda _: crossref_page([item])))
                self.assertEqual(report["status"], "partial")
                self.assertFalse(report["counts"]["candidates"])

    def test_unknown_publication_year_does_not_allow_malformed_dates(self):
        plan = discovery.build_plan(keyword_topic(["optical sensor"]), [], [], discovery.Budgets(),
                                    sources=["crossref"])
        rows = [{**crossref_article(str(index)), "issued": {"date-parts": parts}}
                for index, parts in enumerate(([[None]], [[None, 12]], [["2026"]], [[True]], [[0]]))]
        folder = self.root / "dates"
        discovery.execute(plan, folder, online=True, client=FakeClient(lambda _: crossref_page(rows)))
        _, records, provenance = load_discovery_run(folder)
        self.assertEqual([(r.doi, r.year) for r in records], [("10.1234/0", "")])
        self.assertEqual(provenance["counts"]["unresolved_observations"], 4)

    def test_same_topic_different_budget_does_not_match_discovery(self):
        src = self.root / "source"
        topic = keyword_topic(["optical sensor"])
        plan = discovery.build_plan(topic, [], [], discovery.Budgets())
        discovery.execute(plan, src, online=True, client=FakeClient())
        changed = discovery.build_plan(topic, [], [], discovery.Budgets(records=45))
        (src / "plan.json").write_text(json.dumps(changed), encoding="utf-8")
        with self.assertRaises(SystemExit) as refused:
            cli.main(["--from-discovery", str(src), "--out-dir", str(self.root / "mixed")])
        self.assertEqual(refused.exception.code, 2)
        self.assertFalse((self.root / "mixed").exists())

    def test_keyword_runs_require_a_plan_digest(self):
        src = self.root / "without-digest"
        plan = discovery.build_plan(keyword_topic(["optical sensor"]), [], [], discovery.Budgets())
        report = discovery.execute(plan, src, online=True, client=FakeClient())
        report.pop("plan_sha256")
        (src / "discovery.json").write_text(json.dumps(report), encoding="utf-8")
        with self.assertRaises(SystemExit) as refused:
            cli.main(["--from-discovery", str(src), "--out-dir", str(self.root / "bad-digest")])
        self.assertEqual(refused.exception.code, 2)

    def test_import_discovery_without_retyping_terms_or_inheriting_approval(self):
        def handler(url):
            if "crossref.org" in url:
                return crossref_page([crossref_article("optical", "Optical sensor calibration")])
            return page(rows=[article("124", "Optical sensor calibration", doi="10.1234/optical",
                                      abstractText="A repeatable synthetic observation for calibration.",
                                      identity_status="verified", review_status="approved")])

        plan = discovery.build_plan(keyword_topic(["optical sensor"]), [], [], discovery.Budgets(),
                                    sources=["europepmc", "crossref"])
        src, dest = self.root / "original", self.root / "review"
        with network_blocked(), patch("litsearch.cli.HttpClient", side_effect=AssertionError("unexpected network")):
            discovery.execute(plan, src, online=True, client=FakeClient(handler))
            self.assertEqual(cli.main(["--from-discovery", str(src), "--out-dir", str(dest),
                                       "--cache-dir", str(self.root / "cache"), "--skip-pdf-extraction"]), 0)
        manifest = json.loads((dest / "run_manifest.json").read_bytes())
        self.assertEqual(manifest["topic_hash"], plan["topic_fingerprint"])
        self.assertEqual(manifest["counts"]["raw"], 2)
        self.assertEqual(manifest["counts"]["deduplicated"], 1)
        self.assertEqual(manifest["counts"]["retained"], 1)
        self.assertEqual(json.loads((dest / "review_ready.json").read_bytes()), [])
        rows = json.loads((dest / "literature_records.json").read_bytes())
        self.assertEqual(rows[0]["review_status"], "pending")
        self.assertFalse(any(c["eligible"] for c in rows[0]["evidence"]))
        provenance = json.loads((dest / "discovery_provenance.json").read_bytes())
        self.assertEqual(provenance["source_sha256"], manifest["input"]["sha256"])
        self.assertEqual(len(provenance["observations"]), 2)
        self.assertTrue(all(item["source_id"] in rows[0]["source_ids"] for item in provenance["observations"]))
        self.assertEqual(manifest["query_coverage"]["rows"], 2)
        with (dest / "query_coverage.csv").open(encoding="utf-8-sig", newline="") as stream:
            routes = list(csv.DictReader(stream))
        self.assertEqual([r["来源"] for r in routes], ["Europe PMC", "Crossref"])
        self.assertEqual([r["保留候选"] for r in routes], ["1", "1"])
        self.assertEqual([r["仅此途径保留"] for r in routes], ["0", "0"])
        self.assertEqual([r["未附摘要"] for r in routes], ["0", "1"])

    def test_route_report_distinguishes_zero_failure_unusable_and_overlapping_hits(self):
        def handler(url):
            term = parse_qs(urlsplit(url).query)["query"][0]
            if "waveguide" in term:
                return OSError("network unavailable") if "crossref.org" in url else page()
            if "crossref.org" in url:
                return crossref_page([crossref_article("common", "Optical fiber measurements"),
                                      {"DOI": "10.1234/figure", "type": "component"},
                                      crossref_article("different", "Fiber materials overview")])
            return page(rows=[article("2", "Optical fiber measurements", doi="10.1234/common"),
                              article("3", "Optical fiber imaging", doi="10.1234/distinct")])

        plan = discovery.build_plan(keyword_topic(["optical fiber", "waveguide"]), [], [],
                                    discovery.Budgets(), sources=["europepmc", "crossref"])
        src, dest = self.root / "multi", self.root / "report"
        with network_blocked():
            discovery.execute(plan, src, online=True, client=FakeClient(handler))
            self.assertEqual(cli.main(["--from-discovery", str(src), "--out-dir", str(dest),
                                       "--skip-pdf-extraction"]), 0)
        with (dest / "query_coverage.csv").open(encoding="utf-8-sig", newline="") as stream:
            direct, ranked, zero, failed = list(csv.DictReader(stream))
        self.assertEqual((direct["保留候选"], direct["仅此途径保留"]), ("2", "1"))
        self.assertEqual((ranked["已检查条数"], ranked["题名或摘要含词"], ranked["可导入条数"],
                          ranked["去重后篇数"], ranked["保留候选"], ranked["仅此途径保留"]),
                         ("3", "1", "2", "2", "1", "0"))
        self.assertEqual((zero["状态"], failed["状态"]), ("返回零条", "查询失败"))
        self.assertNotEqual(zero["下一步建议"], failed["下一步建议"])
        self.assertIn("--retry-failed", failed["下一步建议"])
        overview = (dest / "review_overview.html").read_text(encoding="utf-8")
        self.assertIn('href="query_coverage.csv"', overview)
        self.assertIn('href="import_issues.csv"', overview)
        self.assertIn("本次检索不完整", overview)
        self.assertIn("查询失败", overview)
        self.assertIn("无题名组件", overview)
        self.assertEqual(json.loads((dest / "review_ready.json").read_bytes()), [])

    def test_recovery_advice_tracks_saved_content_partial_pages_and_missing_snapshots(self):
        def handler(url):
            if "waveguide" in url:
                return OSError("private details") if "crossref.org" in url else b"private details"
            if "crossref.org" in url:
                return crossref_page(count="invalid")
            if "cursorMark=next" in url:
                return dict(page(), error="private details")
            return page(rows=[article("52", "Optics and waves")], count=2)

        plan = discovery.build_plan(keyword_topic(["optics", "waveguide"]), [], [],
                                    discovery.Budgets(page_size=1), sources=["europepmc", "crossref"])
        src = self.root / "original"
        with network_blocked():
            discovery.execute(plan, src, online=True, client=FakeClient(handler))
            replay = self.root / "replay"
            discovery.execute(plan, replay, replay_dir=src)
            for folder, last in ((src, "retry_failed"), (replay, "check_snapshot")):
                dest = self.root / ("review-" + last)
                self.assertEqual(cli.main(["--from-discovery", str(folder), "--out-dir", str(dest),
                                           "--skip-pdf-extraction"]), 0)
                with (dest / "query_coverage.csv").open(encoding="utf-8-sig", newline="") as stream:
                    routes = list(csv.DictReader(stream))
                self.assertEqual((routes[0]["状态"], routes[0]["可导入条数"]), ("部分返回", "1"))
                for row in routes[:3]:
                    self.assertIn("重新检索", row["下一步建议"])
                    self.assertNotIn("--retry-failed", row["下一步建议"])
                self.assertIn("--retry-failed" if folder == src else "缺少", routes[3]["下一步建议"])
                info = json.loads((dest / "run_manifest.json").read_bytes())["query_coverage"]
                self.assertEqual(info["recovery"], {"new_search": 3, last: 1})
                doc = (dest / "review_overview.html").read_text(encoding="utf-8")
                self.assertIn("需要重新检索 3", doc)
                self.assertNotIn("private details", doc + str(routes))
                self.assertEqual(json.loads((dest / "review_ready.json").read_bytes()), [])

    def test_journal_groups_count_merged_candidates_once_and_keep_other_types(self):
        def handler(url):
            if "crossref.org" in url:
                return crossref_page([
                    dict(crossref_article("shared", "Optical sensor A"), type="journal-article"),
                    dict(crossref_article("book", "Optical sensor B"), type="book-chapter"),
                    dict(crossref_article("only", "Optical sensor C"), type="journal-article"),
                    dict(crossref_article("out", "Thermal design D"), type="journal-article"),
                ])
            return page(rows=[article("193", "Optical sensor A", doi="10.1234/shared",
                                      pubTypeList={"pubType": ["Journal Article"]})])

        plan = discovery.build_plan(keyword_topic(["optical sensor"]), [], [], discovery.Budgets(),
                                    sources=["europepmc", "crossref"])
        src, dest = self.root / "sources", self.root / "review"
        with network_blocked():
            discovery.execute(plan, src, online=True, client=FakeClient(handler))
            self.assertEqual(cli.main(["--from-discovery", str(src), "--out-dir", str(dest),
                                       "--skip-pdf-extraction"]), 0)
        manifest = json.loads((dest / "run_manifest.json").read_bytes())
        self.assertEqual(manifest["review_queue"]["retained_by_group"], {"journal": 2, "book": 1})
        with (dest / "query_coverage.csv").open(encoding="utf-8-sig", newline="") as stream:
            routes = list(csv.DictReader(stream))
        self.assertEqual([(r["期刊组候选"], r["仅此途径的期刊组候选"]) for r in routes], [("1", "0"), ("2", "1")])
        doc = (dest / "review_overview.html").read_text(encoding="utf-8")
        self.assertIn("期刊文章 2", doc)
        self.assertIn("图书或条目 1", doc)
        self.assertEqual(json.loads((dest / "review_ready.json").read_bytes()), [])

    def test_route_report_does_not_trust_corrupt_counts_or_guess_missing_routes(self):
        plan = discovery.build_plan(keyword_topic(["sample"]), [], [], discovery.Budgets())
        src = self.root / "discovery"
        with network_blocked():
            discovery.execute(plan, src, online=True, client=FakeClient(
                lambda _: page(rows=[article("33", "Study of a sample")])))
        path = src / "discovery.json"
        data = json.loads(path.read_bytes())
        row = data["coverage"][0]
        for index, bad in enumerate(([dict(row, term_matches=dict(row["term_matches"], either=0))],
                                     [dict(row, status=["zero_hit"])], [row, row], [{}], None)):
            with self.subTest(index=index), network_blocked():
                data["coverage"] = bad
                path.write_text(json.dumps(data), encoding="utf-8")
                dest = self.root / f"bad-{index}"
                self.assertEqual(cli.main(["--from-discovery", str(src), "--out-dir", str(dest),
                                           "--skip-pdf-extraction"]), 0)
                with (dest / "query_coverage.csv").open(encoding="utf-8-sig", newline="") as stream:
                    item, = csv.DictReader(stream)
                self.assertEqual(item["状态"], "覆盖信息待核")
                self.assertEqual(item["题名或摘要含词"], "1")
                self.assertEqual(item["可导入条数"], "1")

    def test_mixed_or_partial_discovery_is_never_silently_reported_complete(self):
        src, dest = self.root / "original", self.root / "review"
        plan = discovery.build_plan(keyword_topic(["optical sensor"]), [], [], discovery.Budgets(pages=1, page_size=1))
        with network_blocked():
            discovery.execute(plan, src, online=True, client=FakeClient(
                lambda _: page(rows=[article("2", "New optical sensor")], count=3)))
            self.assertEqual(cli.main(["--from-discovery", str(src), "--out-dir", str(dest),
                                       "--skip-pdf-extraction"]), 0)
            manifest = json.loads((dest / "run_manifest.json").read_bytes())
            with (dest / "query_coverage.csv").open(encoding="utf-8-sig", newline="") as stream:
                row, = csv.DictReader(stream)
            self.assertEqual(row["状态"], "预算截断")
            self.assertEqual(manifest["status"], "completed_with_warnings")
            self.assertEqual(manifest["counts"]["raw"], 1)
            other_plan = discovery.build_plan(keyword_topic(["unrelated"]), [], [], discovery.Budgets())
            (src / "plan.json").write_text(json.dumps(other_plan), encoding="utf-8")
            with self.assertRaises(SystemExit) as refused:
                cli.main(["--from-discovery", str(src), "--out-dir", str(self.root / "bad")])
            self.assertEqual(refused.exception.code, 2)
            self.assertFalse((self.root / "bad" / "review_ready.json").exists())
