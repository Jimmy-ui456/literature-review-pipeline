"""Offline checks for manually supplied outlines, before and after source validation."""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from litsearch import synthesis
from litsearch.synthesis_sources import load_catalog
from tests.synthesis_fixture import fixture, outline, read, save


class OutlineInputTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        network = patch("socket.socket.connect", side_effect=AssertionError("unexpected network"))
        network.start()
        self.addCleanup(network.stop)
        self.spec = self.root / "edited.json"
        self.out = self.root / "out"

    def test_invalid_outline_rejects_the_original_entry_before_catalog_replay(self):
        for field, values in (("terms", ["train", "train", "test*"]),
                              ("dois", ["10.5555/a", "10.5555/a", "invalid"])):
            plan = outline()
            plan["points"][1][field] = values
            save(self.spec, plan)
            with self.subTest(field=field), patch.object(synthesis, "load_catalog") as replay:
                with self.assertRaisesRegex(ValueError, r"第 2 个问题（results）.*第 3 项无效"):
                    synthesis.prepare(self.out, runs=(self.root / "run",), outline_file=self.spec)
                replay.assert_not_called()
                self.assertFalse(self.out.exists())

    def test_valid_outline_never_bypasses_checks_of_saved_approvals(self):
        run = fixture(self.root / "source")
        save(self.spec, outline(*load_catalog([run]).claims))
        save(run / "review_ready.json", [])
        with self.assertRaisesRegex(ValueError, "review_ready.json 与运行时校验值不一致"):
            synthesis.prepare(self.out, runs=(run,), outline_file=self.spec)
        self.assertFalse(self.out.exists())

    def test_edited_outline_is_read_once_and_does_not_replace_the_locked_version(self):
        run = fixture(self.root / "source")
        plan = outline(*load_catalog([run]).claims)
        save(self.spec, plan)
        synthesis.prepare(self.out, runs=(run,), outline_file=self.spec)
        before = read(self.out / "synthesis_manifest.json")
        plan["points"][1]["question"] = "哪些表现需要复核？"
        save(self.spec, plan)
        target = self.root / "next"
        with patch.object(synthesis, "read_json", wraps=synthesis.read_json) as read_input:
            result = synthesis.prepare(target, runs=(run,), outline_file=self.spec,
                                       previous=self.out, lock=("design",))
        read_input.assert_called_once_with(self.spec)
        self.assertEqual((result["locked"], result["exported_points"]), (1, 2))
        self.assertEqual(read(target / "outline.json")["points"][1]["question"], "哪些表现需要复核？")
        self.assertEqual(read(self.out / "synthesis_manifest.json"), before)
        plan["points"][0]["question"] = "已锁定的实验设计"
        save(self.spec, plan)
        with self.assertRaisesRegex(ValueError, "design.*锁定"):
            synthesis.prepare(self.root / "blocked", runs=(run,), outline_file=self.spec, previous=target)
        self.assertFalse((self.root / "blocked").exists())
