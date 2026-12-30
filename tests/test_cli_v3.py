import hashlib
import json
import re
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event
from unittest.mock import patch

from litsearch.cli import _validate_args, _verify_candidates, build_parser, run
from litsearch.evidence import build_evidence_cards, review_template
from litsearch.models import AuditEvent, Record
from litsearch.outputs import write_records_json
from litsearch.topics import load_topic


class VerificationSchedulingTests(unittest.TestCase):
    def test_limited_tasks_emit_candidate_order_even_if_the_first_one_stalls(self):
        records = [Record(f"row-{i}", pmid=str(i + 1)) for i in range(200)]
        second = Event()
        submitted = []
        events = []

        class CountingPool(ThreadPoolExecutor):
            def submit(self, fn, *args, **kwargs):
                submitted.append(1)
                return super().submit(fn, *args, **kwargs)

        def verify(record, store):
            if record is records[0]:
                self.assertTrue(second.wait(timeout=5))
            else:
                second.set()
            return [AuditEvent("identity", "skipped", record.title)]

        with patch("litsearch.cli.ThreadPoolExecutor", CountingPool), \
                patch("litsearch.cli.verify_record", side_effect=verify):
            _verify_candidates(records, None, 3, events)
        self.assertLessEqual(len(submitted), 3)
        self.assertEqual([e.message for e in events], [r.title for r in records])

    def test_no_identity_still_receives_an_audit_without_a_thread_pool(self):
        records = [Record("one"), Record("two")]
        events = []
        with patch("litsearch.cli.ThreadPoolExecutor", side_effect=AssertionError("unnecessary pool")):
            _verify_candidates(records, None, 2, events)
        self.assertEqual([e.status for e in events], ["skipped", "skipped"])
        self.assertTrue(all(r.identity_status == "unverified" for r in records))

    def test_worker_failure_does_not_queue_the_entire_corpus(self):
        records = [Record(f"row-{i}", pmid=str(i + 1)) for i in range(200)]
        events = []
        with patch("litsearch.cli.verify_record", side_effect=RuntimeError("scheduler failure")) as verify:
            with self.assertRaisesRegex(RuntimeError, "scheduler failure"):
                _verify_candidates(records, None, 3, events)
        self.assertLessEqual(verify.call_count, 3)
        self.assertFalse(events)


