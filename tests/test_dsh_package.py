"""Standalone DSH artifacts, development sync and installation safeguards."""
from __future__ import annotations

import io
import json
from pathlib import Path
import subprocess
import sys
import tarfile
import tempfile
import unittest
from unittest.mock import patch

from scripts import build_release, dsh_plugin, release_check


class DshPackageTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="dsh literature ")
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name).resolve()
        self.root = base / "source"
        self.home = base / "profile home"
        self.profile = self.home / "profiles/desktop"
        self.profile.mkdir(parents=True)
        self.name = dsh_plugin.NAME
        self.python = Path(sys.executable)
        self.set_profile()
        for path in release_check.DSH_REQUIRED | {
            "skills/literature-research/agents/openai.yaml", "litsearch/core.py",
            "litsearch/profiles/sample.json", "tests/test_sample.mjs", "scripts/other.py",
            "skills/word-zotero-citations/references/another.md", ".dsh/private.json",
        }:
            target = self.root / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text("test", encoding="utf-8")
        config = Path(__file__).resolve().parents[1] / "release_allowlist.json"
        (self.root / config.name).write_bytes(config.read_bytes())
        self.config = release_check.load_config(self.root)
        self.package = {
            "name": self.name, "version": "1.0.0", "main": "./dsh/host.js",
            "exports": {"./client": "./dsh/client.js"},
            "dsh": {"bundle": {"patch": "./dsh/cordis.patch.yml"}, "client": {"platform": "web"}},
        }
        self.write_manifest()

    def set_profile(self, source=None, *, enabled=True):
        data = {"dependencies": {self.name: source} if source else {},
                "dsh": {"profile": {"bundles": [self.name] if enabled and source else []}}}
        (self.profile / "package.json").write_text(json.dumps(data), encoding="utf-8")

    def write_manifest(self):
        (self.root / "package.json").write_text(json.dumps(self.package), encoding="utf-8")

    def sync(self, check=False):
        return dsh_plugin.sync_package(self.root, self.home, "desktop", self.python,
                                       cli=self.python, check=check)

    def install(self, command, **options):
        self.assertEqual(command[1:5], ["plugin", "--profile", "desktop", "add"])
        self.assertEqual(options["env"]["DSH_HOME"], str(self.home))
        archive = Path(command[-1])
        self.assertEqual(archive.suffix, ".tgz")
        self.set_profile("file:" + str(archive))
        with tarfile.open(archive) as tgz:
            for item in tgz:
                self.assertTrue(item.isfile() and item.name.startswith("package/"))
                self.assertNotIn("..", Path(item.name).parts)
                target = self.profile / "node_modules" / self.name / item.name[8:]
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(tgz.extractfile(item).read())
        return subprocess.CompletedProcess(command, 0)

    def test_archive_is_deterministic_and_keeps_only_runtime_files(self):
        packages = []
        for out in ("dist/one", "dist/two"):
            result = build_release.build_release(self.root, Path(out), source_only=True)
            path = next(entry["path"] for entry in result["artifacts"] if entry["path"].endswith(".tgz"))
            package = self.root / out / path
            report = release_check.inspect_archive(package, self.config)
            self.assertEqual(report["result"], "pass")
            self.assertEqual(set(report["members"]), release_check.DSH_REQUIRED | {
                "litsearch/core.py", "litsearch/profiles/sample.json",
                "skills/word-zotero-citations/references/another.md",
            })
            packages.append(package.read_bytes())
        self.assertEqual(*packages)

    def test_non_runtime_archive_members_and_missing_files_are_rejected(self):
        output = self.root.parent / "test.tgz"
        with tarfile.open(output, "w:gz") as package:
            for path in ("../bad", "package/tests/private.mjs", "package/.dsh/private.json",
                         "package/package.json", "package/dsh/client.js", "package/dsh/client.js"):
                member = tarfile.TarInfo(path)
                member.size = 2
                package.addfile(member, io.BytesIO(b"{}"))
        report = release_check.inspect_archive(output, self.config)
        self.assertEqual(report["result"], "fail")
        self.assertTrue({"archive_member_not_allowlisted", "required_member_missing",
                         "duplicate_archive_member", "invalid_plugin_metadata"}.issubset(
                             {finding["rule"] for finding in report["findings"]}))

    def test_read_only_check_then_install_then_same_version_source_change(self):
        with patch.object(dsh_plugin.subprocess, "run", side_effect=self.install) as run:
            self.assertEqual(self.sync(check=True), [self.name, "Python"])
            run.assert_not_called()
            self.assertFalse((self.home / "literature-search").exists())
            self.assertEqual(self.sync(), [self.name, "Python"])
            first = dsh_plugin.installed_archive(self.profile)
            self.assertEqual(self.sync(), [])
            self.assertEqual(self.sync(check=True), [])
            run.assert_called_once()
            (self.root / "litsearch/core.py").write_text("different", encoding="utf-8")
            self.assertEqual(self.sync(check=True), [self.name])
            self.assertEqual(self.sync(), [self.name])
            self.assertEqual(run.call_count, 2)
            self.assertNotEqual(first, dsh_plugin.installed_archive(self.profile))
            self.assertTrue(first.is_file())
            self.assertEqual(self.sync(check=True), [])

    def test_links_git_installs_and_disabled_plugins_are_protected(self):
        with patch.object(dsh_plugin.subprocess, "run") as run:
            for spec in ("link:/test/project", "file:/test/project", "github:example/project#main"):
                self.set_profile(spec)
                with self.assertRaises(ValueError):
                    self.sync()
            self.set_profile("file:/test/installed.tgz", enabled=False)
            with self.assertRaisesRegex(ValueError, "已停用"):
                self.sync()
            run.assert_not_called()

    def test_cli_failure_and_false_success_never_publish_configuration(self):
        for status in (1, 0):
            with patch.object(dsh_plugin.subprocess, "run", return_value=subprocess.CompletedProcess([], status)):
                with self.assertRaisesRegex(ValueError, "未能验证"):
                    self.sync()
            self.assertFalse((self.home / "literature-search/python.json").exists())

    def test_sync_protects_newer_versions_and_nested_links(self):
        with patch.object(dsh_plugin.subprocess, "run", side_effect=self.install) as run:
            self.sync()
            self.package["version"] = "0.9.9"
            self.write_manifest()
            with self.assertRaisesRegex(ValueError, "阻止降级"):
                self.sync()
            linked = self.profile / "node_modules" / self.name / "skills"
            with patch.object(dsh_plugin.installer, "redirected", side_effect=lambda path: path == linked):
                with self.assertRaisesRegex(ValueError, "含链接"):
                    self.sync()
            run.assert_called_once()

    def test_unknown_runtime_configuration_survives_sync(self):
        settings = self.home / "literature-search/python.json"
        settings.parent.mkdir()
        settings.write_text('{"owner": "other"}', encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "已保留"):
            self.sync()
        self.assertEqual(json.loads(settings.read_text(encoding="utf-8")), {"owner": "other"})

    def test_build_rejects_install_scripts_and_invalid_version(self):
        for patch_data in ({"scripts": {"prepare": "run"}}, {"version": "../bad"}):
            self.package.update(patch_data)
            self.write_manifest()
            with self.assertRaisesRegex(ValueError, "invalid DSH"):
                self.sync(check=True)
            self.package.pop("scripts", None)
