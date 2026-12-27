"""Archive gates must verify shipped tools, commands and optional dependencies."""
from __future__ import annotations

import io
import os
import sys
import tarfile
import tempfile
import unittest
import zipfile
from pathlib import Path

from scripts.ci_validate_installed import run
from scripts.release_check import DSH_FILES, inspect_archive, load_config


ROOT = Path(__file__).resolve().parents[1]


class InstalledExitTests(unittest.TestCase):
    def test_expected_review_exit_does_not_accept_a_clean_result_or_execution_error(self):
        def command(code):
            return [sys.executable, "-c", f"raise SystemExit({code})"]

        env = dict(os.environ)
        with tempfile.TemporaryDirectory() as tmp:
            cwd = Path(tmp)
            self.assertEqual(run(command(0), cwd=cwd, env=env).returncode, 0)
            self.assertEqual(run(command(1), cwd=cwd, env=env, expected_exit=1).returncode, 1)
            for actual, expected in ((0, 1), (2, 1), (1, 0)):
                with self.subTest(actual=actual, expected=expected), self.assertRaises(SystemExit) as failure:
                    run(command(actual), cwd=cwd, env=env, expected_exit=expected)
                self.assertTrue(failure.exception.code)


MODULES = (
    "litsearch/synthesis.py", "litsearch/synthesis_plan.py", "litsearch/synthesis_sources.py",
    "litsearch/synthesis_coverage.py",
    "litsearch/synthesis_repeats.py",
    "litsearch/synthesis_draft.py", "litsearch/synthesis_export.py", "litsearch/synthesis_report.py",
    "litsearch/synthesis_editor.py",
    "litsearch/__init__.py", "litsearch/cli.py", "litsearch/core.py",
    "litsearch/document_source.py", "litsearch/evidence_audit.py",
    "litsearch/legacy.py", "litsearch/engineering.py",
    "litsearch/article_ids.py", "litsearch/source_notices.py", "litsearch/batch_notices.py",
    "litsearch/author_checks.py",
    "litsearch/search_fields.py",
    "litsearch/table_area.py", "litsearch/area_picker.py",
    "litsearch/service_probe.py", "litsearch/discovery.py", "litsearch/discovery_bridge.py", "litsearch/document_parse.py",
    "litsearch/document_review.py", "litsearch/table_viewer.py", "litsearch/table_crosscheck.py",
    "litsearch/ocr_layout.py", "litsearch/ocr_rules.py", "litsearch/ocr_skew.py", "litsearch/ocr_symbols.py",
    "litsearch/jsonio.py", "litsearch/xml_events.py",
    "litsearch/pdf_regions.py", "litsearch/pdf_ruling.py", "litsearch/pdf_forms.py",
    "litsearch/jats_tables.py", "litsearch/jats_passages.py",
    "litsearch/query_coverage.py", "litsearch/keyword_gaps.py", "litsearch/review_queue.py",
    "litsearch/screening_benchmark.py", "litsearch/candidate_diff.py", "litsearch/known_papers.py",
    "litsearch/evidence_diff.py",
    "litsearch/review_overview.py", "litsearch/screening_sheet.py", "litsearch/screening_report.py",
    "litsearch/reading_groups.py",
    "litsearch/evidence.py", "litsearch/claim_checks.py",
    "litsearch/claim_links.py",
    "litsearch/quantities.py", "litsearch/citation_numbers.py", "litsearch/pdf_notation.py",
    "litsearch/reference_export.py", "litsearch/library_import.py", "litsearch/library_check.py",
    "litsearch/pubmed_text.py",
    "litsearch/endnote_citations.py", "litsearch/library_assistant.py", "litsearch/library_actions.py",
    "litsearch/public_search.py", "litsearch/search_assistant.py", "litsearch/selected_checks.py",
    "litsearch/open_access.py", "litsearch/access_batch.py", "litsearch/access_report.py",
    "litsearch/access_checks.py", "litsearch/access_sources.py", "litsearch/access_transport.py",
    "litsearch/access_index.py", "litsearch/access_pdf.py",
    "litsearch/selected_report.py",
    "litsearch/reference_demo.py", "litsearch/reference_types.py",
    "litsearch/models.py", "litsearch/net.py", "litsearch/outputs.py", "litsearch/pdfs.py", "litsearch/pdf_identity.py",
    "litsearch/sources.py", "litsearch/topics.py", "litsearch/verification.py", "litsearch/__main__.py",
    "litsearch_zotero/__init__.py", "litsearch_zotero/attach_pdfs.py",
    "litsearch_zotero/__main__.py", "litsearch_zotero/audit_missing_pdfs.py",
    "litsearch_zotero/dynamic_citations.py", "litsearch_zotero/word_plugin.py",
)
ENTRIES = """[console_scripts]
literature-search = litsearch.cli:main
literature-synthesis = litsearch.synthesis:main
engineering-review = litsearch.engineering:main
literature-evidence-audit = litsearch.evidence_audit:main
literature-library = litsearch.library_assistant:main
literature-public-search = litsearch.search_assistant:main
literature-open-access = litsearch.open_access:main
literature-library-check = litsearch.library_check:main
literature-service-probe = litsearch.service_probe:main
literature-discover = litsearch.discovery:main
literature-parse = litsearch.document_parse:main
literature-parse-remote = litsearch.document_source:main
literature-cite = litsearch_zotero.dynamic_citations:main
literature-cite-word = litsearch_zotero.word_plugin:main
"""
METADATA = """Metadata-Version: 2.4
Name: d-pan-literature-pipeline
Version: 3.0.0
Requires-Dist: openpyxl<4,>=3.1
Requires-Dist: pypdf<7,>=5
Requires-Dist: python-docx<2,>=1.1; extra == "writing"
Requires-Dist: bibtexparser<3,>=2.1; extra == "bibtex"
Requires-Dist: pylatexenc<3,>=2.10; extra == "bibtex"
Requires-Dist: lxml<7,>=5; extra == "citations"
Requires-Dist: pywin32<400,>=306; sys_platform == "win32" and extra == "citations"
Requires-Dist: pdfplumber<0.12,>=0.11; extra == "tables"
Requires-Dist: pdfplumber<0.12,>=0.11; extra == "ocr"
Requires-Dist: pypdfium2<6,>=4.30; extra == "ocr"
Requires-Dist: Pillow<13,>=10; extra == "ocr"
Requires-Dist: pdfplumber<0.12,>=0.11; extra == "parsing"
Requires-Dist: pypdfium2<6,>=4.30; extra == "parsing"
Requires-Dist: Pillow<13,>=10; extra == "parsing"
"""


