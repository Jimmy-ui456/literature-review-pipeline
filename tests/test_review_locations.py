"""Review diagnostics refer to the entered order, including empty files."""
from copy import deepcopy
import hashlib
import json
from pathlib import Path
import tempfile
import unittest

from litsearch import cli, evidence
from litsearch.models import Record
from litsearch.outputs import write_records_json
from litsearch.topics import keyword_topic
from scripts.run_synthetic_demo import network_blocked
from tests import enter_context


class ReviewLocationTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(enter_context(self, tempfile.TemporaryDirectory()))
        enter_context(self, network_blocked())
        self.topic = keyword_topic(["optical"])
        self.records = [
            Record(title=f"Optical measurement {i}", doi=f"10.1234/review-{i}",
                   abstract="Optical detection improved repeatability in the test.")
            for i in range(3)
        ]
        self.template = evidence.review_template(self.records, self.topic)
        self.rows = self.template["decisions"]

    def parts(self, *groups):
        paths = []
        for i, group in enumerate(groups):
            path = self.root / f"private-{i}.json"
            path.write_text(json.dumps(dict(self.template, decisions=group)), encoding="utf8")
            paths.append(str(path))
        return paths

    def apply_file(self, reports):
        payload, audit = cli._load_reviews(self.parts(self.rows), self.topic)
        return cli._apply_reviews(self.records[::-1], self.topic, payload, audit, reports)

    def arguments(self, files):
        source = self.root / "source.json"
        write_records_json(source, self.records)
        target = self.root / "out"
        args = ["--from-json", str(source), "--keyword", "optical", "--out-dir", str(target),
                "--cache-dir", str(self.root / "cache"), "--pdf-dir", str(self.root / "pdf"),
                "--skip-download", "--skip-pdf-extraction"]
        for path in files:
            args.extend(("--review-decisions", path))
        parser = cli.build_parser()
        parsed = parser.parse_args(args)
        cli._validate_args(parser, parsed)
        return target, parsed

    def test_error_after_merge_uses_file_order_and_local_offset(self):
        self.rows[0].update(decision="exclude", reason="private")
        files = self.parts(self.rows[1:2], [], [self.rows[2], self.rows[0]])
        target, parsed = self.arguments(files)
        with self.assertRaisesRegex(ValueError, "第 3 份审阅文件.*第 2 条决定.*reviewer") as error:
            cli.run(parsed)
        self.assertNotIn("private", str(error.exception))
        self.assertFalse((target / "review_ready.json").exists())
        self.assertEqual(json.loads((target / "run_manifest.json").read_bytes())["status"], "failed")

    def test_unknown_duplicate_key_is_not_echoed_in_failure_events(self):
        files = self.parts([], [])
        Path(files[-1]).write_text(r'{"private-name": 1, "priva\u0074e-name": 2}', encoding="utf8")
        target, parsed = self.arguments(files)
        with self.assertRaisesRegex(ValueError, "第 2 份审阅文件.*重复字段") as error:
            cli.run(parsed)
        events = (target / "events.jsonl").read_text(encoding="utf8")
        self.assertIn("重复字段", events)
        self.assertNotIn("private-name", events)
        self.assertNotIn("private-name", str(error.exception))

    def test_initial_validation_identifies_the_later_file_and_entry(self):
        for row, issue in ((self.rows[0], "重复"), (None, "对象数组"),
                           ({"decision": "private"}, "pending"), ({"decision": "pending"}, "记录标识")):
            with self.subTest(issue=issue):
                files = self.parts([self.rows[0]], [self.rows[1], row])
                with self.assertRaisesRegex(ValueError, "第 2 份审阅文件.*第 2 条决定.*" + issue) as error:
                    cli._load_reviews(files, self.topic)
                self.assertNotIn("private", str(error.exception))

    def test_claim_offset_and_late_failure_leave_no_partial_approval(self):
        for record in self.records:
            record.identity_status = "verified"
            record.verified_abstract = record.abstract
            evidence.build_evidence_cards(record, self.topic)
        for index in (0, 2):
            claim = {"text": "The test was repeatable.", "kind": "qualitative",
                     "evidence_ids": [self.records[index].evidence[0]["id"]]}
            self.rows[index].update(decision="include", reviewer="private", reason="private", claims=[claim])
        self.rows[2]["claims"].append(dict(self.rows[2]["claims"][0], kind="private"))
        reports = []
        with self.assertRaisesRegex(ValueError, "第 1 份审阅文件.*第 3 条决定.*第 2 条结论.*claim.kind") as error:
            self.apply_file(reports)
        self.assertNotIn("private", str(error.exception))
        self.assertEqual(reports, [])
        self.assertTrue(all(r.review_status == "pending" for r in self.records))
        with self.assertRaises(ValueError) as direct:
            evidence.apply_review_decisions(self.records, self.topic, payload=self.template)
        self.assertEqual(str(direct.exception), "claim.kind 必须为 qualitative/quantitative")
        copied = deepcopy(direct.exception)
        self.assertEqual(str(copied), str(direct.exception))
        self.assertEqual(str(copied.in_file(1)), str(error.exception))

    def test_repeated_claim_and_invalid_context_point_to_the_actual_fields(self):
        record = self.records[1]
        record.identity_status = "verified"
        record.verified_abstract = record.abstract
        evidence.build_evidence_cards(record, self.topic)
        claim = {"text": "Detection improved.", "kind": "qualitative", "evidence_ids": [record.evidence[0]["id"]]}
        self.rows[1].update(decision="include", reviewer="private", reason="private", claims=[claim, claim.copy()])
        with self.assertRaisesRegex(ValueError, "第 2 条决定.*第 2 条结论.*重复"):
            self.apply_file([])
        context = dict.fromkeys(evidence._REVIEW_CONTEXT_FIELDS, "not_reported")
        context.update(metric="other", unit="   ", limitations=False)
        del context["value"]
        self.rows[1]["claims"][1].update(kind="quantitative", context=context)
        with self.assertRaisesRegex(ValueError, "第 2 条决定.*第 2 条结论.*value, unit, limitations") as error:
            self.apply_file([])
        self.assertNotIn("metric", str(error.exception))
        self.assertNotIn("private", str(error.exception))

    def test_success_keeps_canonical_input_and_audit_unchanged(self):
        self.rows[1].update(decision="exclude", reviewer="reader", reason="outside scope")
        groups = [self.rows[2:], [], self.rows[:2]]
        expected = deepcopy(dict(self.template, decisions=self.rows[2:] + self.rows[:2]))
        payload, audit = cli._load_reviews(self.parts(*groups), self.topic)
        self.assertEqual(cli._apply_reviews(self.records, self.topic, payload, audit, []), [])
        self.assertEqual(self.records[1].review_status, "excluded_by_reviewer")
        self.assertEqual(payload, expected)
        self.assertEqual([p["decisions"] for p in audit["parts"]], [1, 0, 2])
        canonical = json.dumps(expected, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        self.assertEqual(audit["canonical_json_sha256"], hashlib.sha256(canonical.encode()).hexdigest())
