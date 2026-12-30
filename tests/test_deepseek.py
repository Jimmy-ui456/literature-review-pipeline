"""DeepSeek project installation, incremental updates, and offline command execution."""
from __future__ import annotations

import importlib.util
import io
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from scripts import install_skills as installer
from scripts import sync_deepseek as dsh

ROOT = Path(__file__).resolve().parents[1]


class DeepSeekSyncTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="DSH 项目 ")
        self.addCleanup(temporary.cleanup)
        self.workspace = Path(temporary.name).resolve()
        self.source = self.workspace / "source"
        shutil.copytree(ROOT / "skills", self.source)
        self.target = self.workspace / ".dsh" / "skills"
        self.python = Path(sys.executable)

    def sync(self, **options):
        return dsh.sync(self.source, self.workspace, self.python, **options)

    def test_check_is_read_only_and_repeat_sync_preserves_files(self):
        self.assertEqual(self.sync(check=True), list(installer.SKILLS))
        self.assertFalse(self.target.parent.exists())
        self.assertEqual(self.sync(), list(installer.SKILLS))
        for name in installer.SKILLS:
            folder = self.target / name
            runtime = installer.validate_managed(folder)
            self.assertEqual(runtime["python"], str(self.python))
            self.assertEqual(Path(runtime["runner"]), dsh.RUNNER)
            self.assertFalse((folder / "agents").exists())
            self.assertTrue((folder / "references/workflows.md").is_file())
        with patch.object(installer, "publish_skills", side_effect=AssertionError("unexpected write")):
            self.assertEqual(self.sync(check=True), [])
            self.assertEqual(self.sync(), [])
        self.assertEqual({p.name for p in self.target.iterdir()}, set(installer.SKILLS))

    def test_new_and_removed_references_only_replace_the_changed_skill(self):
        self.sync()
        name = "literature-research"
        new = self.source / name / "references" / "new.md"
        new.write_text("更新", encoding="utf-8")
        installed = self.target / name / "references" / new.name
        self.assertEqual(self.sync(check=True), [name])
        self.assertFalse(installed.exists())
        self.assertEqual(self.sync(), [name])
        self.assertEqual(installed.read_bytes(), new.read_bytes())
        new.unlink()
        self.assertEqual(self.sync(), [name])
        self.assertFalse(installed.exists())
        self.assertEqual(len(list(self.target.glob(".skill-backup-*/literature-research"))), 2)

    def test_local_edit_stops_the_entire_batch(self):
        self.sync()
        old = self.target / installer.SKILLS[0] / "SKILL.md"
        before = old.read_bytes()
        source = self.source / installer.SKILLS[0] / "SKILL.md"
        source.write_bytes(source.read_bytes() + b"\nNew instructions\n")
        personal = self.target / installer.SKILLS[-1] / "SKILL.md"
        personal.write_text("keep", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "modified"):
            self.sync()
        self.assertEqual(personal.read_text(encoding="utf-8"), "keep")
        self.assertEqual(old.read_bytes(), before)

    def test_refuses_other_installations_and_flat_name_conflicts(self):
        name = installer.SKILLS[0]
        installer.install_skills(self.source, self.target, self.python, skills=(name,))
        with self.assertRaises(ValueError):
            self.sync()
        self.assertTrue((self.target / name / "agents/openai.yaml").exists())
        flat = self.target / (name + ".md")
        flat.write_text("keep", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "同名"):
            self.sync()
        self.assertEqual(flat.read_text(encoding="utf-8"), "keep")

    def test_manual_runtime_change_is_preserved(self):
        self.sync()
        runtime = self.target / installer.SKILLS[0] / "runtime.json"
        binding = json.loads(runtime.read_text(encoding="utf-8"))
        binding["python"] = "personal"
        runtime.write_text(json.dumps(binding), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "runtime.json"):
            self.sync()
        self.assertEqual(json.loads(runtime.read_text(encoding="utf-8")), binding)

    def test_incomplete_or_private_source_never_publishes(self):
        source = self.source / installer.SKILLS[1]
        private = source / "runtime.json"
        private.write_text("{}", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "Unexpected"):
            self.sync()
        private.unlink()
        (source / "SKILL.md").write_text("---\nname: other\n---\n", encoding="utf-8")
        with self.assertRaises(ValueError):
            self.sync()
        self.assertFalse(self.target.exists())

    def test_redirected_destination_is_rejected_before_writing(self):
        original = installer.redirected
        with patch.object(installer, "redirected", side_effect=lambda p: p == self.target.parent or original(p)):
            with self.assertRaises(ValueError):
                self.sync()
        self.assertFalse(self.target.exists())

    def test_unavailable_runtime_blocks_install(self):
        with patch.object(dsh, "check_runtime", side_effect=ValueError("missing dependency")), \
                patch("sys.stderr", new_callable=io.StringIO) as errors:
            self.assertEqual(dsh.main(["--workspace", str(self.workspace)]), 2)
            self.assertIn("missing dependency", errors.getvalue())
        self.assertFalse(self.target.exists())

    def test_migration_backs_up_only_owned_skills_outside_discovery(self):
        self.sync()
        other = self.target / "unrelated"
        other.mkdir()
        (other / "notes.md").write_text("keep", encoding="utf-8")
        folders = dsh.legacy_skills(self.workspace)
        self.assertEqual([folder.name for folder in folders], list(installer.SKILLS))
        backup = dsh.archive_legacy(self.workspace, folders)
        self.assertEqual(backup.parent, self.target.parent)
        self.assertEqual(list(self.target.iterdir()), [other])
        self.assertEqual(dsh.legacy_skills(self.workspace), [])
        for name in installer.SKILLS:
            self.assertEqual(dsh.previous(backup / name)["owner"], dsh.OWNER)

    def test_migration_keeps_edited_files_and_rolls_back_partial_moves(self):
        self.sync()
        folders = dsh.legacy_skills(self.workspace)
        rename = Path.rename
        def interrupted(path, destination):
            if path == folders[1]:
                raise OSError("in use")
            return rename(path, destination)
        with patch.object(Path, "rename", new=interrupted):
            with self.assertRaises(OSError):
                dsh.archive_legacy(self.workspace, folders)
        self.assertEqual(dsh.legacy_skills(self.workspace), folders)
        (folders[0] / "SKILL.md").write_text("local changes", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "已保护"):
            dsh.legacy_skills(self.workspace)
        self.assertTrue(all(p.is_dir() for p in folders))

    @unittest.skipUnless(importlib.util.find_spec("lxml"), "citations extra not installed")
    def test_runner_uses_the_checkout_from_an_unrelated_directory(self):
        from scripts.run_engineering_tools_demo import SYNTHETIC_HTML
        from tests.extensions.test_dynamic_citations import docx

        # Wheel validation runs in a fixture with scripts and tests but no source packages.
        checkout = self.workspace / "代码"
        (checkout / "scripts").mkdir(parents=True)
        for package in ("litsearch", "litsearch_zotero"):
            installed = Path(importlib.util.find_spec(package).origin).parent
            shutil.copytree(installed, checkout / package, ignore=shutil.ignore_patterns("__pycache__"))
        for script in ("sync_deepseek.py", "dsh_run.py", "install_skills.py"):
            shutil.copyfile(ROOT / "scripts" / script, checkout / "scripts" / script)
        shutil.copytree(self.source, checkout / "skills")
        (self.workspace / "litsearch.py").write_text("raise RuntimeError('shadowed')", encoding="utf-8")

        def run(*args, expected=0):
            result = subprocess.run([sys.executable, "-X", "utf8", *args], cwd=self.workspace,
                                    capture_output=True, text=True, encoding="utf-8", timeout=45)
            self.assertEqual(result.returncode, expected, result.stderr)

        sync = [checkout / "scripts/sync_deepseek.py", "--workspace", self.workspace]
        run(*sync, "--check", expected=1)
        run(*sync)
        run(*sync, "--check")

        def run_skill(name, module, *args):
            runtime = installer.validate_managed(self.target / name)
            self.assertEqual(runtime["python"], sys.executable)
            self.assertEqual(Path(runtime["runner"]), checkout / "scripts/dsh_run.py")
            run("-I", runtime["runner"], "-m", module, *args)

        run_skill("literature-research", "litsearch.discovery", "--keyword", "synthetic phrase", "--out-dir", "plan")
        plan = json.loads((self.workspace / "plan/discovery.json").read_text(encoding="utf-8"))
        self.assertEqual(plan["status"], "offline_plan")
        (self.workspace / "a b.html").write_text(SYNTHETIC_HTML, encoding="utf-8")
        run_skill("paper-data-extraction", "litsearch.document_parse", "a b.html", "--out-dir", "tables")
        data = json.loads((self.workspace / "tables/document.json").read_text(encoding="utf-8"))
        self.assertEqual(len(data["tables"]), 1)
        docx(self.workspace / "sample.docx")
        run_skill("word-zotero-citations", "litsearch_zotero.dynamic_citations", "scan", "sample.docx",
                  "--out", "scan.json")
        report = json.loads((self.workspace / "scan.json").read_text(encoding="utf-8"))
        self.assertEqual(report["dois"], ["10.1000/test"])
