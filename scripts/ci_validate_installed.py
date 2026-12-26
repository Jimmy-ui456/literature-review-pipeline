"""Validate the installed wheel from a checkout-independent temporary fixture."""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import sysconfig
import tempfile
from pathlib import Path


def run(command: list[str], *, cwd: Path, env: dict[str, str],
        expected_exit: int = 0) -> subprocess.CompletedProcess[str]:
    process = subprocess.run(command, cwd=cwd, env=env, text=True, encoding="utf-8", capture_output=True)
    if process.returncode != expected_exit:
        print(process.stdout, end="")
        print(process.stderr, end="", file=sys.stderr)
        raise SystemExit(f"{command[0]} exited with {process.returncode}, expected {expected_exit}")
    return process


def check_article_tables(launcher: Path, fixture: Path, env: dict[str, str]) -> None:
    """Exercise the wheel's XML worker and both review writers without a PDF or a network."""
    source, target = fixture / "sample.nxml", fixture / "article-review"
    source.write_text(
        '<article><front><article-meta><article-id pub-id-type="doi">10.5555/example</article-id>'
        '</article-meta></front><body><table-wrap id="t8"><label>Table 8</label><table>'
        '<thead><tr><th colspan="2">Panel</th></tr></thead><tbody>'
        '<tr><td>Blue</td><td>3<sup>2</sup></td></tr></tbody></table></table-wrap></body></article>',
        encoding="utf-8")
    run([str(launcher), str(source), "--out-dir", str(target), "--review-xlsx", "--review-html"],
        cwd=fixture, env=env)
    report = json.loads((target / "document.json").read_bytes())
    table, = report["tables"]
    if (report["jats"]["doi"] != "10.5555/example" or table["source_label"] != "Table 8"
            or table["grid"][0][0] != table["grid"][0][1]
            or table["cells"][-1].get("review_text") != "3〔上标 2〕"
            or report["human_review"] is not None or report["science_approval"] != "none"
            or report["ai_status"] != "pending"
            or not all((target / ("table_review." + suffix)).stat().st_size for suffix in ("html", "xlsx"))):
        raise SystemExit("Installed JATS table verification failed")
    print("Installed JATS article, spans, superscripts and review files passed")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--fixture-source", type=Path, required=True)
    parser.add_argument("--source-root", type=Path, required=True)
    parser.add_argument("--demo-out", type=Path, required=True)
    parser.add_argument("--require-ocr", action="store_true",
                        help="Require the real Tesseract integration test to execute without skips")
    args = parser.parse_args()

    source_root = args.source_root.resolve()
    fixture_source = args.fixture_source.resolve()
    env = dict(os.environ)
    env.pop("PYTHONPATH", None)
    env["PYTHONUTF8"] = "1"
    with tempfile.TemporaryDirectory(prefix="litsearch-ci-") as temporary:
        fixture = Path(temporary)
        for name in ("tests", "scripts", "examples", "skills"):
            shutil.copytree(fixture_source / name, fixture / name)
        shutil.copy2(fixture_source / "release_allowlist.json", fixture / "release_allowlist.json")

        probe = run(
            [
                sys.executable,
                "-c",
                "import json, litsearch, litsearch_zotero; "
                "print(json.dumps({'litsearch': litsearch.__file__, 'litsearch_zotero': litsearch_zotero.__file__}))",
            ],
            cwd=fixture,
            env=env,
        )
        locations = json.loads(probe.stdout)
        for name, value in locations.items():
            module_path = Path(value).resolve()
            source_package = source_root / name
            if module_path == source_package or source_package in module_path.parents:
                raise SystemExit(f"{name} imported from checkout package: {module_path}")
            if "site-packages" not in {part.casefold() for part in module_path.parts}:
                raise SystemExit(f"{name} was not imported from site-packages: {module_path}")
        print(json.dumps({"installed_sources": locations}, ensure_ascii=False))

        # Execute the installed launchers themselves. A module import can pass
        # even if pip did not install a command or its entry point is broken.
        scripts = Path(sysconfig.get_path("scripts"))
        commands = ("literature-search", "literature-synthesis", "engineering-review", "literature-library",
                    "literature-public-search", "literature-open-access",
                    "literature-library-check", "literature-service-probe", "literature-discover",
                    "literature-parse", "literature-parse-remote", "literature-evidence-audit",
                    "literature-cite", "literature-cite-word")
        for name in commands:
            launcher = scripts / (name + ".exe" if os.name == "nt" else name)
            if not launcher.is_file():
                raise SystemExit(f"Missing installed command: {name}")
            help_text = run([str(launcher), "--help"], cwd=fixture, env=env)
            if not help_text.stdout.strip():
                raise SystemExit(f"No help output from {name}")
            if name == "literature-parse":
                if any(flag not in help_text.stdout for flag in ("--tessdata-dir", "--compare-jats", "JATS")):
                    raise SystemExit("Installed literature-parse lacks OCR settings or JATS")
                check_article_tables(launcher, fixture, env)
            if name == "literature-open-access":
                required = ("--numbers", "--prefer-open", "--previous", "--with-pdf", "--online",
                            "--via", "scielo", "frontiers", "--check-arxiv", "--check-archives")
                if any(flag not in help_text.stdout for flag in required):
                    raise SystemExit("Installed reader lacks article selection, route, PDF or consent settings")
            if name == "literature-public-search" and not all(
                text in help_text.stdout for text in ("选篇核验", "获取开放全文", "--combine", "--out-dir")
            ):
                raise SystemExit("Installed public search lacks selected checks, open reading or local merging")
            if name == "literature-library" and "抽样评测" not in help_text.stdout:
                raise SystemExit("Installed library assistant lacks blind sampling")
        print(f"Installed commands passed: {len(commands)}")

        for module in ("service_probe", "discovery", "discovery_bridge", "document_parse",
                       "document_source", "screening_benchmark", "reading_groups", "library_check", "synthesis"):
            run([sys.executable, "-m", "litsearch." + module, "--help"], cwd=fixture, env=env)
        for module in ("dynamic_citations", "word_plugin"):
            run([sys.executable, "-m", "litsearch_zotero." + module, "--help"], cwd=fixture, env=env)
        run([sys.executable, "-c", "import lxml.etree"], cwd=fixture, env=env)
        run([sys.executable, "-m", "litsearch.evidence_audit", "--help"], cwd=fixture, env=env)

        run([sys.executable, "-X", "utf8", "-m", "unittest", "discover", "-s", "tests", "-q"], cwd=fixture, env=env)
        if args.require_ocr:
            run([
                sys.executable, "-X", "utf8", "-c",
                "import sys, unittest; "
                "suite = unittest.defaultTestLoader.loadTestsFromName("
                "'tests.test_document_parse.SyntheticPDFTests.test_real_tesseract_on_synthetic_image'); "
                "result = unittest.TextTestRunner(verbosity=2).run(suite); "
                "print('Required real OCR test failed or was skipped', file=sys.stderr) "
                "if result.skipped or result.testsRun != 1 or not result.wasSuccessful() else None; "
                "sys.exit(0 if result.wasSuccessful() and result.testsRun == 1 and not result.skipped else 1)",
            ], cwd=fixture, env=env)
            print("Real Tesseract integration test executed and passed")
        demo_out = args.demo_out.resolve()
        demo_out.parent.mkdir(parents=True, exist_ok=True)
        library = fixture / "reference-demo"
        run([sys.executable, "-m", "scripts.run_reference_demo", "--out-dir", str(library)], cwd=fixture, env=env)
        for suffix in ("ris", "bib"):
            run([sys.executable, "-m", "litsearch.library_check", "--original", str(library / "sample.xml"),
                 "--returned", str(library / ("sample." + suffix)), "--out-dir", str(fixture / ("check-" + suffix))],
                cwd=fixture, env=env)
        print("Reference manager demo and both format comparisons passed")
        practice = library / "search-fields"
        for detailed in (False, True):
            result = fixture / ("with-fields" if detailed else "basic-only")
            # The planted changes require a review (1) only with detailed
            # checking. A clean result (0) would conceal a regression here.
            run([sys.executable, "-m", "litsearch.library_check", "--original", str(practice / "before.ris"),
                 "--returned", str(practice / "after.ris"), "--out-dir", str(result),
                 *(["--check-search-fields"] if detailed else [])], cwd=fixture, env=env,
                expected_exit=1 if detailed else 0)
            data = json.loads((result / "library_check.json").read_text(encoding="utf-8"))
            if detailed:
                if data["status"] != "needs_review" or data["difference_counts"] != {"摘要": 1, "书目关键词": 1}:
                    raise SystemExit("Installed check did not flag the two planted field changes")
            elif data["status"] != "matched" or "search_fields" in data:
                raise SystemExit("Default library check unexpectedly compared the optional fields")
        print("Basic and detailed library checks passed")
        # Exercise the actual installed launcher with an offline PubMed export.
        # A keyword-only hint is separate from the one title/abstract hit.
        nbib = fixture / "synthetic.nbib"
        nbib.write_text("PMID- 1\nTI  - Bench example.\nAB  - Optical sensor.\nAID - 10.1234/one [doi]\n"
                        "EIN - Notice. PMID: 3\n\n"
                        "PMID- 2\nTI  - Other example.\nOT  - Optical sensor\n\n"
                        "PMID- 3\nTI  - Editorial notice.\nPT  - Published Erratum\nEFR - Original. PMID: 1\n",
                        encoding="utf-8")
        screened = fixture / "pubmed-results"
        search = scripts / ("literature-search.exe" if os.name == "nt" else "literature-search")
        result = run([str(search), "--from-library", str(nbib), "--keyword", "optical sensor",
                      "--library-keyword-hints", "--out-dir", str(screened), "--cache-dir", str(fixture / "cache"),
                      "--pdf-dir", str(fixture / "pdf"), "--skip-download", "--skip-pdf-extraction",
                      "--email", "", "--ncbi-api-key", "", "--openalex-api-key", ""], cwd=fixture, env=env)
        summary = json.loads(result.stdout)
        expected = {"raw": 3, "retained": 1, "library_keyword_groups": 1, "source_notice_records": 2, "review_ready": 0}
        if any(summary.get(name) != count for name, count in expected.items()):
            raise SystemExit("Installed PubMed screen did not separate title matches, keyword hints and notices")
        rows = json.loads((screened / "raw_records.json").read_text(encoding="utf-8"))
        if rows[0]["pmid"] != "1" or rows[0]["source_notices"] != [
                {"source": "pubmed", "type": "erratum in", "pmid": "3"}]:
            raise SystemExit("The notice and the article must retain their distinct PMIDs")
        if json.loads((screened / "review_ready.json").read_text(encoding="utf-8")) != []:
            raise SystemExit("An offline PubMed export was unexpectedly approved")
        reports = json.loads((screened / "run_manifest.json").read_text(encoding="utf-8"))
        kept = json.loads((screened / "literature_records.json").read_text(encoding="utf-8"))
        expected_hold = {"source": "batch", "provider": "pubmed", "type": "erratum for",
                         "target_id": "1", "notice_id": "3"}
        if reports.get("batch_notice_records") != 1 or expected_hold not in kept[0]["source_notices"]:
            raise SystemExit("Installed screen did not link the excluded notice to its article")
        if reports["keyword_counts"]["single"] != 1 or reports["keyword_gaps"]["title_only"]["records"] != 1:
            raise SystemExit("Installed keyword counts did not distinguish candidates from missing abstracts")
        if not all((screened / filename).is_file() for filename in ("keyword_counts.csv", "keyword_title_only.csv")):
            raise SystemExit("Installed keyword reports missing")
        print("Installed PubMed screen passed")
        groups = fixture / "grouped"
        run([sys.executable, "-m", "litsearch.reading_groups", "--run", str(screened),
             "--word", "example", "--out-dir", str(groups)], cwd=fixture, env=env)
        grouped = json.loads((groups / "reading_groups.json").read_bytes())
        if (grouped["groups"] != {"both": 0, "other": 0, "extra": 1, "check": 2, "rest": 0}
                or grouped["check_retained"] != 1):
            raise SystemExit("Installed reading order did not separate notices from unretained hits")
        print("Installed reading groups passed")
        prepared = fixture / "writing"
        run([sys.executable, "-m", "litsearch.synthesis", "--run", str(screened),
             "--out-dir", str(prepared)], cwd=fixture, env=env)
        report = json.loads((prepared / "synthesis_manifest.json").read_bytes())
        if (report["summary"]["exported_points"] or not report["search"] or
                not (prepared / "index.html").is_file() or (prepared / "manuscript.md").exists()):
            raise SystemExit("Installed synthesis must keep unreviewed candidates out of the draft")
        print("Installed synthesis passed")
        reference = fixture / "independent.enw"
        reference.write_text("%0 Journal Article\n%T First\n%R 10.1234/ONE\n\n"
                             "%0 Journal Article\n%T Second\n%R 10.1234/other\n\n"
                             "%0 Journal Article\n%T No identifier\n", encoding="utf-8")
        known = fixture / "known-report.json"
        run([sys.executable, "-m", "litsearch.screening_benchmark", "--run", str(screened),
             "--known-library", str(reference), "--output", str(known)], cwd=fixture, env=env)
        trace = json.loads(known.read_bytes())
        if (trace["known_dois"] != 2 or trace["reference"]["no_doi_rows"] != [3]
                or trace["runs"][0]["retained"] != ["10.1234/one"]
                or trace["runs"][0]["version_check_dois"] != ["10.1234/one"]
                or trace["runs"][0]["not_in_input"] != ["10.1234/other"]):
            raise SystemExit("Installed DOI tracing did not account for the reference export")
        print("Installed DOI coverage passed")
        run(
            [sys.executable, "-X", "utf8", str(fixture / "scripts" / "run_synthetic_demo.py"), "--out-dir", str(demo_out)],
            cwd=fixture,
            env=env,
        )
        run(
            [sys.executable, "-X", "utf8", str(fixture / "scripts" / "run_engineering_tools_demo.py"),
             "--out-dir", str(demo_out.with_name(demo_out.name + "-tools"))],
            cwd=fixture,
            env=env,
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