class ToolReleaseContractTests(unittest.TestCase):
    def inspect(self, *, omitted: str = "", metadata: str = METADATA,
                entries: str | None = ENTRIES, kind: str = "wheel",
                extra_tar_members: tuple[tarfile.TarInfo, ...] = ()) -> dict:
        files = {name: "" for name in MODULES if name != omitted}
        for profile in ("pantothenate", "lysine", "glutathione"):
            files[f"litsearch/profiles/{profile}.json"] = "{}"
        if kind == "wheel":
            base = "d_pan_literature_pipeline-3.0.0.dist-info/"
            files[base + "METADATA"] = metadata
            if entries is not None:
                files[base + "entry_points.txt"] = entries
        else:
            files["PKG-INFO"] = metadata
            for item in ("scripts/benchmark_tables.py", "scripts/two_column_pages.py", "scripts/chinese_pages.py",
                         "scripts/benchmark_screening.py", "docs/SCREENING_VALIDATION.md",
                         "scripts/run_reference_demo.py", "docs/REFERENCE_MANAGERS.md",
                         "docs/REVIEW_QUICKSTART.md", "docs/SYNTHESIS.md", "skills/literature-research/references/synthesis.md",
                         "docs/CLAIM_LINKS.md",
                         "Sync-DeepSeek.cmd", "Library-Assistant.cmd", "scripts/install_skills.py",
                         "Public-Search.cmd",
                         "scripts/sync_deepseek.py", "scripts/dsh_plugin.py", "scripts/dsh_run.py",
                         "docs/DEEPSEEK_HARNESS.md", "tests/test_dsh_plugin.mjs", *DSH_FILES):
                if item != omitted:
                    files[item] = "sample text"
            for skill in ("word-zotero-citations", "literature-research", "paper-data-extraction"):
                for member in ("SKILL.md", "agents/openai.yaml", "references/workflows.md"):
                    name = "skills/" + skill + "/" + member
                    if name != omitted:
                        files[name] = "synthetic skill resource"
            if entries is not None:
                files["d_pan_literature_pipeline.egg-info/entry_points.txt"] = entries
        with tempfile.TemporaryDirectory() as temp:
            archive = Path(temp) / ("tools.whl" if kind == "wheel" else "tools.tar.gz")
            if kind == "wheel":
                with zipfile.ZipFile(archive, "w") as handle:
                    for name, content in files.items():
                        handle.writestr(name, content)
            else:
                with tarfile.open(archive, "w:gz") as handle:
                    for name, content in files.items():
                        data = content.encode("utf-8")
                        member = tarfile.TarInfo("d_pan_literature_pipeline-3.0.0/" + name)
                        member.size = len(data)
                        handle.addfile(member, io.BytesIO(data))
                    for member in extra_tar_members:
                        member.name = "d_pan_literature_pipeline-3.0.0/" + member.name
                        handle.addfile(member)
            return inspect_archive(archive, load_config(ROOT))

    def test_archive_rejects_duplicate_file_paths(self):
        duplicate = tarfile.TarInfo("litsearch/discovery.py")
        report = self.inspect(kind="sdist", extra_tar_members=(duplicate,))
        self.assertEqual(report["result"], "fail")
        self.assertIn("duplicate_archive_member", {x["rule"] for x in report["findings"]})

    def test_directory_does_not_satisfy_required_file(self):
        directory = tarfile.TarInfo("litsearch/discovery.py")
        directory.type = tarfile.DIRTYPE
        report = self.inspect(kind="sdist", omitted=directory.name, extra_tar_members=(directory,))
        self.assertEqual(report["result"], "fail")
        self.assertIn("required_member_missing", {x["rule"] for x in report["findings"]})

    def test_wheel_and_sdist_have_complete_tool_contract(self):
        for kind in ("wheel", "sdist"):
            with self.subTest(kind=kind):
                self.assertEqual(self.inspect(kind=kind)["result"], "pass")

    def test_each_missing_tool_module_is_rejected(self):
        for module in MODULES:
            with self.subTest(module=module):
                report = self.inspect(omitted=module)
                self.assertIn({"path": module, "rule": "required_member_missing"}, report["findings"])

    def test_sdist_must_include_the_table_check_quickstart_and_harness_adapter(self):
        for item in ("scripts/benchmark_tables.py", "scripts/two_column_pages.py", "scripts/chinese_pages.py",
                     "scripts/benchmark_screening.py", "docs/SCREENING_VALIDATION.md",
                     "scripts/run_reference_demo.py", "docs/REFERENCE_MANAGERS.md",
                     "docs/REVIEW_QUICKSTART.md", "Sync-DeepSeek.cmd", "Library-Assistant.cmd", "scripts/install_skills.py",
                     "Public-Search.cmd",
                     "scripts/sync_deepseek.py", "scripts/dsh_plugin.py", "scripts/dsh_run.py",
                     "docs/DEEPSEEK_HARNESS.md", "tests/test_dsh_plugin.mjs", *DSH_FILES):
            report = self.inspect(omitted=item, kind="sdist")
            self.assertIn("required_member_missing", {x["rule"] for x in report["findings"]})

    def test_sdist_cannot_silently_omit_skill_resources(self):
        report = self.inspect(kind="sdist", omitted="skills/word-zotero-citations/SKILL.md")
        self.assertIn("required_skill_member_missing", {x["rule"] for x in report["findings"]})

    def test_missing_or_wrong_console_command_is_rejected(self):
        for entries in (None, ENTRIES.replace("litsearch.discovery:main", "litsearch.cli:main"),
                        ENTRIES.replace("literature-parse =", "LITERATURE-PARSE =")):
            with self.subTest(entries=entries):
                self.assertIn("tool_entrypoint_missing", {x["rule"] for x in self.inspect(entries=entries)["findings"]})
        for line in ENTRIES.splitlines()[1:]:
            with self.subTest(line=line):
                entries = ENTRIES.replace(line + "\n", "")
                report = self.inspect(entries=entries)
                self.assertIn(line.split()[0], {x["detail"] for x in report["findings"]
                                               if x["rule"] == "tool_entrypoint_missing"})

    def test_defaults_or_additional_scripts_are_not_part_of_the_release(self):
        first = ENTRIES.splitlines()[1] + "\n"
        for extra in ("[DEFAULT]\n" + first + ENTRIES.replace(first, ""),
                      ENTRIES + "extra = litsearch.cli:main\n", ENTRIES + "[gui_scripts]\n" + first):
            with self.subTest(extra=extra):
                self.assertIn("unexpected_tool_entrypoints", {f["rule"] for f in self.inspect(entries=extra)["findings"]})

    def test_missing_extra_dependency_is_rejected(self):
        metadata = METADATA.replace('Requires-Dist: Pillow<13,>=10; extra == "ocr"\n', "")
        report = self.inspect(metadata=metadata)
        self.assertIn("optional_dependency_missing", {x["rule"] for x in report["findings"]})

    def test_claim_links_requires_its_module_and_usage_guide(self):
        for kind, item in (("wheel", "litsearch/claim_links.py"), ("sdist", "docs/CLAIM_LINKS.md")):
            with self.subTest(item=item):
                report = self.inspect(omitted=item, kind=kind)
                self.assertIn("required_member_missing", {r["rule"] for r in report["findings"]})

    def test_synthesis_requires_its_imports_skill_guide_and_word_extra(self):
        for kind, item in (("wheel", "litsearch/synthesis_editor.py"),
                           ("wheel", "litsearch/synthesis_coverage.py"),
                           ("wheel", "litsearch/synthesis_repeats.py"),
                           ("wheel", "litsearch/synthesis_sources.py"),
                           ("sdist", "skills/literature-research/references/synthesis.md"),
                           ("sdist", "docs/SYNTHESIS.md")):
            with self.subTest(item=item):
                report = self.inspect(omitted=item, kind=kind)
                self.assertIn("required_member_missing", {r["rule"] for r in report["findings"]})
        report = self.inspect(metadata="\n".join(row for row in METADATA.splitlines() if "python-docx" not in row))
        self.assertIn("optional_dependency_missing", {r["rule"] for r in report["findings"]})

    def test_library_check_requires_its_entry_point_and_bibtex_reader(self):
        for entry in ("literature-library-check = litsearch.library_check:main",
                      "literature-synthesis = litsearch.synthesis:main",
                      "literature-public-search = litsearch.search_assistant:main",
                      "literature-open-access = litsearch.open_access:main",
                      "literature-library = litsearch.library_assistant:main"):
            missing = ENTRIES.replace(entry + "\n", "")
            self.assertIn("tool_entrypoint_missing", {r["rule"] for r in self.inspect(entries=missing)["findings"]})
        for dep in ("bibtexparser", "pylatexenc"):
            metadata = "\n".join(line for line in METADATA.splitlines() if dep not in line)
            self.assertIn("optional_dependency_missing", {r["rule"] for r in self.inspect(metadata=metadata)["findings"]})

    def test_citation_modules_commands_and_dependencies_must_ship_together(self):
        for module in ("dynamic_citations", "word_plugin"):
            with self.subTest(module=module):
                report = self.inspect(omitted=f"litsearch_zotero/{module}.py")
                self.assertIn("required_member_missing", {x["rule"] for x in report["findings"]})
        report = self.inspect(metadata=METADATA.replace('Requires-Dist: lxml<7,>=5; extra == "citations"\n', ""))
        self.assertIn("optional_dependency_missing", {x["rule"] for x in report["findings"]})
        report = self.inspect(entries=ENTRIES.replace('literature-cite-word = litsearch_zotero.word_plugin:main\n', ""))
        self.assertIn("tool_entrypoint_missing", {x["rule"] for x in report["findings"]})
        report = self.inspect(metadata=METADATA.replace('sys_platform == "win32" and extra == "citations"',
                                                        'extra == "citations"'))
        self.assertIn("optional_dependency_missing", {x["rule"] for x in report["findings"]})

    def test_lookalike_constraint_does_not_pass(self):
        metadata = METADATA.replace("openpyxl<4,>=3.1", "openpyxl<40,>=3.1")
        self.assertIn("required_dependency_constraint_missing", {x["rule"] for x in self.inspect(metadata=metadata)["findings"]})

    def test_impossible_extra_marker_does_not_pass(self):
        metadata = METADATA.replace('extra == "ocr"', 'extra == "ocr" and python_version < "0"')
        self.assertIn("optional_dependency_missing", {x["rule"] for x in self.inspect(metadata=metadata)["findings"]})


if __name__ == "__main__":
    unittest.main()
