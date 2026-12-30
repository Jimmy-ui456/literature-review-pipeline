"""Execute a checked saved search only in the mode chosen at the CLI."""
from __future__ import annotations

import contextlib
import io
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from litsearch import discovery
from litsearch.topics import keyword_topic
from tests.synthesis_fixture import read, save


class SavedPlanTests(unittest.TestCase):
    @staticmethod
    def plan():
        return discovery.build_plan(keyword_topic(["machine learning"]), [], [{"doi": "10.1234/synthetic"}],
                                    discovery.Budgets(page_size=10, depth=1), sources=["crossref", "dblp"])

    def test_saved_plan_is_offline_by_default_and_input_is_unchanged(self):
        with tempfile.TemporaryDirectory() as tmp, patch("litsearch.discovery.HttpClient") as client:
            root = Path(tmp)
            path = save(root / "search plan.json", self.plan())
            before = path.read_bytes()
            output = root / "work"
            with contextlib.redirect_stdout(io.StringIO()):
                code = discovery.main(["--from-plan", str(path), "--out-dir", str(output)])
            self.assertEqual(code, 0)
            client.assert_not_called()
            self.assertEqual(read(output / "plan.json"), self.plan())
            self.assertEqual(read(output / "discovery.json")["status"], "offline_plan")
            self.assertEqual(before, path.read_bytes())

    def test_untrusted_or_invalid_plans_never_start_network_access(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = root / "plan.json"
            good = self.plan()
            invalid = {**good, "crossref_queries": ["different"]}
            save(path, invalid)
            with patch("litsearch.discovery.HttpClient") as client, contextlib.redirect_stderr(io.StringIO()):
                base = ["--from-plan", str(path), "--out-dir", str(root / "online"), "--online"]
                self.assertEqual(discovery.main(base), 1)
                save(path, good)
                for args in (["--source", "doaj"], ["--max-pages", "1"], ["--keyword", "test"],
                             ["--retry-failed", str(root)], ["--replay", str(root)], ["--alias", "other"],
                             ["--topic", "custom"], ["--seeds-json", str(path)], ["--crossref-journal-only"]):
                    with self.assertRaises(SystemExit):
                        discovery.main(base + args)
                client.assert_not_called()
                report = {"status": "completed", "candidate_status": "unreviewed"}
                with patch("litsearch.discovery.execute", return_value=report) as execute:
                    with contextlib.redirect_stdout(io.StringIO()):
                        self.assertEqual(discovery.main(base), 0)
                    self.assertEqual(execute.call_args.args[0], good)
                    self.assertTrue(execute.call_args.kwargs["online"])
        self.assertTrue(client.called)
