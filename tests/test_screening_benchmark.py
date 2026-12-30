"""A screening check needs blind labels, including rejected records."""
from __future__ import annotations

import csv
import hashlib
import html
import itertools
import json
import tempfile
import unittest
from collections import Counter
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from litsearch import screening_benchmark as benchmark
from litsearch.cli import main as run_pipeline
from litsearch.models import SOURCE_QUARANTINE, Record
from litsearch.outputs import write_records_json
from litsearch.screening_benchmark import main
from litsearch.topics import keyword_topic
from scripts.run_synthetic_demo import network_blocked


class ScreeningBenchmarkTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.labels = self.root / "labels.csv"
        self.output = self.root / "metrics.json"
        self.one = self.make_run("one", ["optical fiber"], [
            Record("Optical fiber calibration", review_status="excluded_by_reviewer"),
            Record("Optical fiber holders", relevance_status="out_of_scope"),
            Record("Waveguides", identity_status="verified", verified_abstract="Optical fiber calibration"),
            Record("Calibration of gauges", review_status="approved"),
            Record("=Formula", abstract="@unsafe"),
        ])
        self.two = self.make_run("two", ["pressure sensor"], [Record("Pressure sensor models")])

    def make_run(self, name, terms, rows):
        folder = self.root / name
        topic = keyword_topic(terms)
        write_records_json(folder / "all_screened_records.json", rows)
        (folder / "topic_snapshot.json").write_text(json.dumps(topic.to_dict()), encoding="utf-8")
        manifest = {"status": "completed", "topic_hash": topic.fingerprint, "counts": {"deduplicated": len(rows)}}
        (folder / "run_manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
        return str(folder)

    def template(self):
        self.assertEqual(main(["--run", self.one, "--run", self.two, "--template", str(self.labels)]), 0)
        with self.labels.open(encoding="utf-8-sig", newline="") as stream:
            return list(csv.DictReader(stream))

    def score(self, rows):
        with self.labels.open("w", encoding="utf-8-sig", newline="") as stream:
            writer = csv.DictWriter(stream, fieldnames=list(rows[0]))
            writer.writeheader()
            writer.writerows(rows)
        return main(["--run", self.two, "--run", self.one, "--labels", str(self.labels),
                     "--output", str(self.output)])

    def test_blind_cross_topic_recheck_counts_misses_and_excludes_undecided(self):
        with network_blocked():
            rows = self.template()
            self.assertEqual(len(rows), 6)
            self.assertTrue(all(not row["人工判断"] for row in rows))
            self.assertFalse({"建议操作", "保留为候选", "规则分类", "人工审核"}.intersection(rows[0]))
            formula, = [r for r in rows if r["题名"] == "'=Formula"]
            self.assertEqual(formula["摘要"], "'@unsafe")
            self.assertEqual([r["摘要"] for r in rows if r["题名"] == "Waveguides"], [""])
            for row in rows:
                if row["题名"] in ("Waveguides", "Optical fiber calibration", "Pressure sensor models"):
                    row["人工判断"] = "纳入"
                elif row is not formula:
                    row["人工判断"] = "排除"
            self.assertEqual(self.score(list(reversed(rows))), 0)
        report = json.loads(self.output.read_bytes())
        self.assertEqual(report["scope"], "offline_candidate_screening")
        self.assertEqual(len(report["topics"]), 2)
        pooled = report["pooled"]
        self.assertEqual([pooled[k] for k in ("tp", "fp", "fn", "tn", "pending")], [2, 1, 1, 1, 1])
        self.assertAlmostEqual(pooled["precision"], 2/3)
        self.assertAlmostEqual(pooled["recall"], 2/3)
        by_title = {row["题名"]: row["样本ID"] for row in rows}
        self.assertEqual(report["false_positives"], [by_title["Optical fiber holders"]])
        self.assertEqual(report["false_negatives"], [by_title["Waveguides"]])
        self.assertNotIn("Waveguides", json.dumps(report))

    def test_unlabeled_or_zero_denominator_is_not_perfect_performance(self):
        rows = self.template()
        rows[0]["人工判断"] = "待定"
        self.assertEqual(self.score(rows), 0)
        pooled = json.loads(self.output.read_bytes())["pooled"]
        self.assertEqual(pooled["pending"], 6)
        self.assertIsNone(pooled["precision"])
        self.assertIsNone(pooled["recall"])
        self.assertIsNone(pooled["accuracy"])
        self.assertEqual(pooled["pending_retained"] + pooled["pending_filtered"], 6)
        self.assertEqual(pooled["completion_bounds"], {})

    def test_assistant_blind_sample_matches_cli_and_locates_mistakes_in_reordered_sheet(self):
        from openpyxl import load_workbook
        from litsearch.library_actions import assess

        folders = (self.one, self.two)
        args = ["--run", self.one, "--run", self.two, "--per-topic", "5", "--seed", "42"]
        with network_blocked():
            task = assess(folders, str(self.root), limit="5", seed="42")
            page = task.report.read_text("utf8")
            self.assertIn("抽到 6 条", page)
            self.assertIn("缺少文件校验值", page)
            self.assertNotIn("Waveguides", page)
            source = task.report.parent
            self.assertEqual({p.name for p in source.iterdir()}, {"sampling.json", "blind.xlsx", "blind_guide.html"})
            selection = json.loads((source / "sampling.json").read_bytes())
            self.assertNotIn(str(self.root), json.dumps(selection))
            self.assertNotIn("retained", json.dumps(selection))
            self.assertEqual(main([*args, "--template", str(self.labels)]), 0)
            with self.labels.open(encoding="utf-8-sig", newline="") as f:
                expected = list(csv.reader(f))
            book = load_workbook(source / "blind.xlsx")
            marked = self.root / "checked.xlsx"
            try:
                ws = book.active
                self.assertEqual([[v or "" for v in row] for row in ws.values], expected)
                locations = {}
                for n, item in enumerate(reversed(expected[1:]), 2):
                    locations[item[-1]] = n
                    item[0] = {"Waveguides": "纳入", "Optical fiber holders": "排除",
                               "Pressure sensor models": "纳入"}.get(item[3], "待定")
                    for j, value in enumerate(item, 1):
                        ws.cell(n, j, value)
                book.save(marked)
            finally:
                book.close()
            prior = marked.read_bytes()
            result = assess(folders, str(self.root), limit="5", seed="42", labels=str(marked))
            self.assertEqual(main([*args, "--labels", str(marked), "--output", str(self.output)]), 0)
            self.assertEqual(marked.read_bytes(), prior)
        summary = result.report.read_text("utf8")
        self.assertIn("3 条未判断", summary)
        self.assertIn("漏收 1 条，误收 1 条", result.message)
        self.assertNotIn("@unsafe", summary)
        self.assertIn("50.0%", summary)
        self.assertIn("可能在", summary)
        self.assertIn("Waveguides", summary)
        self.assertTrue(result.attention)
        self.assertEqual(json.loads(result.report.with_name("metrics.json").read_bytes()), json.loads(self.output.read_bytes()))
        with result.report.with_name("screening_errors.csv").open(encoding="utf-8-sig") as f:
            issues = list(csv.DictReader(f))
        self.assertEqual([(d["类型"], d["题名"]) for d in issues], [("漏收", "Waveguides"), ("误收", "Optical fiber holders")])
        self.assertTrue(all(locations[row["样本ID"]] == int(row["填表行号"]) and "摘要" not in row for row in issues))

    def test_assistant_flags_partial_search_and_escapes_title_and_long_csv(self):
        from litsearch.library_actions import assess

        folder = self.make_run("oversize", ["pressure sensor"], [
            Record("=1<script>bad()</script>", abstract="q" * 150000),
        ])
        path = Path(folder) / "run_manifest.json"
        manifest = json.loads(path.read_bytes())
        manifest["input"] = {"status": "partial", "path": "private-path"}
        path.write_text(json.dumps(manifest), "utf8")
        with network_blocked():
            task = assess((folder,), str(self.root))
            self.assertIn("blind.csv", task.message)
            self.assertIn("未完整取回", task.report.read_text("utf8"))
            self.assertNotIn("private-path", task.report.with_name("sampling.json").read_text("utf8"))
            sheet = task.report.with_name("blind.csv")
            text = sheet.read_text("utf-8-sig")
            self.assertIn("q" * 150000, text)
            sheet.write_text(text.replace("\n,", "\n纳入,", 1), "utf-8-sig")
            score = assess((folder,), str(self.root), labels=str(sheet))
            page = score.report.read_text("utf8")
        self.assertIn("&lt;script&gt;", page)
        self.assertNotIn("<script", page)
        self.assertNotIn("q" * 150, page)
        self.assertIn("—", page)
        self.assertIn("未完整取回", page)
        self.assertIn("'=1", score.report.with_name("screening_errors.csv").read_text("utf-8-sig"))

    def test_assistant_rejects_blank_or_wrong_sample_and_accepts_an_all_correct_sheet(self):
        from litsearch.library_actions import assess

        def run(*folders, **kwargs):
            return assess(folders, str(self.root), **kwargs)

        with network_blocked():
            for kw in ({"seed": "-1"}, {"limit": "0"}, {"limit": "5.5"}, {"labels": "invalid.xlsm"}):
                with self.assertRaises(ValueError):
                    run(self.one, **kw)
            with self.assertRaises(ValueError):
                run()
            with self.assertRaises(ValueError):
                run(self.one, self.one)
            self.assertEqual(main(["--run", self.two, "--template", str(self.labels)]), 0)
            with self.assertRaisesRegex(ValueError, "没有明确判断"):
                run(self.two, labels=str(self.labels))
            with self.assertRaisesRegex(ValueError, "组号"):
                run(self.one, labels=str(self.labels))
            self.assertFalse(list(self.root.glob("score-*")))
            self.labels.write_text(self.labels.read_text("utf-8-sig").replace("\n,", "\n纳入,", 1), "utf-8-sig")
            page = run(self.two, labels=str(self.labels)).report
        self.assertNotIn("screening_errors.csv", page.read_text("utf8"))
        self.assertFalse(page.with_name("screening_errors.csv").exists())
        self.assertIn("100.0%", page.read_text("utf8"))

    def test_partial_labels_show_why_a_perfect_score_can_be_misleading(self):
        rows = self.template()
        for row in rows:
            if row["题名"] == "Optical fiber calibration":
                row["人工判断"] = "纳入"
        output = StringIO()
        with redirect_stdout(output):
            self.assertEqual(self.score(rows), 0)
        report = json.loads(self.output.read_bytes())
        scores = report["pooled"]
        self.assertEqual(scores["precision"], 1)
        self.assertEqual(scores["recall"], 1)
        self.assertEqual(scores["completion_bounds"], {
            "accuracy": [1/6, 1], "precision": [1/3, 1], "recall": [1/4, 1]})
        self.assertEqual((scores["pending_retained"], scores["pending_filtered"]), (2, 3))
        self.assertEqual(report["macro"]["recall"], {"mean": 1, "defined_topics": 1})
        self.assertIn("只统计已判断", output.getvalue())
        self.assertIn("33.3%", output.getvalue())
        self.assertIn("25.0%", output.getvalue())
        self.assertIn("未判断", output.getvalue())

    def test_completion_bounds_are_exact_extremes_of_all_label_assignments(self):
        from litsearch.screening_benchmark import _metrics

        for numbers in itertools.product(range(3), repeat=6):
            tp, fp, fn, tn, a, b = numbers
            stats = _metrics(Counter(tp=tp, fp=fp, fn=fn, tn=tn, pending_retained=a, pending_filtered=b))
            expected = {"precision": [], "recall": [], "accuracy": []}
            for u, v in itertools.product(range(a+1), range(b+1)):
                ready = _metrics(Counter(tp=tp+u, fp=fp+a-u, fn=fn+v, tn=tn+b-v))
                for k in expected:
                    if ready[k] is not None:
                        expected[k].append(ready[k])
            self.assertEqual(stats["total"], sum(numbers))
            self.assertEqual(stats["labeled"], sum(numbers[:4]))
            for k, values in expected.items():
                if a + b and stats[k] is not None:
                    self.assertEqual(stats["completion_bounds"][k], [min(values), max(values)], (numbers, k))
                else:
                    self.assertNotIn(k, stats["completion_bounds"])

    def test_macro_average_counts_topics_equally_and_reports_valid_denominators(self):
        rows = self.template()
        for row in rows:
            row["人工判断"] = "纳入" if row["题名"] in (
                "Optical fiber calibration", "Optical fiber holders", "Waveguides"
            ) else "排除"
        self.assertEqual(self.score(rows), 0)
        report = json.loads(self.output.read_bytes())
        self.assertEqual(report["pooled"]["precision"], 2/3)
        self.assertEqual(report["pooled"]["accuracy"], 4/6)
        self.assertEqual(report["macro"]["precision"], {"mean": 0.5, "defined_topics": 2})
        self.assertEqual(report["macro"]["recall"], {"mean": 2/3, "defined_topics": 1})
        self.assertEqual(report["macro"]["accuracy"], {"mean": 0.4, "defined_topics": 2})

    def test_try_keywords_only_rechecks_the_existing_text_and_counts_overlaps_once(self):
        folder = self.make_run("check", ["optical fiber"], [
            Record("Optical fiber calibration", abstract="Waveguides"),
            Record("Waveguides", abstract="Optical fibres"),
            Record("Study of optical fibres", review_status="approved"),
            Record("Correction to optical fibres", publication_types=["correction"]),
            Record("Optical", abstract="fibres"),
            Record("Laser", identity_status="verified", verified_abstract="Waveguides"),
        ])
        originals = {p: p.read_bytes() for p in Path(folder).iterdir()}
        with network_blocked():
            self.assertEqual(main(["--run", folder, "--try-keyword", "Optical fibres", "--try-keyword",
                                   "waveguides", "--output", str(self.output)]), 0)
        self.assertEqual(originals, {p: p.read_bytes() for p in Path(folder).iterdir()})
        self.assertEqual(set(self.root.iterdir()), {Path(self.one), Path(self.two), Path(folder), self.output})
        report = json.loads(self.output.read_bytes())
        self.assertEqual(report["scope"], "offline_keyword_trial")
        self.assertEqual(report["counts"], {"screened": 6, "before": 1, "after": 3, "gained": 2, "lost": 0})
        self.assertEqual(report["terms"], {
            "optical fibres": {"matched": 3, "already_retained": 0, "blocked": 1, "gained": 2, "exclusive": 1},
            "waveguides": {"matched": 2, "already_retained": 1, "blocked": 0, "gained": 1, "exclusive": 0},
        })
        self.assertEqual(len(report["changes"]), 2)
        self.assertEqual({c["change"] for c in report["changes"]}, {"gained"})
        self.assertTrue(all(len(c["record_hash"]) == 64 for c in report["changes"]))
        self.assertNotIn("Study of optical", json.dumps(report))
        self.assertNotIn("recall", report)
        self.assertNotIn("labeled_comparison", report)

    def test_try_keywords_uses_exactly_the_same_blind_labels_before_and_after(self):
        with network_blocked():
            self.assertEqual(main(["--run", self.one, "--template", str(self.labels)]), 0)
            with self.labels.open(encoding="utf-8-sig", newline="") as stream:
                rows = list(csv.DictReader(stream))
            for row in rows:
                if row["题名"] in ("Optical fiber calibration", "Waveguides"):
                    row["人工判断"] = "纳入"
                elif not row["题名"].startswith("'"):
                    row["人工判断"] = "排除"
            with self.labels.open("w", encoding="utf-8-sig", newline="") as stream:
                writer = csv.DictWriter(stream, fieldnames=list(rows[0]))
                writer.writeheader()
                writer.writerows(reversed(rows))
            self.assertEqual(main(["--run", self.one, "--try-keyword", "Waveguides", "--try-keyword",
                                   "Calibration", "--try-keyword", "formula",
                                   "--labels", str(self.labels), "--output", str(self.output)]), 0)
        report = json.loads(self.output.read_bytes())
        scores = report["labeled_comparison"]
        self.assertEqual(report["counts"]["gained"], 3)
        self.assertEqual(scores["gained"], {"include": 1, "exclude": 1, "pending": 1})
        self.assertEqual(scores["before"]["precision"], 0.5)
        self.assertEqual(scores["before"]["recall"], 0.5)
        self.assertEqual(scores["after"]["precision"], 0.5)
        self.assertEqual(scores["after"]["recall"], 1)
        self.assertEqual(scores["before"]["pending"], 1)
        self.assertEqual(scores["after"]["pending"], 1)
        self.assertTrue(all(c["case_id"] in {row["样本ID"] for row in rows} for c in report["changes"]))

    def test_try_broader_terms_calls_out_names_with_and_without_a_qualifier(self):
        folder = self.make_run("prefixes", ["β-arbutin", "D-panthenol"], [
            Record("Comparison with alpha-arbutin"), Record("Arbutin alone"),
            Record("Panthenol examples"), Record("DL-panthenol"), Record("D-panthenol"),
            Record("Error correction of arbutin readings"), Record("Correction to arbutin readings"),
            Record("α arbutin", abstract="Arbutin spectrum"),
        ])
        with network_blocked():
            self.assertEqual(main(["--run", folder, "--try-keyword", "arbutin",
                                   "--try-keyword", "panthenol", "--output", str(self.output)]), 0)
        trial = json.loads(self.output.read_bytes())
        self.assertEqual(trial["counts"], {"screened": 8, "before": 1, "after": 7, "gained": 6, "lost": 0})
        self.assertEqual(trial["gained_cautions"],
                         {"broader_name": 4, "attached_prefix": 2, "document_type_check": 1})
        self.assertEqual(sum("broader_name" in v["cautions"] for v in trial["changes"]), 4)
        self.assertTrue(all(row["cautions"] for row in trial["changes"]))
        self.assertEqual(trial["terms"]["arbutin"]["blocked"], 1)

    def test_try_keywords_rejects_ambiguous_runs_unblinding_and_invalid_queries(self):
        for flags in (["--run", self.two], ["--template", str(self.labels)], ["--known-dois", str(self.labels)]):
            with self.subTest(flags=flags), redirect_stderr(StringIO()), self.assertRaises(SystemExit):
                main(["--run", self.one, "--try-keyword", "glass", "--output", str(self.output), *flags])
            self.assertFalse(self.output.exists())
            self.assertFalse(self.labels.exists())
        for term in ("Optical fiber", " ", 'a" OR "b'):
            with self.subTest(term=term), redirect_stderr(StringIO()):
                self.assertEqual(main(["--run", self.one, "--try-keyword", term,
                                       "--output", str(self.output)]), 1)
            self.assertFalse(self.output.exists())

    def test_partial_input_warning_follows_the_report_but_private_paths_do_not(self):
        folder = Path(self.one)
        path = folder / "run_manifest.json"
        meta = json.loads(path.read_bytes())
        meta.update(status="completed_with_warnings", input={"path": "PRIVATE", "status": "partial"},
                    review_input={"path": "PRIVATE"})
        meta["record_files_sha256"] = {"all_screened_records.json": hashlib.sha256(
            (folder / "all_screened_records.json").read_bytes()).hexdigest()}
        path.write_text(json.dumps(meta), encoding="utf8")
        with redirect_stdout(StringIO()) as output:
            self.assertEqual(main(["--run", self.one, "--try-keyword", "waveguides",
                                   "--output", str(self.output)]), 0)
        self.assertIn("检索不完整", output.getvalue())
        data = json.loads(self.output.read_bytes())
        run, = data["runs"]
        self.assertEqual(run["input_status"], "partial")
        self.assertTrue(run["review_input_supplied"])
        self.assertEqual(run["screened_sha256"], meta["record_files_sha256"]["all_screened_records.json"])
        self.assertNotIn("PRIVATE", json.dumps(data))

    def test_repeatable_blind_sample_limits_each_topic_after_deduplication(self):
        flags = ["--per-topic", "2", "--seed", "483"]
        with network_blocked():
            samples = []
            for i, order in enumerate(((self.one, self.two, self.one), (self.two, self.one))):
                path = self.root / f"sample-{i}.csv"
                args = [v for folder in order for v in ("--run", folder)]
                self.assertEqual(main([*args, *flags, "--template", str(path)]), 0)
                samples.append(path.read_bytes())
            self.assertEqual(samples[0], samples[1])
            with path.open(encoding="utf-8-sig", newline="") as stream:
                rows = list(csv.DictReader(stream))
            self.assertEqual(Counter(row["课题"] for row in rows), {"optical fiber": 2, "pressure sensor": 1})
            self.assertTrue(all(not row["人工判断"] for row in rows))
            score = [*args, "--labels", str(path), "--output", str(self.output)]
            self.assertEqual(main(score), 1)
            self.assertFalse(self.output.exists())
            self.assertEqual(main([*score, *flags]), 0)
        report = json.loads(self.output.read_bytes())
        self.assertEqual(report["sampling"]["available"], 6)
        self.assertEqual(report["sampling"]["selected"], 3)
        self.assertEqual(report["sampling"]["seed"], 483)
        self.assertEqual(report["pooled"]["total"], 3)
        self.assertIsNone(report["pooled"]["precision"])
        self.assertNotIn("Optical fiber holders", str(report))

    def test_blind_limit_scores_only_possible_samples_and_preserves_full_run_order(self):
        rows = [Record(f"Optical fiber {i}", abstract=f"@observation {i}") for i in range(40)]
        one = Path(self.make_run("batch", ["optical fiber"], rows))
        two = Path(self.make_run("next", ["optical fiber"], rows[10:][::-1] + [Record("Unrelated")]))
        runs = [one, Path(self.two), two]
        full, context = benchmark.prepare_sample(runs, None)
        self.assertEqual(len(full), 42)
        for seed in (0, 23, -91):
            expected = []
            for topic in sorted({case.topic for case in full.values()}):
                keys = [k for k, case in full.items() if case.topic == topic]
                expected.extend(sorted(keys, key=lambda k: hashlib.sha256(
                    f"screen-sample/1|{seed}|{k}".encode()).digest())[:3])
            with patch.object(benchmark, "classify_and_score", wraps=benchmark.classify_and_score) as score:
                sample, report = benchmark.prepare_sample(runs, 3, seed)
            self.assertLessEqual(score.call_count, 7)
            self.assertEqual(list(sample.items()), [(k, full[k]) for k in expected])
            self.assertEqual(report["runs"], context["runs"])
            self.assertEqual(report["sampling"]["available"], len(full))
            self.assertEqual(report["sampling"]["selected"], 4)

    def test_small_trial_uses_the_original_unclassified_record_for_both_rules(self):
        rows = [Record(f"Sensor &amp;lt; {i}") for i in range(15)] + [Record("Optical fiber")]
        run = Path(self.make_run("trial", ["optical fiber"], rows))
        trial = keyword_topic(["optical fiber", "sensor"])
        full, _ = benchmark.prepare_sample([run], None, trial=trial)
        with network_blocked():
            sample, _ = benchmark.prepare_sample([run], 4, trial=trial)
        self.assertEqual(len(sample), 4)
        self.assertTrue(any("&amp;lt;" in row.fields[2] for row in sample.values()))
        self.assertEqual(sample, {k: full[k] for k in sample})

    def test_blind_sampling_still_checks_records_outside_the_sample(self):
        path = Path(self.one) / "all_screened_records.json"
        original = json.loads(path.read_bytes())
        for error, change in (("已隔离", {"processing_warnings": [SOURCE_QUARANTINE]}),
                              ("记录无效", {"abstract": []})):
            with self.subTest(error=error):
                path.write_text(json.dumps([*original[:-1], {**original[-1], **change}]), encoding="utf-8")
                with self.assertRaisesRegex(ValueError, error):
                    benchmark.prepare_sample([Path(self.one)], 1, 483)

    def test_repeated_case_keeps_first_position_and_last_record_across_batches(self):
        def batch(name):
            rows = [Record("Sensor", journal=name), Record("Other"), Record("Sensor", journal=name + "-last")]
            return Path(self.make_run(name, ["sensor"], rows))

        runs = [batch("first"), batch("second")]
        with patch.object(benchmark, "_sample_rank", return_value=b"same rank"), \
                patch.object(benchmark, "classify_and_score", wraps=benchmark.classify_and_score) as score:
            sample, context = benchmark.prepare_sample(runs, 1)
        self.assertEqual(context["sampling"]["available"], 2)
        self.assertEqual(next(iter(sample.values())).fields[2], "Sensor")
        journals = [call.args[0].journal for call in score.call_args_list if call.args[0].title == "Sensor"]
        self.assertEqual(journals[-1], "second-last")

    def test_unselected_markup_still_reports_entity_decoding_errors(self):
        rows = [Record(f"Study {i}") for i in range(8)] + [Record("Report &invalid;")]
        folder = Path(self.make_run("markup", ["sensor"], rows))
        sampled, _ = benchmark.prepare_sample([folder], 1)
        self.assertNotIn("&invalid;", next(iter(sampled.values())).fields[2])
        unescape = html.unescape

        def decode(text):
            if "&invalid;" in text:
                raise ValueError("entity decoding failed")
            return unescape(text)

        with patch.object(html, "unescape", decode), self.assertRaisesRegex(ValueError, "entity decoding failed"):
            benchmark.prepare_sample([folder], 1)

    def test_sampling_options_cannot_subset_known_dois_or_accept_invalid_sizes(self):
        for args in (["--per-topic", "0"], ["--per-topic", "-2"], ["--seed", "0"],
                     ["--known-dois", "known.csv", "--output", str(self.output), "--per-topic", "3"]):
            if "--known-dois" not in args:
                args.extend(["--template", str(self.labels)])
            with self.subTest(args=args), redirect_stderr(StringIO()), self.assertRaises(SystemExit):
                main(["--run", self.one, *args])
        self.assertFalse(self.labels.exists())
        self.assertFalse(self.output.exists())

    def test_csv_fallback_round_trips_large_abstracts_without_changing_other_csv_readers(self):
        limit = csv.field_size_limit()
        run = self.make_run("large", ["optical fiber"], [
            Record("Optical fiber", abstract='Quoted "sample",\n' + "X" * 140_000),
        ])
        with network_blocked():
            self.assertEqual(main(["--run", run, "--template", str(self.labels)]), 0)
            score = ["--run", run, "--labels", str(self.labels), "--output", str(self.output)]
            self.assertEqual(main(score), 0)
            self.assertEqual(csv.field_size_limit(), limit)
            self.assertEqual(json.loads(self.output.read_bytes())["pooled"]["pending"], 1)
            modified = self.labels.read_bytes().replace(b"XXXX", b"XXXY", 1)
            self.labels.write_bytes(modified)
            self.assertEqual(main(score[:-1] + [str(self.root / "second.json")]), 1)
            self.assertEqual(csv.field_size_limit(), limit)
            self.assertFalse((self.root / "second.json").exists())

    def test_non_supported_workbook_extensions_never_create_disguised_csv_or_metrics(self):
        for extension in (".xls", ".XLSM", ".ods", ".xlsb"):
            path = self.root / ("sample" + extension)
            with self.subTest(extension=extension), redirect_stderr(StringIO()):
                self.assertEqual(main(["--run", self.one, "--template", str(path)]), 1)
                self.assertFalse(path.exists())
        self.template()
        result = self.root / "metrics.xlsx"
        self.assertEqual(main(["--run", self.one, "--run", self.two, "--labels", str(self.labels),
                               "--output", str(result)]), 1)
        self.assertFalse(result.exists())

    def test_excel_round_trip_is_blind_and_has_no_formulas_or_numeric_identifiers(self):
        from openpyxl import load_workbook
        folder = self.make_run("numeric", ["optical fiber"], [Record(
            "Optical fiber calibration", year="2022", pmid="001234", abstract="+1.5 mV",
        )])
        path = self.root / "blind.xlsx"
        args = ["--run", self.one, "--run", folder]
        with network_blocked():
            self.assertEqual(main([*args, "--template", str(path)]), 0)
            previous = path.read_bytes()
            self.assertEqual(main([*args, "--template", str(path)]), 1)
            self.assertEqual(previous, path.read_bytes())
            book = load_workbook(path)
            try:
                self.assertEqual(len(book.worksheets), 1)
                sheet = book.active
                self.assertEqual((sheet.freeze_panes, sheet.auto_filter.ref), ("B2", "A1:J7"))
                self.assertEqual(sheet.data_validations.count, 1)
                rows = list(sheet.iter_rows(min_row=2))
                self.assertEqual(len(rows), 6)
                self.assertTrue(all(row[0].value is None for row in rows))
                self.assertFalse(any(cell.data_type == "f" for row in rows for cell in row))
                self.assertIn("'=Formula", [r[3].value for r in rows])
                self.assertIn("001234", [r[7].value for r in rows])
                for r in rows:
                    r[0].value = "纳入" if r[7].value else "待定"
                book.save(path)
            finally:
                book.close()
            self.assertEqual(main([*args, "--labels", str(path), "--output", str(self.output)]), 0)
        metrics = json.loads(self.output.read_bytes())["pooled"]
        self.assertEqual((metrics["tp"], metrics["pending"]), (1, 5))

    def test_blind_template_keeps_text_and_alternating_row_formats(self):
        from openpyxl import load_workbook
        from litsearch.screening_sheet import write_template

        values = ("First", "中文\n第二行", "", "=2+3", "#N/A", "", "长摘要" * 400 + "\nFinal")
        rows = [("Model", "Independent test?", f"Study {i}", text, "", "", f"00{i}", "2025", f"id-{i}")
                for i, text in enumerate(values)]
        path = self.root / "alternating.xlsx"
        with network_blocked():
            write_template(path, benchmark._FIELDS, rows)
        book = load_workbook(path)
        try:
            sheet = book.active
            self.assertEqual(tuple(c.value for c in sheet[1]), benchmark._FIELDS)
            self.assertTrue(all(c.font.bold for c in sheet[1]))
            self.assertEqual(sheet.row_dimensions[1].height, 28)
            widths = [sheet.column_dimensions[key].width for key in "ABCDE"]
            self.assertEqual(sum(widths), 188)
            self.assertGreaterEqual(widths[2], 22)
            self.assertGreaterEqual(widths[3], 35)
            self.assertGreaterEqual(widths[4], 100)
            self.assertIn("编辑栏", sheet.data_validations.dataValidation[0].prompt)
            for number, expected in enumerate(rows, 2):
                cells = sheet[number]
                self.assertFalse(sheet.row_dimensions[number].customHeight)
                self.assertIsNone(sheet.row_dimensions[number].height)
                self.assertTrue(all(c.alignment.wrap_text for c in cells[1:]))
                self.assertIsNone(cells[0].value)
                self.assertEqual(tuple(c.value or "" for c in cells[1:]), expected)
                self.assertTrue(all(c.data_type == "s" for c in cells if c.value is not None))
                self.assertEqual(cells[0].style_id, sheet["A2"].style_id)
                self.assertNotEqual(cells[0].style_id, cells[1].style_id)
                self.assertEqual(cells[4].fill.patternType, "solid" if number % 2 == 0 else None)
                self.assertTrue(cells[4].alignment.wrap_text)
        finally:
            book.close()

    def test_blind_guide_repeats_sample_parameters_for_literal_text_in_csv(self):
        from litsearch.library_actions import assess

        for i, marker in enumerate(("\r", "\r\n", "_x0041_", "_x00ab_", "_x000D_", "x005F_")):
            with self.subTest(marker=marker), network_blocked():
                text = f"Left{marker}Right"
                folder = self.make_run(f"literal{i}", ["model"], [Record("Model", abstract=text)])
                task = assess((folder,), str(self.root), limit="9", seed="8")
                self.assertIn("blind.xlsx", task.message)
                self.assertTrue(task.report.with_name("blind.xlsx").exists())
                self.assertFalse(task.report.with_name("blind.csv").exists())
                page = task.report.read_text("utf8")
                self.assertIn("--per-topic 9 --seed 8 --template blind.csv", page)
                self.assertIn("易被改写", page)
                self.assertIn('href="blind.xlsx">blind.xlsx', page)
                self.assertNotIn(text, page)
                path = task.report.with_name("blind.csv")
                self.assertEqual(main(["--run", folder, "--per-topic", "9", "--seed", "8",
                                       "--template", str(path)]), 0)
                with path.open(encoding="utf-8-sig", newline="") as stream:
                    header, row = list(csv.reader(stream))
                self.assertEqual(row[4], text)
                row[0] = "纳入"
                with path.open("w", encoding="utf-8-sig", newline="") as stream:
                    csv.writer(stream).writerows([header, row])
                options = {"limit": "9", "seed": "8", "labels": str(path)}
                self.assertIn("已判断 1 / 1", assess((folder,), str(self.root), **options).message)
                path.write_bytes(path.read_bytes().replace(b"Right", b"Wrong"))
                with self.assertRaisesRegex(ValueError, "内容已变"):
                    assess((folder,), str(self.root), **options)

    def test_blind_sheet_length_limit_counts_utf16_units(self):
        from litsearch.screening_sheet import SheetTooLarge, write_template

        for i, text in enumerate(("X" * 32767, "测" * 32767, "\U0001f7e9" * 16383 + "a")):
            with self.subTest(case=i), network_blocked():
                valid = self.root / f"limit{i}.xlsx"
                invalid = self.root / f"over{i}.xlsx"
                write_template(valid, benchmark._FIELDS, [(text,) + ("",) * 8])
                with self.assertRaises(SheetTooLarge):
                    write_template(invalid, benchmark._FIELDS, [(text + "X",) + ("",) * 8])
                self.assertFalse(invalid.exists())

    def test_excel_rejects_edited_data_formulas_corrupt_files_and_overlong_cells(self):
        from openpyxl import load_workbook
        path = self.root / "labels.xlsx"
        args = ["--run", self.one]
        self.assertEqual(main([*args, "--template", str(path)]), 0)
        invalid = self.root / "bad.xlsx"
        score = [*args, "--labels", str(invalid), "--output", str(self.output)]
        for pos, text in (("A2", '="纳入"'), ("A2", "其他"), ("D2", "Changed"), ("J2", None)):
            with self.subTest(pos=pos, text=text):
                book = load_workbook(path)
                try:
                    book.active[pos].value = text
                    book.save(invalid)
                finally:
                    book.close()
                self.assertEqual(main(score), 1)
                self.assertFalse(self.output.exists())
        invalid.write_bytes(b"not a workbook")
        self.assertEqual(main(score), 1)
        long_run = self.make_run("long", ["optical fiber"], [Record("Optical fiber", abstract="X"*32768)])
        self.assertEqual(main(["--run", long_run, "--template", str(self.root / "long.xlsx")]), 1)
        self.assertFalse((self.root / "long.xlsx").exists())

    def known_run(self, name, extra):
        source = self.root / "research.json"
        write_records_json(source, [
            Record("Optical fiber measurement", doi="10.1234/Alpha"),
            Record("Optical fiber measurement", doi="10.1234/Alpha"),
            Record("Waveguide characterization", doi="10.1234/beta"),
            Record("Optical fiber quarantine", doi="10.1234/gamma", processing_warnings=[SOURCE_QUARANTINE]),
            Record("Optical fiber prototype", pmid="12345678"),
        ])
        folder = self.root / name
        with network_blocked():
            self.assertEqual(run_pipeline([
                "--from-json", str(source), "--keyword", "optical fiber", *extra, "--out-dir", str(folder),
                "--pdf-dir", str(self.root / "pdf"), "--cache-dir", str(self.root / "cache"), "--skip-pdf-extraction",
            ]), 0)
        return folder

    def test_reference_export_counts_missing_and_invalid_rows_separately(self):
        folder = self.known_run("known", [])
        source = self.root / "personal.ris"
        source.write_text("".join(
            f"TY  - JOUR\nTI  - Hidden title {i}\n{fields}N1  - Private note\nER  - \n\n"
            for i, fields in enumerate((
                "DO  - 10.1234/Alpha\n", "DO  - doi:10.1234/ALPHA\n", "UR  - https://doi.org/10.1234/beta\n",
                "", "DO  - invalid\n", "DO  - 10.1234/gamma\n", "DO  - 10.1234/delta\n",
                "DO  - 10.1234/private\nUR  - https://doi.org/10.1234/wrong\n"))), encoding="utf-8")
        args = ["--run", str(folder), "--known-library", str(source), "--output", str(self.output)]
        with network_blocked():
            self.assertEqual(main(args), 0)
        report = json.loads(self.output.read_bytes())
        self.assertEqual(report["reference_sha256"], hashlib.sha256(source.read_bytes()).hexdigest())
        self.assertEqual((report["known_dois"], report["duplicate_rows"]), (4, 1))
        self.assertEqual(report["reference"]["entries"], 8)
        self.assertEqual(report["reference"]["format"], "ris")
        self.assertEqual(report["reference"]["no_doi_rows"], [4])
        self.assertEqual(report["reference"]["skipped_rows"], [5, 8])
        self.assertEqual(report["reference"]["doi_url_only_rows"], [3])
        run, = report["runs"]
        self.assertEqual(run["coverage"], {"raw": .75, "deduplicated": .5, "retained": .25})
        self.assertEqual(run["retained"], ["10.1234/alpha"])
        for term in ("Hidden title", "Private note", "personal.ris", "10.1234/private", "10.1234/wrong"):
            self.assertNotIn(term, str(report))
        original = self.output.read_bytes()
        self.assertEqual(main(args), 1)
        self.assertEqual(self.output.read_bytes(), original)

    def test_known_library_is_compatible_with_five_export_formats(self):
        folder = self.known_run("known", [])
        for suffix, data in (
            ("xml", '<xml><records><record><ref-type name="Journal Article">17</ref-type>'
                    '<titles><title>Private</title></titles><electronic-resource-num>10.1234/alpha'
                    '</electronic-resource-num></record></records></xml>'),
            ("enw", "%0 Journal Article\n%T Private\n%R 10.1234/Alpha\n"),
            ("ris", "TY  - JOUR\nTI  - Private\nDO  - 10.1234/Alpha\nER  - \n"),
            ("bib", "@article{a, title={Private}, doi={10.1234/Alpha}}"),
            ("nbib", "PMID- 11223344\nTI  - Private\nAID - 10.1234/alpha [doi]\n\n"),
        ):
            with self.subTest(suffix=suffix), network_blocked():
                source = self.root / ("reference." + suffix)
                source.write_text(data, encoding="utf-8")
                output = self.root / (suffix + "-out.json")
                self.assertEqual(main(["--run", str(folder), "--known-library", str(source),
                                       "--output", str(output)]), 0)
                report = json.loads(output.read_bytes())
                self.assertEqual(report["runs"][0]["retained"], ["10.1234/alpha"])
                self.assertNotIn("Private", str(report))

    def test_known_library_rejects_no_identifiers_and_partial_sampling(self):
        folder = self.known_run("known", [])
        source = self.root / "known.ris"
        source.write_text("TY  - JOUR\nTI  - Private\nER  - \n", encoding="utf-8")
        args = ["--run", str(folder), "--known-library", str(source), "--output", str(self.output)]
        with network_blocked():
            self.assertEqual(main(args), 1)
            for extra in (["--per-topic", "2"], ["--try-keyword", "eye"], ["--known-dois", "extra.csv"]):
                with self.assertRaises(SystemExit):
                    main([*args, *extra])
        self.assertFalse(self.output.exists())

    def test_known_dois_trace_losses_per_run_without_calling_them_recall(self):
        one = self.known_run("narrow", [])
        two = self.known_run("broader", ["--keyword", "waveguide"])
        known = self.root / "known.csv"
        known.write_text("DOI\nhttps://doi.org/10.1234/Alpha\ndoi:10.1234/ALPHA\n10.1234/beta\n"
                         "10.1234/gamma\n10.1234/delta\n", encoding="utf-8-sig")
        with network_blocked():
            self.assertEqual(main(["--run", str(one), "--run", str(two), "--known-dois", str(known),
                                   "--output", str(self.output)]), 0)
        report = json.loads(self.output.read_bytes())
        self.assertEqual(report["scope"], "known_doi_coverage")
        self.assertEqual(report["known_dois"], 4)
        self.assertEqual(report["duplicate_rows"], 1)
        self.assertEqual(report["reference_sha256"], hashlib.sha256(known.read_bytes()).hexdigest())
        narrow, broad = report["runs"]
        self.assertEqual(narrow["not_in_input"], ["10.1234/delta"])
        self.assertEqual(narrow["not_screened"], ["10.1234/gamma"])
        self.assertEqual(narrow["not_retained"], ["10.1234/beta"])
        self.assertEqual(narrow["retained"], ["10.1234/alpha"])
        self.assertEqual(narrow["coverage"], {"raw": 0.75, "deduplicated": 0.5, "retained": 0.25})
        self.assertEqual(broad["coverage"]["retained"], 0.5)
        self.assertEqual(broad["retained"], ["10.1234/alpha", "10.1234/beta"])
        self.assertEqual(broad["integrity"], "sha256_and_counts")
        self.assertNotIn("recall", narrow)
        self.assertNotIn("prototype", self.output.read_text())

    def test_known_input_conflict_guidance_is_batch_only_and_preserves_every_hit(self):
        folder = self.known_run("partial", [])
        known = self.root / "known.csv"
        known.write_text("DOI\n10.1234/alpha\n10.1234/absent\n", encoding="utf8")
        path = folder / "run_manifest.json"
        report = json.loads(path.read_bytes())
        report["input"] = {"status": "partial", "counts": {"withheld_conflicting_candidates": 9}}
        report["import_issues"] = {"file": "import_issues.csv", "rows": 18}
        report["page_changes"] = {"file": "page_changes.csv", "counts": {"仅第一轮": 3}}
        path.write_text(json.dumps(report), encoding="utf8")
        with network_blocked(), redirect_stdout(StringIO()) as messages:
            self.assertEqual(main(["--run", str(folder), "--known-dois", str(known),
                                   "--output", str(self.output)]), 0)
        run, = json.loads(self.output.read_bytes())["runs"]
        self.assertEqual(run["input_check_files"], ["page_changes.csv", "import_issues.csv"])
        self.assertEqual(run["not_in_input"], ["10.1234/absent"])
        self.assertEqual(run["hits"], {"raw": 1, "deduplicated": 1, "retained": 1})
        self.assertIn("不一定涉及", messages.getvalue())
        self.assertIn("import_issues.csv", messages.getvalue())

    def test_combined_check_requires_actual_held_removals_and_fixed_filenames(self):
        from litsearch.screening_benchmark import _input_check_files

        good = {"file": "batch_changes.csv", "removed": 2, "withheld": 1}
        data = {"kind": "combined_captures", "counts": {"withheld_conflicting_candidates": 1}}
        manifest = {"input": data, "import_issues": {"file": "import_issues.csv", "rows": 3},
                    "batch_changes": good}
        self.assertEqual(_input_check_files(manifest), ["batch_changes.csv", "import_issues.csv"])
        for invalid in (None, [], {}, {**good, "file": "../batch_changes.csv"},
                        {**good, "removed": True}, {**good, "removed": "2"}, {**good, "removed": 0},
                        {**good, "withheld": True}, {**good, "withheld": 0}, {**good, "withheld": 3}):
            with self.subTest(invalid=invalid):
                self.assertEqual(_input_check_files({**manifest, "batch_changes": invalid}), ["import_issues.csv"])
        self.assertEqual(_input_check_files({**manifest, "input": {**data, "kind": "other"}}),
                         ["import_issues.csv"])
        self.assertEqual(_input_check_files({**manifest, "import_issues": None}), [])

    def test_known_input_hints_reject_untrusted_paths_counts_and_unrelated_cases(self):
        from litsearch.screening_benchmark import known_coverage

        folder = self.known_run("first", [])
        known = self.root / "known.csv"
        path = folder / "run_manifest.json"
        manifest = json.loads(path.read_bytes())
        manifest["source_changes"] = {"file": "../private.csv", "counts": {"仅第一轮": 2}}
        for count, name, doi, expected in [
            (1, "import_issues.csv", "absent", ["import_issues.csv"]),
            (1, "import_issues.csv", "alpha", []),
            (1, "import_issues.csv", "gamma", []),
            (1, "../private.csv", "absent", []),
            (True, "import_issues.csv", "absent", []),
            (0, "import_issues.csv", "absent", []),
            ("1", "import_issues.csv", "absent", []),
        ]:
            with self.subTest(count=count, name=name, doi=doi):
                manifest["input"] = {"counts": {"withheld_conflicting_candidates": count}}
                manifest["import_issues"] = {"file": name, "rows": 2}
                path.write_text(json.dumps(manifest), encoding="utf8")
                known.write_text("DOI\n10.1234/" + doi + "\n", encoding="utf8")
                result = known_coverage(known, [folder])
                self.assertEqual(result["runs"][0].get("input_check_files", []), expected)
                self.assertNotIn("private.csv", json.dumps(result))

    def test_compare_actual_candidate_lists_keeps_old_files_and_marks_topic_change(self):
        first = self.known_run("first", [])
        second = self.known_run("second", ["--keyword", "waveguide"])
        before = {p: hashlib.sha256(p.read_bytes()).hexdigest() for folder in (first, second)
                  for p in folder.iterdir() if p.is_file()}
        out = self.root / "diff.csv"
        args = ["--run", str(first), "--run", str(second), "--compare-candidates", str(out)]
        with network_blocked(), redirect_stdout(StringIO()) as log:
            self.assertEqual(main(args), 0)
        self.assertIn("课题配置不同", log.getvalue())
        self.assertEqual(before, {p: hashlib.sha256(p.read_bytes()).hexdigest() for p in before})
        with out.open(encoding="utf-8-sig", newline="") as f:
            rows = list(csv.DictReader(f))
        self.assertEqual(Counter(r["变化"] for r in rows), {"仅第二轮": 1, "两轮相同": 2})
        self.assertEqual(rows[0]["第二轮DOI"], "10.1234/beta")
        self.assertEqual(rows[0]["第一轮序号"], "")
        self.assertNotIn("人工审核", rows[0])
        frozen = out.read_bytes()
        self.assertEqual(main(args), 1)
        self.assertEqual(frozen, out.read_bytes())
        damaged = second / "literature_records.json"
        damaged.write_bytes(damaged.read_bytes().replace(b"10.1234/beta", b"10.1234/betb"))
        self.assertEqual(main(args[:-1] + [str(self.root / "bad.csv")]), 1)
        self.assertFalse((self.root / "bad.csv").exists())

    def test_comparison_checks_retained_files_and_options_before_writing(self):
        out = self.root / "compare.csv"
        first = self.known_run("first", [])
        args = ["--run", str(first), "--compare-candidates", str(out)]
        pair = [*args, "--run", str(first)]
        for bad in (args, [*pair, "--run", str(first)], [*pair, "--per-topic", "1"],
                    [*pair, "--try-keyword", "lens"], [*pair, "--output", str(self.output)]):
            with self.subTest(bad=bad), self.assertRaises(SystemExit), redirect_stderr(StringIO()):
                main(bad)
        self.assertEqual(main([*args, "--run", self.one]), 1)
        self.assertFalse(out.exists())

    def test_candidate_cli_sees_checked_warnings_but_reimport_always_clears_trust(self):
        from litsearch.cli import _load_records

        left = self.known_run("before", [])
        right = self.known_run("after", [])
        path = left / "literature_records.json"
        rows = json.loads(path.read_bytes())
        rows[0].update(identity_status="metadata_conflict", review_status="approved",
                       review_notes="Private decision", verified_abstract="Private text")
        rows[1].update(relevance_status="document_type_check", pdf_identity_status="mismatch_or_unconfirmed")
        path.write_text(json.dumps(rows), encoding="utf-8")
        report = left / "run_manifest.json"
        manifest = json.loads(report.read_bytes())
        manifest["record_files_sha256"][path.name] = hashlib.sha256(path.read_bytes()).hexdigest()
        report.write_text(json.dumps(manifest), encoding="utf-8")
        args = ["--run", str(left), "--run", str(right), "--compare-candidates"]
        with network_blocked(), redirect_stdout(StringIO()):
            self.assertEqual(main([*args, str(self.labels)]), 0)
        with self.labels.open(encoding="utf-8-sig", newline="") as handle:
            by_index = {item["第一轮序号"]: item for item in csv.DictReader(handle)}
        self.assertEqual(by_index["1"]["核对原因"], "第一轮有题录冲突。")
        self.assertEqual(by_index["2"]["核对原因"], "第一轮需核对文献类型，需核对 PDF 身份。")
        self.assertTrue(all(r["变化"] == "两轮相同" for r in by_index.values()))
        self.assertNotIn("Private", self.labels.read_text(encoding="utf-8-sig"))
        imported = _load_records(path)
        self.assertEqual((imported[0].identity_status, imported[0].review_status), ("unverified", "pending"))
        self.assertFalse(imported[0].review_notes or imported[0].verified_abstract)
        self.assertEqual((imported[1].relevance_status, imported[1].pdf_identity_status),
                         ("unscreened", "unverified"))
        del manifest["record_files_sha256"]
        report.write_text(json.dumps(manifest), encoding="utf-8")
        legacy = self.root / "legacy.csv"
        with network_blocked(), redirect_stdout(StringIO()) as messages:
            self.assertEqual(main([*args, str(legacy)]), 0)
        self.assertIn("只能核对条数", messages.getvalue())
        with legacy.open(encoding="utf-8-sig", newline="") as handle:
            self.assertTrue(all(not r["核对原因"] for r in csv.DictReader(handle)))

    def test_comparison_distinguishes_missing_new_and_changed_source_notices(self):
        from litsearch.candidate_diff import write_comparison
        old = {"source": "pubmed", "type": "retraction in", "pmid": "45"}
        new = {"source": "pubmed", "type": "retraction in", "pmid": "46"}
        def samples(items):
            return [Record(f"Test {i}", pmid=str(i), source_notices=links) for i, links in enumerate(items, 1)]
        a = samples([[], [old], [old], [old, new]])
        b = samples([[new], [], [new], [new, old, old]])
        counts = write_comparison(self.labels, a, b)
        self.assertEqual((counts["同编号有变化"], counts["两轮相同"]), (3, 1))
        with self.labels.open(encoding="utf-8-sig", newline="") as f:
            rows = list(csv.DictReader(f))
        self.assertEqual([r["变化字段"] for r in rows], [
            "来源通知（仅第二轮有）", "来源通知（仅第一轮有）", "来源通知（内容不同）", ""])
        self.assertTrue(all("版本提示" in row["核对原因"] for row in rows[:3]))

    def test_equal_bibliography_keeps_alerts_and_does_not_disclose_review_decisions(self):
        from litsearch.candidate_diff import write_comparison
        from litsearch.models import MERGED_AUTHOR_CONFLICT

        withdrawal = {"source": "pubmed", "type": "retraction in", "pmid": "45"}
        a, b = [[Record(f"Test {i}", pmid=str(i)) for i in range(1, 6)] for _ in range(2)]
        for batch in (a, b):
            batch[0].source_notices = [withdrawal]
        a[1].identity_status = "metadata_conflict"
        b[1].identity_status = "verified"
        a[2].review_status = "approved"
        b[2].review_status = "excluded_by_reviewer"
        a[2].review_notes = "Private decision"
        b[2].processing_warnings = ["Private unrelated warning"]
        a[3].processing_warnings = [MERGED_AUTHOR_CONFLICT]
        b[3].relevance_status = "document_type_check"
        b[4].identity_status = "verified_updates_unknown"
        counts = write_comparison(self.labels, a, b)
        self.assertEqual(counts["两轮相同"], 5)
        with self.labels.open(encoding="utf-8-sig", newline="") as handle:
            rows = list(csv.DictReader(handle))
        self.assertTrue(all(not row["变化字段"] for row in rows))
        reasons = [row["核对原因"] for row in rows]
        self.assertIn("两轮均有撤稿或撤回线索", reasons[0])
        self.assertIn("第一轮有题录冲突", reasons[1])
        self.assertEqual(reasons[2], "")
        self.assertIn("第一轮有题录冲突", reasons[3])
        self.assertIn("第二轮需核对文献类型", reasons[3])
        self.assertIn("第二轮缺少完整的更新信息", reasons[4])
        self.assertNotIn("Private", self.labels.read_text(encoding="utf-8-sig"))

    def test_cautions_do_not_hide_identifier_ambiguity_or_page_loss_information(self):
        from litsearch.candidate_diff import write_comparison

        rows = [Record("A", pmid="7", identity_status="publication_update"),
                Record("B", doi="10.1234/x", processing_warnings=[SOURCE_QUARANTINE]),
                Record("C", pmid="8", source_notices=[{"source": "pubmed", "type": "erratum for", "pmid": "2"}])]
        peers = [Record("A1", pmid="7"), Record("A2", pmid="7"), Record("C", pmid="8")]
        write_comparison(self.labels, rows, peers, withheld={"doi:10.1234/x"})
        with self.labels.open(encoding="utf-8-sig", newline="") as handle:
            items = {r["第一轮题名"]: r["核对原因"] for r in csv.DictReader(handle)}
        self.assertIn("无法一一对应", items["A"])
        self.assertIn("第一轮有出版变动线索", items["A"])
        self.assertIn("import_issues.csv", items["B"])
        self.assertIn("来源隔离", items["B"])
        self.assertIn("版本提示", items["C"])
        self.assertIn("第一轮有出版变动线索", items["C"])
        self.assertNotIn("撤稿", items["C"])

    def test_publication_type_caution_survives_metadata_reordering(self):
        from litsearch.candidate_diff import write_comparison

        old = Record("A", pmid="5", publication_types=["Article", " Retracted Publication "])
        new = Record("A", pmid="5", publication_types=old.publication_types[::-1])
        counts = write_comparison(self.labels, [old], [new])
        self.assertEqual(counts["两轮相同"], 1)
        with self.labels.open(encoding="utf-8-sig", newline="") as handle:
            row = next(csv.DictReader(handle))
        self.assertEqual(row["核对原因"], "两轮均有撤稿或撤回线索。")

    def test_comparisons_keep_overlong_pmids_separate_even_with_a_shared_source_id(self):
        from litsearch.candidate_diff import write_comparison, write_page_changes

        rows = [Record("Boundary", pmid="1" * 16), Record("No other key", pmid="2" * 17),
                Record("Source key", pmid="3" * 17, source_ids=["EuropePMC:AGR:AGR42"])]
        write_comparison(self.labels, rows, rows)
        write_page_changes(self.root, 2, rows, rows, rows, set())
        for path in (self.labels, self.root / "page_changes.csv"):
            with self.subTest(path=path.name), path.open(encoding="utf-8-sig", newline="") as handle:
                results = list(csv.DictReader(handle))
                self.assertEqual(Counter(r["变化"] for r in results), {"两轮相同": 1, "需核对编号": 4})
                paired = [(r["第一轮序号"], r["第二轮序号"]) for r in results if r["变化"] == "两轮相同"]
                self.assertEqual(paired, [("1", "1")])

    def test_comparison_uses_only_reciprocal_identifiers_preserving_ambiguous_rows(self):
        rows_a = [Record("ABC", doi="10.1234/part%23b"), Record("A", doi="10.1234/A", pmid="2"),
                  Record("B", doi="10.1234/b", pmid="3"),
                  Record("Same title", source_ids=["EuropePMC:AGR:AGR42", "unrelated:private-path"]),
                  Record("C", doi="10.1234/c", pmid="4"), Record("D", pmid="5"),
                  Record("E", pmid="6"), Record("F", pmid="6"), Record("G", pmcid="PMC7"),
                  Record("H", pmid="8", doi="bad id"), Record("@formula", pmid="9")]
        rows_b = [Record("ABC", doi="https://doi.org/10.1234/part%23B"),
                  Record("A", doi="10.1234/a", pmid="3"), Record("Same title"),
                  Record("C", doi="10.1234/c", pmid="24"), Record("D", pmid="5", doi="10.1234/d"),
                  Record("E", pmid="6"), Record("G", pmcid="PMC7", abstract="Do not export me"),
                  Record("H", pmid="8"), Record("@formula", pmid="9", review_status="approved")]
        folders = []
        for pos, data in enumerate((rows_a, rows_b)):
            folder = Path(self.make_run(f"comp{pos}", ["sensor"], data))
            write_records_json(folder / "literature_records.json", data)
            path = folder / "run_manifest.json"
            report = json.loads(path.read_bytes())
            report["counts"]["retained"] = len(data)
            path.write_text(json.dumps(report), encoding="utf-8")
            folders.extend(["--run", str(folder)])
        with network_blocked(), redirect_stdout(StringIO()) as log:
            self.assertEqual(main([*folders, "--compare-candidates", str(self.labels)]), 0)
        self.assertIn("只能核对条数", log.getvalue())
        self.assertNotIn("Do not export me", self.labels.read_text(encoding="utf-8-sig"))
        with self.labels.open(encoding="utf-8-sig", newline="") as f:
            rows = list(csv.DictReader(f))
        for field, n in (("第一轮序号", len(rows_a)), ("第二轮序号", len(rows_b))):
            self.assertEqual(sorted(int(r[field]) for r in rows if r[field]), list(range(1, n+1)))
        self.assertEqual(Counter(r["变化"] for r in rows), {
            "仅第一轮": 1, "仅第二轮": 1, "两轮相同": 1, "同编号有变化": 2, "需核对编号": 12,
        })
        self.assertEqual({r["第一轮题名"]: r["变化字段"] for r in rows if r["变化"] == "同编号有变化"},
                         {"D": "DOI", "G": "摘要"})
        unresolved = [r for r in rows if r["变化"] == "需核对编号"]
        self.assertTrue(all(r["核对原因"] for r in unresolved))
        missing = next(r for r in unresolved if r["第一轮题名"] == "Same title")
        self.assertIn("缺少", missing["核对原因"])
        self.assertEqual(missing["第一轮来源编号"], "EuropePMC:AGR:AGR42")
        self.assertNotIn("private-path", self.labels.read_text(encoding="utf-8-sig"))
        self.assertIn("格式", next(r for r in unresolved if r["第一轮题名"] == "H")["核对原因"])
        kept = next(r for r in rows if r["变化"] == "两轮相同")
        self.assertEqual(kept["第二轮题名"], "'@formula")

    def test_known_dois_reject_empty_malformed_and_tampered_inputs(self):
        folder = self.known_run("known-cases", [])
        known = self.root / "known.csv"
        args = ["--run", str(folder), "--known-dois", str(known), "--output", str(self.output)]
        for rows in ("DOI\n", "DOI\n10.1234/\n", "DOI,label\n10.1234/a,yes\n", "DOI\nnot a doi\n"):
            known.write_text(rows, encoding="utf-8")
            self.assertEqual(main(args), 1)
            self.assertFalse(self.output.exists())
        known.write_text("DOI\n10.1234/alpha\n", encoding="utf-8")
        for name in ("raw_records", "all_screened_records", "literature_records"):
            path = folder / (name + ".json")
            raw = path.read_bytes()
            self.assertIn(b"10.1234/", raw)
            path.write_bytes(raw.replace(b"10.1234/", b"10.4444/"))
            self.assertEqual(main(args), 1)
            self.assertFalse(self.output.exists())
            if name == "all_screened_records":
                self.assertEqual(main(["--run", str(folder), "--template", str(self.labels)]), 1)
                self.assertFalse(self.labels.exists())
            path.write_bytes(raw)
        self.assertEqual(main(args), 0)
        before = self.output.read_bytes()
        self.assertEqual(main(args), 1)
        self.assertEqual(self.output.read_bytes(), before)

    def test_incomplete_repeated_stale_or_invalid_labels_are_rejected(self):
        rows = self.template()
        for edits in (rows[:-1], rows + [rows[0]],
                      [{**rows[0], "题名": "Other paper"}, *rows[1:]],
                      [{**rows[0], "人工判断": "maybe"}, *rows[1:]]):
            self.assertNotEqual(self.score(edits), 0)
            self.assertFalse(self.output.exists())

    def test_no_overwrite_and_no_double_counting_an_identical_run(self):
        rows = self.template()
        raw = self.labels.read_bytes()
        self.assertNotEqual(main(["--run", self.two, "--template", str(self.labels)]), 0)
        self.assertEqual(self.labels.read_bytes(), raw)
        self.assertEqual(main(["--run", self.one, "--run", self.one, "--run", self.two,
                               "--labels", str(self.labels), "--output", str(self.output)]), 0)
        self.assertEqual(json.loads(self.output.read_bytes())["pooled"]["pending"], len(rows))
        self.assertNotEqual(self.score(rows), 0)

    def test_mismatched_run_or_topic_hash_cannot_produce_a_template(self):
        snapshot = Path(self.one) / "topic_snapshot.json"
        snapshot.write_text((Path(self.two) / snapshot.name).read_text(encoding="utf-8"), encoding="utf-8")
        self.assertNotEqual(main(["--run", self.one, "--template", str(self.labels)]), 0)
        self.assertFalse(self.labels.exists())
