"""Local checks of terms actually seen in discarded records, never automatic synonym decisions."""
from __future__ import annotations

import copy
import csv
import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

from litsearch import cli
from litsearch.core import classify_and_score, record_fingerprint
from litsearch.models import SOURCE_QUARANTINE, Record
from litsearch.topics import keyword_topic
from scripts.run_synthetic_demo import network_blocked


class KeywordGapTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def read(self, out):
        with (out / "keyword_gaps.csv").open(encoding="utf-8-sig", newline="") as stream:
            return list(csv.DictReader(stream))

    def screen(self, rows, terms):
        from litsearch.keyword_gaps import write_keyword_gaps

        topic = keyword_topic(terms)
        for row in rows:
            classify_and_score(row, topic)
        original = copy.deepcopy(rows)
        with network_blocked():
            stats = write_keyword_gaps(self.root, topic, rows)
        self.assertEqual(rows, original)
        return stats, self.read(self.root)

    def test_offline_variants_are_visible_but_do_not_change_candidates_or_approval(self):
        out, src = self.root / "screen", self.root / "input.json"
        src.write_text(json.dumps([{"title": title} for title in (
            "New photonic crystal fiber", "Photonic crystal fibers",
            "Survey of photonic crystal fibres", "Optical fibres inside crystals",
            "Photonic crystal cavities", "Retraction of photonic crystal fibres")]), encoding="utf8")
        with network_blocked(), redirect_stdout(io.StringIO()):
            self.assertEqual(cli.main(["--from-json", str(src), "--keyword", "photonic crystal fiber",
                                       "--cache-dir", str(self.root / "cache"), "--out-dir", str(out),
                                       "--skip-pdf-extraction"]), 0)
        manifest = json.loads((out / "run_manifest.json").read_bytes())
        self.assertEqual(manifest["counts"]["retained"], 1)
        self.assertEqual(manifest["counts"]["review_ready"], 0)
        self.assertEqual(manifest["keyword_gaps"]["records"], 2)
        self.assertEqual(manifest["keyword_gaps"]["by_kind"], {"spelling": 2})
        self.assertEqual({r["观察到的写法"] for r in self.read(out)},
                         {"photonic crystal fibers", "photonic crystal fibres"})
        page = (out / "review_overview.html").read_text("utf8")
        self.assertIn('href="keyword_gaps.csv"', page)
        self.assertNotIn("Survey of photonic", page)

    def test_per_term_totals_count_candidates_once_and_include_zeroes(self):
        src = self.root / "batch.nbib"
        src.write_text("PMID- 1\nTI  - Optical sensor.\nAB  - Optical sensor. Optical sensor.\n\n"
                       "PMID- 2\nTI  - Optical sensor.\nAB  - Fiber. PRIVATE_ABSTRACT\n\n"
                       "PMID- 3\nTI  - Test of fiber.\nOT  - Tag only\n\n"
                       "PMID- 4\nTI  - Other.\nOT  - Tag only\n\n"
                       "PMID- 5\nTI  - Retraction of optical sensor.\nPT  - Retraction of Publication\n",
                       encoding="utf8")
        terms = ["optical sensor", "fiber", "tag only"]
        results = []
        for index, words in enumerate((terms, list(reversed(terms)))):
            out = self.root / str(index)
            with network_blocked(), redirect_stdout(io.StringIO()):
                self.assertEqual(cli.main([
                    "--from-library", str(src), "--library-keyword-hints", "--skip-pdf-extraction",
                    "--out-dir", str(out), "--cache-dir", str(self.root / "cache"),
                    *(f"--keyword={word}" for word in words)]), 0)
            manifest = json.loads((out / "run_manifest.json").read_bytes())
            self.assertEqual((manifest["counts"]["retained"], manifest["counts"]["review_ready"]), (3, 0))
            info = manifest["keyword_counts"]
            self.assertEqual((info["single"], info["multiple"], info["unmatched"], info["without_abstract"]),
                             (2, 1, 0, 1))
            title_only = manifest["keyword_gaps"]["title_only"]
            self.assertEqual(title_only, {"file": "keyword_title_only.csv", "records": 1})
            with (out / title_only["file"]).open(encoding="utf-8-sig", newline="") as stream:
                self.assertEqual([r["PMID"] for r in csv.DictReader(stream)], ["4"])
            self.assertEqual([r["term"] for r in info["by_term"]], words)
            with (out / info["file"]).open(encoding="utf-8-sig", newline="") as stream:
                totals = {r["检索词"]: tuple(int(r[f]) for f in ("命中候选", "只命中此词", "也命中其他词",
                                                              "题名命中", "摘要命中")) for r in csv.DictReader(stream)}
            self.assertEqual(totals, {"optical sensor": (2, 1, 1, 2, 1), "fiber": (2, 1, 1, 1, 1),
                                      "tag only": (0, 0, 0, 0, 0)})
            with (out / info["unique_file"]).open(encoding="utf-8-sig", newline="") as stream:
                unique = list(csv.DictReader(stream))
            self.assertEqual({r["PMID"]: r["只命中此词"] for r in unique}, {"1": "optical sensor", "3": "fiber"})
            page = (out / "review_overview.html").read_text("utf8")
            self.assertIn('href="keyword_counts.csv"', page)
            self.assertIn('href="keyword_unique.csv"', page)
            self.assertIn('href="keyword_title_only.csv"', page)
            self.assertNotIn("PRIVATE_ABSTRACT", page + str(info) + str(unique))
            self.assertNotIn("Test of fiber.", page)
            results.append(totals)
        self.assertEqual(results[0], results[1])

    def test_wider_names_are_counted_once_and_cannot_change_screening(self):
        from litsearch.keyword_gaps import keyword_reports
        from litsearch.review_overview import _keyword_totals

        topic = keyword_topic(["D-pantothenate", "pantothenate", "D-pantothenic acid",
                               "pantothenic acid", "beta-arbutin", "arbutin", "dexpanthenol"])
        records = [
            Record("Pantothenate and pantothenic acid", pmid="1", abstract="Pantothenate."),
            Record("L-pantothenate", pmid="2"),
            Record("D-pantothenate", pmid="3", abstract="Pantothenic acid"),
            Record("Dexpanthenol", pmid="4", abstract="Pantothenic acid"),
            Record("Inclusion without keywords", pmid="5"),
            Record("Measurements", pmid="6", identity_status="verified",
                   abstract="beta-arbutin", verified_abstract="Arbutin."),
            Record("Measurements", pmid="7", identity_status="verified",
                   abstract="arbutin", verified_abstract="beta-arbutin"),
            Record("=Arbutin", pmid="8", abstract="No abstract in the exported list."),
        ]
        original = copy.deepcopy(records)
        data = keyword_reports(self.root, topic, records, records)
        self.assertEqual(data["keyword_counts"]["broader_only"], 4)
        with (self.root / "keyword_scope.csv").open(encoding="utf-8-sig", newline="") as f:
            rows = {row["PMID"]: row for row in csv.DictReader(f)}
        self.assertEqual(set(rows), {"1", "2", "6", "8"})
        self.assertIn("d-pantothenate", rows["1"]["需核对的限定名称"])
        self.assertIn("d-pantothenic acid", rows["1"]["需核对的限定名称"])
        self.assertEqual(rows["1"]["命中位置"], "题名、摘要")
        self.assertIn("前缀", rows["2"]["命中情况"])
        self.assertEqual(rows["6"]["命中位置"], "核验摘要")
        self.assertEqual(rows["8"]["题名"], "'=Arbutin")
        self.assertNotIn("No abstract", str(rows))
        self.assertIn('href="keyword_scope.csv"', _keyword_totals(data))
        self.assertEqual(original, records)

    def test_scope_requires_both_user_supplied_names_and_respects_other_terms(self):
        from litsearch.keyword_gaps import keyword_reports
        from litsearch.review_overview import _keyword_totals

        for terms in (["arbutin"], ["β-arbutin", "beta-arbutin"], ["software", "software engineering"],
                      ["d-amino acid", "amino acid", "marker"]):
            with self.subTest(terms=terms):
                topic = keyword_topic(terms)
                rows = [Record("Arbutin and software engineering. Amino acid marker.")]
                data = keyword_reports(self.root, topic, rows, rows)
                self.assertFalse((self.root / "keyword_scope.csv").exists())
                self.assertNotIn("keyword_scope.csv", _keyword_totals(data))

    def test_totals_use_current_abstract_and_never_guess_terms_for_rescued_candidates(self):
        from litsearch.keyword_gaps import KeywordCounts, write_keyword_contexts

        topic = keyword_topic(["old", "new", "ic50"])
        records = [Record(title="Item", abstract="Old.", verified_abstract="New IC<sub>50</sub>.",
                          identity_status="verified"), Record(title="Manual inclusion", abstract="No hit")]
        original = copy.deepcopy(records)
        counts = KeywordCounts(topic)
        write_keyword_contexts(self.root, topic, records, counts=counts)
        result = counts.write(self.root)
        self.assertEqual(records, original)
        self.assertEqual((result["multiple"], result["unmatched"], result["single"]), (1, 1, 0))
        self.assertEqual([t["matched"] for t in result["by_term"]], [0, 1, 1])
        self.assertNotIn("unique_file", result)
        self.assertFalse((self.root / "keyword_unique.csv").exists())

    def test_title_only_queue_excludes_rescued_notices_and_prior_decisions(self):
        from litsearch.keyword_gaps import keyword_reports

        topic = keyword_topic(["sensor", "fibre"])
        records = [Record(title=f"Title {n}", pmid=str(n), relevance_status="out_of_scope")
                   for n in range(1, 8)]
        records[1].source_notices = [{"source": "pubmed", "type": "erratum in"}]
        records[2].review_status = "excluded"
        records[3].identity_status = "retracted"
        records[4].abstract = "Out of scope."
        records[5].identity_status = "verified"
        records[5].abstract = "Imported only."
        records[6].identity_status = "verified"
        records[6].verified_abstract = "Available."
        data = keyword_reports(self.root, topic, records, [records[0]])
        self.assertEqual(data["keyword_gaps"]["title_only"]["records"], 1)
        self.assertEqual(data["keyword_counts"]["unmatched"], 1)
        with (self.root / "keyword_title_only.csv").open(encoding="utf-8-sig", newline="") as f:
            self.assertEqual([r["PMID"] for r in csv.DictReader(f)], ["6"])

    def test_long_term_list_does_not_inject_markup_or_formulas(self):
        from litsearch.keyword_gaps import keyword_reports
        from litsearch.review_overview import _keyword_totals

        topic = keyword_topic(["=example", "<test>", *[f"term-{i}" for i in range(98)]])
        info = keyword_reports(self.root, topic, [], [])
        page = _keyword_totals(info)
        self.assertIn("展开全部 100 个检索词", page)
        self.assertIn("&lt;test&gt;", page)
        self.assertNotIn("<test>", page)
        self.assertNotIn("keyword_unique.csv", page)
        self.assertNotIn("keyword_title_only.csv", page)
        with (self.root / "keyword_counts.csv").open(encoding="utf-8-sig", newline="") as stream:
            rows = list(csv.DictReader(stream))
        self.assertEqual((len(rows), rows[0]["检索词"]), (100, "'=example"))

    def test_prefix_only_hits_are_visible_without_changing_the_candidate_or_approval(self):
        src, out = self.root / "linked.json", self.root / "checked"
        titles = ["5-Chloro-2-hydroxybenzoic acid", "Amino]-2-hydroxybenzoic acid",
                  "Study of 2-hydroxybenzoic acid", "Other – 2-hydroxybenzoic acid",
                  "4-methyl-2-hydroxybenzoic acid and salicylic acid",
                  "5-fluoro-2-hydroxybenzoic acid and 2-hydroxybenzoic acid"]
        src.write_text(json.dumps([{"title": title} for title in titles]), encoding="utf8")
        with network_blocked(), redirect_stdout(io.StringIO()):
            self.assertEqual(cli.main(["--from-json", str(src), "--keyword", "2-hydroxybenzoic acid",
                                       "--keyword", "salicylic acid", "--cache-dir", str(self.root / "cache"),
                                       "--out-dir", str(out), "--skip-pdf-extraction"]), 0)
        manifest = json.loads((out / "run_manifest.json").read_bytes())
        self.assertEqual(manifest["counts"]["retained"], len(titles))
        self.assertEqual(manifest["counts"]["review_ready"], 0)
        self.assertEqual(manifest["keyword_contexts"]["records"], 2)
        with (out / "keyword_contexts.csv").open(encoding="utf-8-sig", newline="") as f:
            report = list(csv.DictReader(f))
        self.assertEqual({r["题名"] for r in report}, set(titles[:2]))
        self.assertTrue(all(r["位置"] == "题名" and r["题名"] in r["命中片段"] for r in report))
        self.assertIn('href="keyword_contexts.csv"', (out / "review_overview.html").read_text("utf8"))

    def test_check_every_hit_in_both_screened_fields_and_keep_one_bounded_example(self):
        from litsearch.keyword_gaps import write_keyword_contexts

        topic = keyword_topic(["β-arbutin", "arbutin"])
        verified = Record(title="Observations", abstract="arbutin", identity_status="verified",
                          verified_abstract=("A" * 300 + "‑arbutin and β‑arbutin"))
        plain = Record(title="α-arbutin", abstract="The comparator was arbutin.")
        for row in (plain, verified):
            classify_and_score(row, topic)
        before = copy.deepcopy([plain, verified])
        self.assertEqual(write_keyword_contexts(self.root, topic, before)["records"], 0)
        self.assertFalse((self.root / "keyword_contexts.csv").exists())
        strict = keyword_topic(["arbutin"])
        self.assertEqual(write_keyword_contexts(self.root, strict, [plain, verified])["records"], 1)
        self.assertEqual([plain, verified], before)
        with (self.root / "keyword_contexts.csv").open(encoding="utf-8-sig", newline="") as f:
            row, = csv.DictReader(f)
        self.assertEqual(row["位置"], "核验摘要")
        self.assertLess(len(row["命中片段"]), 100)
        self.assertIn("arbutin", row["命中片段"])
        self.assertEqual(row["record_hash"], record_fingerprint(verified))

    def test_related_names_do_not_include_conflicting_prefixes_or_positional_isomers(self):
        rows = [Record(title=s) for s in (
            "D-panthenol", "DL-panthenol", "L-panthenol", "D/L panthenol",
            "L panthenol study", "Panthenol samples", "Alpha-arbutin", "α arbutin",
            "Review of arbutin", "beta arbutin", "3-hydroxybenzoic acid", "4-hydroxybenzoic acid",
            "Acetylsalicylic acid", "Recalled material", "Arbutinase assay",
        )]
        stats, found = self.screen(rows, ["D-panthenol", "β-arbutin", "2-hydroxybenzoic acid", "salicylic acid"])
        self.assertEqual(stats["records"], 3)
        self.assertEqual(stats["by_kind"], {"spelling": 1, "broader": 2})
        self.assertEqual({v["题名"] for v in found}, {"Panthenol samples", "Review of arbutin", "beta arbutin"})
        self.assertEqual(found[0]["观察到的写法"], "beta arbutin")
        self.assertTrue(all(r["分组"] == "缺少限定词" for r in found[1:]))

    def test_match_each_field_separately_and_respect_verified_text(self):
        r = Record(title="Design notes", identity_status="verified", abstract="photonic crystal fibres",
                   verified_abstract="This paragraph mentions photonic crystal fibers.")
        rows = [r, Record(title="Photonic crystal", abstract="fibres in the abstract"),
                Record(title="Photonic crystal", verified_abstract="Photonic crystal fibres",
                       identity_status="verified_updates_unknown")]
        stats, found = self.screen(rows, ["photonic crystal fiber"])
        self.assertEqual(stats["records"], 1)
        self.assertEqual(found[0]["位置"], "核验摘要")
        self.assertEqual(found[0]["record_hash"], record_fingerprint(r))
        self.assertEqual(found[0]["观察到的写法"], "photonic crystal fibers")
        self.assertNotIn("This paragraph", str(found))

    def test_already_excluded_conflicted_quarantined_and_retracted_rows_stay_out(self):
        rows = [Record(title=f"Optical sensors {i}", **kw) for i, kw in enumerate((
            {"review_status": "excluded_by_reviewer"}, {"review_status": "blocked_ambiguous_identity"},
            {"identity_status": "metadata_conflict"}, {"identity_status": "retracted"},
            {"identity_status": "publication_update"}, {"processing_warnings": [SOURCE_QUARANTINE]},
            {"source_notices": [{"source": "openalex", "type": "retraction flag"}]},
            {"publication_types": ["retracted publication"]}, {"publication_types": ["component"]}))]
        stats, found = self.screen(rows, ["optical sensor"])
        self.assertEqual(stats["records"], 0)
        self.assertEqual(found, [])

    def test_one_row_per_record_even_when_several_terms_or_fields_match(self):
        rows = [Record(title="=photonic crystal fibres", abstract="Compare photonic crystal fibers and fibres",
                       review_notes="Not for export")]
        stats, found = self.screen(rows, ["photonic crystal fiber", "photonic crystal fibre"])
        self.assertEqual(stats["records"], 1)
        self.assertEqual(len(found), 1)
        self.assertTrue(found[0]["题名"].startswith("'="))
        self.assertNotIn("Not for export", str(found))
        self.assertIn("题名", found[0]["位置"])
        self.assertIn("摘要", found[0]["位置"])
        self.assertIn("photonic crystal fibres", found[0]["观察到的写法"])
        self.assertIn("photonic crystal fibers", found[0]["观察到的写法"])

    def test_greek_symbols_han_compact_names_and_plural_noun_endings(self):
        rows = [Record(title=s) for s in (
            "研究β熊果苷", "研究α熊果苷", "研究熊果苷", "α 熊果苷", "β-熊果苷", "Dpanthenol",
            "A glass box", "Optical cavities", "Optical cavity-like", "Cavity wall",
        )]
        stats, found = self.screen(rows, ["β-熊果苷", "d-panthenol", "glass boxes", "optical cavity"])
        self.assertEqual(stats["by_kind"], {"spelling": 4, "broader": 1})
        self.assertEqual({r["题名"] for r in found}, {
            "研究β熊果苷", "研究熊果苷", "Dpanthenol", "A glass box", "Optical cavities",
        })

    def test_examples_are_generated_from_queries_and_only_count_each_paper_once(self):
        rows = [Record(title="Fiber | Crystal---Cavities", abstract="Fiber | crystal cavities."),
                Record(title="Fiber | crystal cavities")]
        stats, found = self.screen(rows, ["fiber | crystal cavity"])
        self.assertEqual(stats["spelling_examples"], ["fiber | crystal cavities"])
        self.assertEqual(len(found), 2)
        self.assertIn("crystal---cavities", found[0]["观察到的写法"])

    def test_compact_qualifiers_and_printed_dashes_are_review_hints_in_both_directions(self):
        for query, spellings in [
            ("β熊果苷", ["β-熊果苷", "beta熊果苷", "beta 熊果苷", "β−熊果苷"]),
            ("D泛醇", ["D-泛醇", "D 泛醇", "D‒泛醇", "D\u00ad泛醇"]),
            ("βarbutin", ["β-arbutin", "beta-arbutin", "betaarbutin"]),
            ("beta-arbutin", ["βarbutin", "β−arbutin", "beta‒arbutin"]),
            ("D-panthenol", ["D−panthenol", "D\u00adpanthenol"]),
        ]:
            with self.subTest(query=query):
                rows = [Record(title="研究" + s + "的样本") for s in spellings]
                stats, found = self.screen(rows, [query])
                self.assertEqual(stats["by_kind"], {"spelling": len(rows)})
                self.assertEqual({r["题名"] for r in found}, {r.title for r in rows})
                self.assertTrue(all(r.relevance_status == "out_of_scope" for r in rows))

    def test_other_qualifiers_are_never_suggested_as_bare_names(self):
        rows = [Record(title=s) for s in ("epsilon arbutin", "ε arbutin", "θ熊果苷", "η 熊果苷",
            "L−泛醇", "L泛醇", "DL-panthenol", "Xβarbutin", "alpha 熊果苷", "alpha熊果苷",
            "Panthenolase", "Panthenol biosample", "Analysis of arbutin")]
        _, found = self.screen(rows, ["β-arbutin", "β熊果苷", "D泛醇", "D-panthenol"])
        self.assertEqual({r["题名"] for r in found}, {"Panthenol biosample", "Analysis of arbutin"})
        # A Latin word starting with D or L does not establish a qualifier.
        self.assertEqual(self.screen([Record(title="iamond")], ["diamond"])[1], [])

    def test_no_hints_from_unrelated_text_and_no_assumption_of_complete_coverage(self):
        stats, found = self.screen(
            [Record(title="Nanowires"), Record(title="Not a word match")], ["x", "α", "信号", "micro"]
        )
        self.assertEqual(stats["records"], 0)
        self.assertEqual(stats["checked"], 2)
        self.assertEqual(stats["spelling_examples"], [])
        self.assertEqual(found, [])