class CliIntegrationTests(unittest.TestCase):
    def args(self, root: Path, extra: list[str] | None = None):
        parser = build_parser()
        args = parser.parse_args(["--out-dir", str(root / "output"), "--cache-dir", str(root / "cache"),
                                  "--pdf-dir", str(root / "pdfs"), "--skip-pdf-extraction", *(extra or [])])
        _validate_args(parser, args)
        return args

    def overview(self, out: Path) -> str:
        summary = json.loads((out / "run_manifest.json").read_bytes())
        self.assertEqual(summary["overview_file"], "review_overview.html")
        doc = (out / summary["overview_file"]).read_text(encoding="utf-8")
        self.assertNotRegex(doc.lower(), r"<script|<img|<iframe|<form|\bsrc=|https?://")
        self.assertIn("Content-Security-Policy", doc)
        self.assertNotIn(str(out.parent), doc)
        links = re.findall(r'href="([^"]+)"', doc)
        self.assertIn("review_queue.csv", links)
        self.assertIn("review_ready.json", links)
        for file in links:
            self.assertRegex(file, r"^[a-z0-9_.-]+$")
            self.assertTrue((out / file).is_file(), file)
        return doc

    def test_offline_overview_uses_only_escaped_topic_and_local_aggregate_data(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "input.json"
            write_records_json(source, [Record("Private sample title", abstract="Private notes not for overview")])
            args = self.args(root, ["--from-json", str(source), "--keyword", "<script>probe</script>"])
            with patch("litsearch.cli.HttpClient", side_effect=AssertionError("unexpected network")):
                result = run(args)
            doc = self.overview(root / "output")
            self.assertEqual(result["overview_file"], "review_overview.html")
            self.assertIn("&lt;script&gt;probe&lt;/script&gt;", doc)
            self.assertNotIn("Private", doc)
            self.assertIn("record_hash", doc)
            self.assertIn("record_key", doc)
            self.assertIn("review_warning", doc)
            self.assertIn("顺序", doc)
            self.assertNotIn("query_coverage.csv", doc)
            self.assertNotIn("import_issues.csv", doc)
            self.assertIn("目前没有通过人工审核的记录", doc)

    def test_offline_default_never_contacts_network_or_trusts_imported_verification(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "input.json"
            write_records_json(source, [Record(title="Metabolic engineering for pantothenate production in Escherichia coli",
                                               doi="10.1234/unproven", identity_status="verified", review_status="approved")])
            args = self.args(root, ["--from-json", str(source), "--reuse-derived-fields"])
            with patch("litsearch.cli.HttpClient", side_effect=AssertionError("offline client constructed")), \
                    patch("litsearch.net.HttpClient.get_json", side_effect=AssertionError("unexpected network")):
                result = run(args)
            self.assertEqual(result["review_ready"], 0)
            self.assertEqual(result["by_source"], {})
            self.assertEqual(result["identity_verified"], 0)
            self.assertEqual(json.loads((root / "output/review_ready.json").read_text()), [])
            self.assertTrue((root / "output/all_screened_records.json").exists())
            self.assertEqual((root / "output/review_references.ris").read_text(encoding="utf-8"), "")

    def test_retracted_article_is_audited_without_becoming_a_reading_candidate(self):
        import csv

        def verify(row, store):
            self.assertEqual(row.doi, "10.1234/flagged")
            row.identity_status = "retracted"
            row.identity_checks = [{"source": "crossref_updates", "status": "checked",
                                    "notice_dois": ["10.1234/retraction"], "notice_types": ["retraction"]}]
            return [AuditEvent("identity", "rejected", "retracted")]

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "input.json"
            write_records_json(source, [Record("RETRACTED: Optical sensors", doi="10.1234/flagged"),
                                        Record("RETRACTED: Out of scope", doi="10.1234/other")])
            args = self.args(root, ["--from-json", str(source), "--keyword", "optical"])
            with patch("litsearch.cli.verify_record", side_effect=verify) as mock_verify:
                result = run(args)
            mock_verify.assert_called_once()
            self.assertEqual((result["retained"], result["review_ready"]), (0, 0))
            out = root / "output"
            self.assertEqual(json.loads((out / "literature_records.json").read_bytes()), [])
            with (out / "review_queue.csv").open(encoding="utf-8-sig", newline="") as fp:
                first, second = csv.DictReader(fp)
            self.assertEqual((first["建议操作"], first["更新通知DOI"], first["保留为候选"]),
                             ("暂停引用", "10.1234/retraction", "否"))
            self.assertEqual(second["建议操作"], "抽查未保留记录")
            self.assertIn("暂停引用", self.overview(out))

    def test_failed_updates_are_retried_only_when_online_and_rejections_reach_the_queue(self):
        import csv

        title, doi = "Optical sensor calibration", "10.1234/optical"
        replies = [{"message": {"DOI": doi, "title": [title]}},
                   {"message": {"total-results": "bad", "items": []}},
                   {"hitCount": 0, "resultList": {"result": []}},
                   {"message": {"total-results": 1, "items": [
                       {"DOI": "10.1234/notice", "update-to": [{"DOI": doi, "type": "retraction"}]}]}}]
        with tempfile.TemporaryDirectory() as directory, patch(
                "litsearch.net.HttpClient.get_json", side_effect=replies) as get:
            root = Path(directory)
            source = root / "input.json"
            write_records_json(source, [Record(title, doi=doi)])
            for name, requests, repairs, status, action in (
                    ("before", 3, 0, "verified_updates_unknown", "补查撤稿和更正"),
                    ("offline", 0, 0, "verified_updates_unknown", "补查撤稿和更正"),
                    ("after", 1, 1, "retracted", "暂停引用"),
                    ("reuse", 0, 0, "retracted", "暂停引用")):
                out = root / name
                extra = ["--from-json", str(source), "--keyword", "optical", "--out-dir", str(out)]
                if name != "offline":
                    extra.append("--verify-online")
                with self.subTest(name=name):
                    self.assertEqual(run(self.args(root, extra))["review_ready"], 0)
                    self.assertEqual(json.loads((out / "review_ready.json").read_bytes()), [])
                    manifest = json.loads((out / "run_manifest.json").read_bytes())
                    self.assertEqual(manifest["metadata_cache"]["network"], requests)
                    self.assertEqual(manifest["metadata_cache"]["incomplete_rechecks"], repairs)
                    with (out / "review_queue.csv").open(encoding="utf-8-sig", newline="") as fp:
                        row, = csv.DictReader(fp)
                    self.assertEqual((row["身份核验"], row["建议操作"]), (status, action))
                    overview = self.overview(out)
                    if status == "verified_updates_unknown":
                        self.assertIn("核验待查项", overview)
                        self.assertEqual(row["核验待查项"], "Crossref 撤稿和更正（返回内容异常）")
                    self.assertEqual("对 1 个异常空结果发起补查" in overview, name == "after")
                    if status == "retracted":
                        self.assertEqual(row["更新通知DOI"], "10.1234/notice")
                        self.assertEqual(row["核验待查项"], "")
            self.assertEqual(get.call_count, 4)
            self.assertEqual(get.call_args_list[1], get.call_args_list[-1])

    def test_offline_manifest_hashes_the_input_that_was_parsed(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "input.json"
            raw = '{"records":[{"title":"Article"}]}\r\n'.encode("utf-8-sig")
            source.write_bytes(raw)
            convert = Record.from_dict

            def replace_after_read(item):
                source.write_bytes(b"[]")
                return convert(item)

            with patch.object(Record, "from_dict", side_effect=replace_after_read):
                result = run(self.args(root, ["--from-json", str(source)]))
            self.assertEqual(result["raw"], 1)
            manifest = json.loads((root / "output/run_manifest.json").read_bytes())
            self.assertEqual(manifest["input"]["sha256"], hashlib.sha256(raw).hexdigest())

    def test_large_title_index_is_written_once_and_bound_to_the_manifest(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "input.json"
            rows = [Record("Editorial", doi=f"10.1000/{i}") for i in range(5)]
            rows.append(Record("Another title"))
            write_records_json(source, rows)
            with patch("litsearch.core._EXPANDED_LINK_LIMIT", 12):
                counts = run(self.args(root, ["--from-json", str(source)]))
            self.assertEqual(counts["deduplicated"], len(rows))
            out = root / "output"
            info = json.loads((out / "run_manifest.json").read_bytes())["shared_titles"]
            index = (out / info["file"]).read_bytes()
            self.assertEqual(info["sha256"], hashlib.sha256(index).hexdigest())
            self.assertEqual(info["groups"], 1)
            groups = json.loads(index)
            ref, = groups
            self.assertEqual(groups[ref]["key_counts"], {f"doi:10.1000/{i}": 1 for i in range(5)})
            for row in json.loads((out / "all_screened_records.json").read_bytes()):
                self.assertEqual(row["duplicate_keys"], [ref] if row["title"] == "Editorial" else [])

    def test_review_preselection_rejects_duplicate_json_fields_before_verification(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "input.json"
            review = root / "review.json"
            rec = Record(title="Synthetic low-relevance review preselection", doi="10.1234/preselection")
            write_records_json(source, [rec])
            raw = json.dumps(review_template([rec], load_topic()))
            review.write_text(raw.replace('"decision": "pending"', '"decision": "exclude", "decision": "include"'),
                              encoding="utf-8-sig")
            args = self.args(root, ["--from-json", str(source), "--verify-online", "--review-decisions", str(review)])
            with patch("litsearch.cli.verify_record", return_value=[]) as verify, \
                 patch("litsearch.net.HttpClient.get_json", side_effect=AssertionError("unexpected network")):
                with self.assertRaisesRegex(ValueError, "重复字段.*decision"):
                    run(args)
            verify.assert_not_called()

    def test_review_parts_round_trip_with_one_pending_and_one_explicit_exclusion(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "input.json"
            records = [Record(title=f"Optical instrument {n}", doi=f"10.1234/part-{n}") for n in range(5)]
            write_records_json(source, records)
            args = self.args(root, ["--from-json", str(source)])
            with patch("litsearch.evidence._TEMPLATE_TARGET_BYTES", 750, create=True):
                run(args)
            out = root / "output"
            files = sorted(out.glob("review_decisions*.template.json"))
            self.assertGreater(len(files), 1)
            self.assertFalse((out / "review_decisions.template.json").exists())
            manifest = json.loads((out / "run_manifest.json").read_bytes())
            self.assertEqual([item["file"] for item in manifest["review_templates"]], [p.name for p in files])
            overview = self.overview(out)
            self.assertNotIn("review_decisions.template.json", overview)
            for part in files:
                self.assertIn(f'href="{part.name}"', overview)
            merged = []
            extra = ["--from-json", str(source)]
            for i, (f, meta) in enumerate(zip(files, manifest["review_templates"])):
                self.assertLessEqual(f.stat().st_size, 750)
                contents = json.loads(f.read_bytes())
                self.assertEqual(meta["decisions"], len(contents["decisions"]))
                merged += contents["decisions"]
                if not i:
                    contents["decisions"][0].update(decision="exclude", reviewer="Tester", reason="Synthetic")
                reviewed = root / f"batch-{i}.json"
                reviewed.write_text(json.dumps(contents), encoding="utf-8-sig")
                extra += ["--review-decisions", str(reviewed)]
            self.assertEqual(len(merged), 5)
            self.assertEqual(len({d["record_key"] for d in merged}), 5)
            args = self.args(root, [*extra, "--out-dir", str(root / "reviewed")])
            self.assertEqual(run(args)["review_ready"], 0)
            manifest = json.loads((root / "reviewed/run_manifest.json").read_bytes())
            self.assertEqual(manifest["review_input"]["decisions"], 5)
            self.assertEqual(len(manifest["review_input"]["parts"]), len(files))
            saved = json.loads((root / "reviewed/all_screened_records.json").read_bytes())
            self.assertEqual([r["review_status"] for r in saved].count("excluded_by_reviewer"), 1)
            self.assertEqual([r["review_status"] for r in saved].count("pending"), 4)

    def test_overlapping_or_mixed_topic_batches_fail_before_verification(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "input.json"
            rec = Record(title="Synthetic optical resolution", doi="10.1234/review-overlap")
            write_records_json(source, [rec])
            a, b = root / "a.json", root / "b.json"
            payload = review_template([rec], load_topic())
            a.write_text(json.dumps(payload), encoding="utf-8")
            for i, reason in enumerate(("重复", "课题", "重复字段")):
                with self.subTest(reason=reason):
                    if i == 1:
                        payload["topic_hash"] = "a" * 64
                    raw = json.dumps(payload)
                    if i == 2:
                        raw = raw.replace('"decision":', '"decision": "include", "decision":')
                    b.write_text(raw, encoding="utf-8")
                    args = self.args(root, ["--from-json", str(source), "--verify-online",
                                           "--review-decisions", str(a), "--review-decisions", str(b),
                                           "--out-dir", str(root / f"checked-{i}")])
                    with patch("litsearch.cli._verify_candidates") as verify:
                        with self.assertRaisesRegex(ValueError, reason):
                            run(args)
                        verify.assert_not_called()
                    self.assertFalse((Path(args.out_dir) / "review_ready.json").exists())

    def test_review_uses_one_snapshot_even_when_the_file_changes_during_verification(self):
        topic = load_topic()
        for initial_label, replacement_label in (("exclude", "include"), ("include", "exclude")):
            with self.subTest(initial=initial_label), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                source, review = root / "input.json", root / "review.json"
                rec = Record(title="Metabolic engineering for pantothenate production in Escherichia coli",
                             doi="10.1234/synthetic-review-snapshot",
                             abstract="Engineered Escherichia coli produced pantothenate under synthetic test conditions.")
                write_records_json(source, [rec])
                rec.identity_status, rec.verified_abstract = "verified", rec.abstract
                build_evidence_cards(rec, topic)
                payload = review_template([rec], topic)
                decision = payload["decisions"][0]
                decision.update(decision=initial_label, reviewer="Synthetic reviewer", reason="Synthetic fixture test",
                                claims=[{"kind": "qualitative", "text": "The strain produced pantothenate.",
                                         "evidence_ids": [rec.evidence[0]["id"]]}])
                review.write_text(json.dumps(payload), encoding="utf-8-sig")
                initial_hash = hashlib.sha256(json.dumps(
                    payload, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()
                original_open = Path.open
                review_reads = []

                def tracked_open(path, mode="r", *args, **kwargs):
                    if path == review and "r" in mode:
                        review_reads.append(path)
                    return original_open(path, mode, *args, **kwargs)

                def verify(record, _store):
                    record.identity_status, record.verified_abstract = "verified", record.abstract
                    decision["decision"] = replacement_label
                    review.write_text(json.dumps(payload), encoding="utf-8-sig")
                    return []

                args = self.args(root, ["--from-json", str(source), "--review-decisions", str(review)])
                with patch.object(Path, "open", autospec=True, side_effect=tracked_open), \
                     patch("litsearch.cli.verify_record", side_effect=verify) as verification, \
                     patch("litsearch.net.HttpClient.get_json", side_effect=AssertionError("unexpected network")):
                    counts = run(args)
                verification.assert_called_once()
                self.assertEqual(counts["review_ready"], int(initial_label == "include"))
                manifest = json.loads((root / "output/run_manifest.json").read_bytes())
                self.assertEqual(manifest["review_input"], {"decisions": 1, "canonical_json_sha256": initial_hash})
                self.assertEqual(manifest["review_queue"]["by_action"],
                                 {"approved" if initial_label == "include" else "excluded": 1})
                self.assertTrue((root / "output/review_queue.csv").is_file())
                self.assertEqual(review_reads, [review])
                self.assertEqual(json.loads(review.read_text(encoding="utf-8-sig"))["decisions"][0]["decision"],
                                 replacement_label)

    def test_invalid_first_review_snapshot_fails_before_verification(self):
        for invalid in ("null", '{"schema_version":', json.dumps({
            "schema_version": 1, "topic_hash": load_topic().fingerprint,
            "decisions": [{"decision": "invalid"}],
        })):
            with self.subTest(invalid=invalid), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                source, review = root / "input.json", root / "review.json"
                write_records_json(source, [Record(
                    title="Metabolic engineering for pantothenate production in Escherichia coli",
                    doi="10.1234/synthetic-invalid-review",
                )])
                review.write_text(invalid, encoding="utf-8")
                args = self.args(root, ["--from-json", str(source), "--verify-online", "--review-decisions", str(review)])
                with patch("litsearch.cli.verify_record") as verify, \
                     patch("litsearch.net.HttpClient.get_json", side_effect=AssertionError("unexpected network")):
                    with self.assertRaises(ValueError):
                        run(args)
                verify.assert_not_called()

    def test_failure_preserves_partial_raw_data_and_failed_manifest(self):
        def partial(*args, **kwargs):
            kwargs["on_batch"]([Record(title="received before failure", doi="10.1234/one")])
            raise RuntimeError("simulated second-page failure")
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            args = self.args(root, ["--source", "europepmc", "--source", "pubmed", "--email", "a@example.org"])
            with (
                patch("litsearch.cli.fetch_europepmc", side_effect=partial),
                patch("litsearch.cli.fetch_pubmed") as later_source,
                self.assertRaises(RuntimeError),
            ):
                run(args)
            later_source.assert_not_called()
            self.assertEqual(len(json.loads((root / "output/raw_records.json").read_text())), 1)
            manifest = json.loads((root / "output/run_manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(manifest["status"], "failed")
            self.assertEqual(manifest["counts"]["raw_before_failure"], 1)
            self.assertEqual(manifest["counts"]["by_source"], {"europepmc": 1})

    def test_search_only_checkpoints_new_rows_and_compacts_on_interruption(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            output = root / "output"
            rows = [Record(title=f"合成记录 {i}\n[原文]", source_ids=[str(i)]) for i in range(6)]
            saved = []

            def interrupted(*args, on_batch, **kwargs):
                on_batch([])
                for i in range(0, len(rows), 2):
                    on_batch(rows[i:i + 2])
                    batches = sorted(output.glob("raw_records.batch-*.json"))
                    self.assertEqual(len(batches), i // 2 + 1)
                    saved.append(json.loads(batches[-1].read_bytes()))
                raise KeyboardInterrupt

            with patch("litsearch.cli.fetch_europepmc", side_effect=interrupted), \
                    self.assertRaises(KeyboardInterrupt):
                run(self.args(root))
            self.assertEqual(saved, [[r.to_dict() for r in rows[i:i+2]] for i in range(0, 6, 2)])
            self.assertEqual(json.loads((output / "raw_records.json").read_bytes()), [r.to_dict() for r in rows])
            self.assertFalse(list(output.glob("raw_records.batch-*.json")))
            manifest = json.loads((output / "run_manifest.json").read_bytes())
            self.assertEqual(manifest["status"], "failed")
            self.assertEqual(manifest["counts"]["raw_before_failure"], 6)
            self.assertEqual(manifest["counts"]["by_source"], {"europepmc": 6})

    def test_checkpoint_io_failure_cannot_be_ignored_as_partial_source(self):
        def two_batches(*args, on_batch, **kwargs):
            on_batch([Record(title="Already saved")])
            on_batch([Record(title="Unsaved")])

        def write(path, rows, **options):
            if path.name == "raw_records.batch-000002.json":
                raise OSError("simulated checkpoint failure")
            return write_records_json(path, rows, **options)

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            args = self.args(root, ["--source", "europepmc", "--source", "pubmed",
                                    "--email", "a@example.org", "--allow-partial-sources"])
            with patch("litsearch.cli.fetch_europepmc", side_effect=two_batches), \
                    patch("litsearch.cli.fetch_pubmed") as later, \
                    patch("litsearch.outputs.write_records_json", side_effect=write), \
                    self.assertRaisesRegex(OSError, "simulated checkpoint failure"):
                run(args)
            later.assert_not_called()
            output = root / "output"
            self.assertEqual([r["title"] for r in json.loads((output / "raw_records.json").read_bytes())],
                             ["Already saved"])
            self.assertEqual(json.loads((output / "run_manifest.json").read_bytes())["status"], "failed")

    def test_epmc_changed_hitcount_preserves_checkpoint_and_failed_event(self):
        first = [{"id": str(index), "source": "MED", "title": f"First page {index}"}
                 for index in range(1, 101)]
        for next_total, second in ((99, []), (102, [{"id": "101", "source": "MED", "title": "Second page"}])):
            with self.subTest(next_total=next_total), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                pages = [({"hitCount": 101, "nextCursorMark": "next", "resultList": {"result": first}}, {}),
                         ({"hitCount": next_total, "nextCursorMark": "later", "resultList": {"result": second}}, {})]
                with patch("litsearch.cli.MetadataStore.get", side_effect=pages) as get, \
                        patch("litsearch.net.HttpClient.get_json", side_effect=AssertionError("unexpected network")), \
                        self.assertRaises(RuntimeError):
                    run(self.args(root, ["--source", "europepmc", "--search-max", "200"]))
                self.assertEqual(get.call_count, 2)
                records = json.loads((root / "output/raw_records.json").read_text(encoding="utf-8"))
                self.assertEqual(len(records), 100)
                self.assertEqual({record["title"] for record in records}, {row["title"] for row in first})
                manifest = json.loads((root / "output/run_manifest.json").read_text(encoding="utf-8"))
                self.assertEqual(manifest["status"], "failed")
                self.assertEqual(manifest["counts"]["raw_before_failure"], 100)
                self.assertEqual(manifest["counts"]["by_source"], {"europepmc": 100})
                events = [json.loads(line) for line in (root / "output/events.jsonl").read_text(encoding="utf-8").splitlines()]
                coverage = [event for event in events if event["stage"] == "search_coverage"]
                self.assertEqual(len(coverage), 1)
                self.assertEqual(coverage[0]["status"], "failed")
                self.assertIn(f"initial=101; current={next_total}; retrieved=100", coverage[0]["message"])
                self.assertFalse(any(event["source"] == "europepmc" and event["status"] == "success" for event in events))

    def test_pubmed_failure_keeps_partial_checkpoint_and_id_diagnostic(self):
        def partial_pubmed(*args, **kwargs):
            kwargs["on_batch"]([Record(title="received PMID 1", doi="10.1234/one", pmid="1")])
            kwargs["events"].append(AuditEvent("efetch_coverage", "failed",
                                                '{"requested":["1","2"],"received":["1"],"missing":["2"]}',
                                                source="pubmed"))
            raise ValueError('PubMed efetch batch is incomplete: missing ["2"]')

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with patch("litsearch.cli.fetch_pubmed", side_effect=partial_pubmed), self.assertRaises(RuntimeError):
                run(self.args(root, ["--source", "pubmed", "--email", "a@example.org"]))
            self.assertEqual(len(json.loads((root / "output/raw_records.json").read_text())), 1)
            events = (root / "output/events.jsonl").read_text(encoding="utf-8")
            self.assertIn('missing', events)
            self.assertIn('2', events)

    def test_partial_source_counts_survive_with_successful_source(self):
        def partial(*args, **kwargs):
            kwargs["on_batch"]([Record(title="Partial search result", doi="10.1234/one")])
            raise RuntimeError("simulated second-page failure")

        def success(*args, **kwargs):
            kwargs["on_batch"]([Record(title="Complete search result", doi="10.1234/two")])

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            args = self.args(root, ["--allow-partial-sources", "--source", "europepmc",
                                    "--source", "pubmed", "--email", "a@example.org"])
            with (
                patch("litsearch.cli.fetch_europepmc", side_effect=partial),
                patch("litsearch.cli.fetch_pubmed", side_effect=success),
            ):
                result = run(args)
            self.assertEqual(result["status"], "completed_with_warnings")
            self.assertEqual(result["raw"], 2)
            self.assertEqual(result["by_source"], {"europepmc": 1, "pubmed": 1})
            events = [json.loads(line) for line in (root / "output/events.jsonl").read_text(encoding="utf-8").splitlines()]
            search = [event for event in events if event["stage"] == "search" and event["source"] == "europepmc"]
            self.assertEqual([(event["status"], event["message"]) for event in search],
                             [("failed", "RuntimeError: simulated second-page failure")])

    def test_all_sources_failed_not_completed_even_with_partial_allowed(self):
        def partial(*args, **kwargs):
            kwargs["on_batch"]([Record(title="Partial search result", doi="10.1234/one")])
            raise RuntimeError("simulated second-page failure")

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            args = self.args(root, ["--allow-partial-sources", "--source", "europepmc",
                                    "--source", "pubmed", "--email", "a@example.org"])
            with (
                patch("litsearch.cli.fetch_europepmc", side_effect=partial),
                patch("litsearch.cli.fetch_pubmed", side_effect=RuntimeError("unavailable")),
                self.assertRaisesRegex(RuntimeError, "全部"),
            ):
                run(args)
            manifest = json.loads((root / "output/run_manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(manifest["status"], "failed")
            self.assertEqual(manifest["counts"], {"raw_before_failure": 1, "by_source": {"europepmc": 1}})

    def test_truncated_search_is_visible_in_status(self):
        def capped(*args, **kwargs):
            kwargs["events"].append(AuditEvent("search_coverage", "truncated", "budget reached"))
            return []
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with patch("litsearch.cli.fetch_europepmc", side_effect=capped):
                result = run(self.args(root))
            self.assertEqual(result["status"], "completed_with_warnings")

    def test_xlsx_failure_is_non_success_not_silent_degradation(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "input.json"
            source.write_text("[]")
            with patch("litsearch.outputs._write_workbook", side_effect=OSError("locked")), self.assertRaises(RuntimeError):
                run(self.args(root, ["--from-json", str(source)]))
            self.assertEqual(json.loads((root / "output/run_manifest.json").read_text(encoding="utf-8"))["status"], "failed")


if __name__ == "__main__":
    unittest.main()
