"""Audit a deliberately small source candidate and its built archives."""
from __future__ import annotations
import argparse, configparser, hashlib, json, re, shutil, stat, tarfile, zipfile
from pathlib import Path, PurePosixPath

DEFAULT_CONFIG = "release_allowlist.json"
DSH_FILES = ("package.json", "dsh/host.js", "dsh/client.js", "dsh/cordis.patch.yml",
             "locale/en.json", "locale/zh.json", "dsh/icon.svg", "dsh/guide.md", "dsh/guide.zh.md")
DSH_SKILLS = ("literature-research", "paper-data-extraction", "word-zotero-citations")
SYNTHESIS_GUIDE = "skills/literature-research/references/synthesis.md"
SYNTHESIS_FILES = ("litsearch/synthesis.py", "litsearch/synthesis_plan.py", "litsearch/synthesis_sources.py",
                   "litsearch/synthesis_coverage.py",
                   "litsearch/synthesis_repeats.py",
                   "litsearch/synthesis_draft.py", "litsearch/synthesis_export.py",
                   "litsearch/synthesis_report.py", "litsearch/synthesis_editor.py")
DSH_REQUIRED = {*DSH_FILES, "LICENSE", "README.md", "pyproject.toml", "docs/DEEPSEEK_HARNESS.md",
                *SYNTHESIS_FILES, SYNTHESIS_GUIDE,
                "scripts/dsh_run.py", "litsearch/__init__.py", "litsearch_zotero/__init__.py",
                "litsearch/cli.py", "litsearch/document_parse.py", "litsearch/discovery.py",
                "litsearch/discovery_bridge.py", "litsearch/service_probe.py", "litsearch/engineering.py",
                "litsearch/citation_numbers.py", "litsearch/quantities.py", "litsearch/claim_checks.py",
                "litsearch/claim_links.py",
                "litsearch_zotero/dynamic_citations.py", "litsearch_zotero/word_plugin.py",
                *(f"litsearch/profiles/{p}.json" for p in ("pantothenate", "lysine", "glutathione")),
                *(f"skills/{skill}/{member}" for skill in DSH_SKILLS for member in ("SKILL.md", "references/workflows.md"))}


def checked_stage(root: Path, stage: Path, config: dict) -> tuple[list[str], list[dict]]:
    """Apply the same release checks to source archives and one-click plugin sync."""
    findings, selected, excluded = prepare_stage(root, stage, config)
    if not findings:
        checked = source_files(stage)
        findings = inspect_paths(stage, checked, config) + inspect_content(stage, checked)
    if findings:
        raise ValueError("source release gate failed: " + json.dumps(findings, ensure_ascii=False))
    return sorted(selected), excluded


_GENERATED_DIRS = {".git", ".validation", ".venv", "venv", "build", "dist", "tmp", "__pycache__"}
# Only these exact top-level directories are expected products of local workflows.
_LOCAL_DIRS = {"runs", "validation", ".litsearch-cache", ".dsh", "outputs", "outputs_v3", "pdf_library"}
ABSOLUTE_PATH = re.compile(r"(?:(?<![A-Za-z])[A-Za-z]:[\\/][^\s\"']*|(?:file://)?/(?:Users|home|tmp|var|etc)(?:/[^\s\"']*)?)")
CREDENTIALS = {"github_token": re.compile(r"gh[pousr]_[A-Za-z0-9_]{20,}"), "aws_access_key": re.compile(r"AKIA[0-9A-Z]{16}"), "private_key": re.compile(r"-----BEGIN (?:RSA |EC )?PRIVATE KEY-----"), "generic_assignment": re.compile(r"(?i)(?:api[_-]?key|secret|token|password)\s*[:=]\s*['\"][^'\"]{12,}")}
# Each exception is exact fixed public fixture text, never a file-wide bypass.
NARROW_EXCEPTIONS = {
    # These exact values are synthetic redaction sentinels passed to fake clients.
    # Keep scanning every other assignment in these files and all other files.
    ("tests/test_sources.py", "generic_assignment", 'api_key=' + '"KEY_SENTINEL'),
    ("tests/test_publication_sources.py", "generic_assignment", 'api_key=' + '"KEY_SENTINEL'),
    ("tests/test_net.py", "absolute_local_path", "file:" + "//" + "/" + "etc/passwd"),
    ("tests/extensions/test_zotero_safety.py", "absolute_local_path", "file:" + "//" + "/" + "tmp/zotero"),
}

def load_config(root: Path) -> dict: return json.loads((root / DEFAULT_CONFIG).read_text(encoding="utf-8"))
def safe_rel(value: str) -> str:
    if not value or "\\" in value or value.startswith("/") or re.match(r"^[A-Za-z]:", value): raise ValueError(f"unsafe path: {value!r}")
    p = PurePosixPath(value)
    if p.is_absolute() or ".." in p.parts or any("\x00" in x for x in p.parts): raise ValueError(f"unsafe path: {value!r}")
    return p.as_posix()
def normalized_relative(path: Path, root: Path) -> str:
    try: return safe_rel(path.relative_to(root).as_posix())
    except ValueError as exc: raise ValueError(f"outside or unsafe root path: {path}") from exc
def allowed(rel: str, config: dict) -> tuple[bool, str]:
    try: rel = safe_rel(rel)
    except ValueError: return False, "unsafe_relative_path"
    parts = PurePosixPath(rel).parts
    if any(p in config["forbidden_parts"] or p.casefold() in _LOCAL_DIRS or p.endswith(".egg-info")
           for p in parts): return False, "forbidden_path_part"
    if any(rel.endswith(s) for s in config["forbidden_suffixes"]): return False, "forbidden_suffix"
    if "/" not in rel: return rel in config["root_files"], "root_not_allowlisted"
    for d, suffixes in config["directories"].items():
        if rel.startswith(d + "/"): return any(rel.endswith(s) for s in suffixes), "extension_not_allowlisted"
    return False, "directory_not_allowlisted"
def _redirected(info) -> bool:
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 1024))


def _regular_file(path: Path) -> bool:
    info = path.lstat()
    return stat.S_ISREG(info.st_mode) and not _redirected(info)


def source_files(root: Path, *, excluded: list[dict] | None = None) -> list[Path]:
    """Prune generated trees only for staging. A direct audit still checks all files."""
    pending, files = [root], []
    while pending:
        directory = pending.pop()
        for entry in sorted(directory.iterdir()):
            info = entry.lstat()
            if _redirected(info) or not stat.S_ISDIR(info.st_mode):
                # Let the caller report links, junctions and special files without following them.
                files.append(entry)
                continue
            if excluded is not None:
                reason = None
                if entry.name in _GENERATED_DIRS or entry.name.endswith(".egg-info"):
                    reason = "known_generated_directory"
                elif directory == root and entry.name in _LOCAL_DIRS:
                    reason = "local_runtime_directory"
                if reason:
                    excluded.append({"path": normalized_relative(entry, root), "reason": reason, "kind": "directory"})
                    continue
            pending.append(entry)
    return files


def inspect_paths(root: Path, files: list[Path], config: dict) -> list[dict]:
    out=[]
    for p in files:
        try: rel=normalized_relative(p,root)
        except ValueError as exc: out.append({"path":str(p),"rule":"relative_path","detail":str(exc)}); continue
        if not _regular_file(p):
            out.append({"path":rel,"rule":"symlink_or_special_file","detail":"only regular files are publishable"})
        ok, rule=allowed(rel,config)
        if not ok: out.append({"path":rel,"rule":rule,"detail":"not allowed by release_allowlist.json"})
    return out
def inspect_content(root: Path, files: list[Path]) -> list[dict]:
    out=[]
    for p in files:
        if not _regular_file(p) or p.suffix.lower() not in {".py",".md",".json",".toml",".in",".yml",".yaml",".txt",".cmd",".js",".mjs",".svg"}: continue
        rel=normalized_relative(p,root)
        try: text=p.read_text(encoding="utf-8")
        except UnicodeDecodeError: out.append({"path":rel,"rule":"undecodable_text","detail":"candidate text file is not UTF-8"}); continue
        for name, pattern in {"absolute_local_path":ABSOLUTE_PATH,**CREDENTIALS}.items():
            for m in pattern.finditer(text):
                matched=m.group(0)
                if (rel,name,matched) in NARROW_EXCEPTIONS: continue
                out.append({"path":rel,"line":text.count("\n",0,m.start())+1,"rule":name,"detail":"sensitive local path or credential-shaped text"})
    return out
def prepare_stage(root: Path, stage: Path, config: dict) -> tuple[list[dict], list[str], list[dict]]:
    root,stage=root.resolve(),stage.resolve()
    if stage==root or stage in root.parents: raise ValueError("stage must not be source root or an ancestor")
    if stage.exists(): raise ValueError("stage target already exists; choose a new empty target")
    findings=[]; selected=[]; excluded=[]
    candidates = source_files(root, excluded=excluded)
    stage.mkdir(parents=True)
    for p in candidates:
        rel=normalized_relative(p,root); ok,rule=allowed(rel,config)
        if not _regular_file(p):
            findings.append({"path":rel,"rule":"symlink_or_special_file","detail":"only regular files are publishable"})
            continue
        if not ok:
            if rel in {"PKG-INFO", "setup.cfg"}:
                excluded.append({"path":rel,"reason":"sdist_generated_metadata","kind":"file"})
                continue
            findings.append({"path":rel,"rule":rule,"detail":"unknown source candidate is not allowlisted"}); continue
        dst=stage/rel; dst.parent.mkdir(parents=True,exist_ok=True); shutil.copy2(p,dst)
        selected.append(rel)
    return findings, selected, excluded
def archive_members(archive: Path) -> list[tuple[str, str]]:
    if archive.suffix == ".whl" or zipfile.is_zipfile(archive):
        with zipfile.ZipFile(archive) as package:
            result = []
            for member in package.infolist():
                mode = stat.S_IFMT(member.external_attr >> 16) if member.create_system == 3 else 0
                expected = stat.S_IFDIR if member.is_dir() else stat.S_IFREG
                if mode not in (0, expected):
                    kind = "special"
                else:
                    kind = "directory" if member.is_dir() else "file"
                result.append((member.filename, kind))
            return result
    with tarfile.open(archive, "r:*") as package:
        return [(member.name, "file" if member.isfile() else "directory" if member.isdir() else "special")
                for member in package.getmembers()]
def dependency_contract(line: str, package: str, bounds: tuple[str, ...], extra: str | None = None) -> bool:
    """Match exact emitted constraints/marker, never substrings like <4 in <40."""
    compact = re.sub(r"\s+", "", line).lower()
    requirement, _, marker = compact.partition(";")
    match = re.fullmatch(r"requires(?:-dist)?:" + re.escape(package.lower()) + r"(\([^)]*\)|[<>=!~].*)", requirement)
    if not match or set(match[1].strip("()").split(",")) != set(bounds):
        return False
    if extra is None:
        return not marker
    return marker in {f'extra=="{extra}"', f"extra=='{extra}'"}

def archive_allowed(rel: str, kind: str, config: dict) -> bool:
    try: rel=safe_rel(rel)
    except ValueError: return False
    if any(part.casefold() in _LOCAL_DIRS or part in _GENERATED_DIRS for part in PurePosixPath(rel).parts):
        return False
    if kind=="wheel": return ((rel.startswith("litsearch/") and rel.endswith((".py",".json"))) or (rel.startswith("litsearch_zotero/") and rel.endswith(".py")) or re.fullmatch(r"d_pan_literature_pipeline-3\.0\.0\.dist-info/(METADATA|WHEEL|entry_points\.txt|RECORD|top_level\.txt|licenses/LICENSE(?:-(CANDIDATE\.txt|STATUS\.md))?)",rel) is not None)
    root="d_pan_literature_pipeline-3.0.0/"
    if rel == root[:-1]: return True
    if not rel.startswith(root): return False
    inner=rel[len(root):]
    return (inner in {"", ".github", ".github/workflows", "d_pan_literature_pipeline.egg-info", "docs", "dsh", "locale", "examples", "examples/synthetic", "litsearch", "litsearch/profiles", "litsearch_zotero", "scripts", "tests", "tests/extensions", "setup.cfg", "PKG-INFO"}
            or re.fullmatch(r"skills(?:/(?:word-zotero-citations|literature-research|paper-data-extraction)(?:/(?:agents|references))?)?", inner) is not None
            or inner.endswith("/") or re.fullmatch(r"d_pan_literature_pipeline\.egg-info/(PKG-INFO|SOURCES\.txt|dependency_links\.txt|entry_points\.txt|requires\.txt|top_level\.txt)",inner) is not None or allowed(inner,config)[0])
def plugin_member(path: str) -> bool:
    references = tuple(f"skills/{skill}/references/" for skill in DSH_SKILLS)
    return (path in DSH_REQUIRED
            or (path.startswith(("litsearch/", "litsearch_zotero/")) and path.endswith(".py"))
            or (path.startswith("litsearch/profiles/") and path.endswith(".json"))
            or (path.startswith(references) and path.endswith(".md")))


def plugin_version(pkg: dict) -> str:
    version = pkg.get("version")
    if (pkg.get("name") != "dsh-literature-search" or not isinstance(version, str)
            or not re.fullmatch(r"(?:0|[1-9][0-9]{0,8})(?:\.(?:0|[1-9][0-9]{0,8})){2}", version)
            or pkg.get("scripts") or pkg.get("main") != "./dsh/host.js"
            or pkg.get("exports", {}).get("./client") != "./dsh/client.js"
            or pkg.get("dsh", {}).get("bundle", {}).get("patch") != "./dsh/cordis.patch.yml"
            or not pkg.get("dsh", {}).get("client")):
        raise ValueError("invalid DSH plugin metadata")
    return version


def inspect_plugin(archive: Path, config: dict) -> dict:
    findings, names, seen = [], set(), set()
    with tarfile.open(archive, "r:gz") as tgz:
        for member in tgz:
            path = member.name.removeprefix("package/")
            if (not member.isfile() or member.name != "package/" + path
                    or not allowed(path, config)[0] or safe_rel(path) != path or not plugin_member(path)):
                findings.append({"path": member.name, "rule": "archive_member_not_allowlisted"})
                continue
            if path.casefold() in seen:
                findings.append({"path": path, "rule": "duplicate_archive_member"})
            names.add(path)
            seen.add(path.casefold())
            if path == "package.json":
                try:
                    plugin_version(json.loads(tgz.extractfile(member).read(65536)))
                except (ValueError, TypeError, AttributeError):
                    findings.append({"path": path, "rule": "invalid_plugin_metadata"})
    for missing in sorted(DSH_REQUIRED - names):
        findings.append({"path": missing, "rule": "required_member_missing"})
    return {"archive": str(archive), "kind": "dsh", "members": sorted(names), "findings": findings,
            "result": "fail" if findings else "pass"}


def inspect_archive(archive: Path, config: dict) -> dict:
    if archive.suffix == ".tgz":
        return inspect_plugin(archive, config)
    kind = "wheel" if archive.suffix == ".whl" else "sdist"
    findings = []
    names = []
    seen = set()
    files = set()
    for name, member_kind in archive_members(archive):
        names.append(name)
        try:
            normalized = safe_rel(name)
        except ValueError:
            findings.append({"path": name, "rule": "archive_member_not_allowlisted"})
            continue
        if normalized.casefold() in seen:
            findings.append({"path": name, "rule": "duplicate_archive_member"})
        seen.add(normalized.casefold())
        if member_kind == "special":
            findings.append({"path": name, "rule": "archive_special_member"})
        elif normalized != name.rstrip("/") or not archive_allowed(normalized, kind, config):
            findings.append({"path": name, "rule": "archive_member_not_allowlisted"})
        elif member_kind == "file":
            files.add(name)
    for req in ("litsearch/profiles/pantothenate.json","litsearch/profiles/lysine.json","litsearch/profiles/glutathione.json"):
        expected=req if kind=="wheel" else "d_pan_literature_pipeline-3.0.0/"+req
        if expected not in files: findings.append({"path":expected,"rule":"required_member_missing"})
    required_modules=(*SYNTHESIS_FILES, "litsearch/__init__.py","litsearch/cli.py","litsearch/core.py",
                      "litsearch/document_source.py", "litsearch/evidence_audit.py",
                      "litsearch/engineering.py", "litsearch/legacy.py",
    "litsearch/article_ids.py", "litsearch/source_notices.py", "litsearch/batch_notices.py",
    "litsearch/author_checks.py",
    "litsearch/search_fields.py",
                      "litsearch/service_probe.py","litsearch/discovery.py","litsearch/discovery_bridge.py","litsearch/document_parse.py",
                      "litsearch/document_review.py", "litsearch/table_viewer.py", "litsearch/table_crosscheck.py",
                      "litsearch/table_area.py", "litsearch/area_picker.py",
                      "litsearch/ocr_layout.py", "litsearch/ocr_rules.py", "litsearch/ocr_skew.py", "litsearch/ocr_symbols.py",
                      "litsearch/pdf_regions.py", "litsearch/pdf_ruling.py", "litsearch/pdf_forms.py",
                      "litsearch/jats_tables.py", "litsearch/jats_passages.py",
                      "litsearch/jsonio.py", "litsearch/xml_events.py",
                      "litsearch/query_coverage.py", "litsearch/keyword_gaps.py", "litsearch/review_queue.py",
                      "litsearch/review_overview.py",
                      "litsearch/screening_benchmark.py", "litsearch/screening_sheet.py", "litsearch/candidate_diff.py",
                      "litsearch/known_papers.py", "litsearch/screening_report.py", "litsearch/reading_groups.py",
                      "litsearch/evidence_diff.py",
                      "litsearch/evidence.py", "litsearch/quantities.py", "litsearch/citation_numbers.py",
                      "litsearch/claim_checks.py",
                      "litsearch/claim_links.py",
                      "litsearch/models.py", "litsearch/net.py", "litsearch/outputs.py", "litsearch/pdfs.py",
                      "litsearch/pdf_identity.py", "litsearch/pdf_notation.py",
        "litsearch/reference_export.py", "litsearch/library_import.py", "litsearch/library_check.py",
        "litsearch/pubmed_text.py",
                      "litsearch/endnote_citations.py", "litsearch/library_assistant.py", "litsearch/library_actions.py",
                      "litsearch/public_search.py", "litsearch/search_assistant.py", "litsearch/selected_checks.py",
                      "litsearch/open_access.py", "litsearch/access_batch.py", "litsearch/access_report.py",
                      "litsearch/access_checks.py", "litsearch/access_sources.py", "litsearch/access_transport.py",
                      "litsearch/access_index.py", "litsearch/access_pdf.py",
                      "litsearch/selected_report.py",
                      "litsearch/reference_demo.py", "litsearch/reference_types.py",
                      "litsearch/sources.py", "litsearch/topics.py", "litsearch/verification.py", "litsearch/__main__.py",
                      "litsearch_zotero/__init__.py","litsearch_zotero/attach_pdfs.py",
                      "litsearch_zotero/__main__.py", "litsearch_zotero/audit_missing_pdfs.py",
                      "litsearch_zotero/dynamic_citations.py", "litsearch_zotero/word_plugin.py")
    for req in required_modules:
        expected=req if kind=="wheel" else "d_pan_literature_pipeline-3.0.0/"+req
        if expected not in files: findings.append({"path":expected,"rule":"required_member_missing"})
    if kind == "sdist":
        for name in ("scripts/benchmark_tables.py", "scripts/two_column_pages.py", "scripts/chinese_pages.py",
                     "scripts/benchmark_screening.py", "docs/SCREENING_VALIDATION.md",
                     "scripts/run_reference_demo.py", "docs/REFERENCE_MANAGERS.md",
                     "docs/REVIEW_QUICKSTART.md", "docs/SYNTHESIS.md", SYNTHESIS_GUIDE,
                     "docs/CLAIM_LINKS.md",
                     "Sync-DeepSeek.cmd", "Library-Assistant.cmd", "scripts/install_skills.py",
                     "Public-Search.cmd",
                     "scripts/sync_deepseek.py", "scripts/dsh_plugin.py", "scripts/dsh_run.py",
                     "docs/DEEPSEEK_HARNESS.md", "tests/test_dsh_plugin.mjs", *DSH_FILES):
            expected = "d_pan_literature_pipeline-3.0.0/" + name
            if expected not in files:
                findings.append({"path": expected, "rule": "required_member_missing"})
        for skill in ("word-zotero-citations", "literature-research", "paper-data-extraction"):
            for member in ("SKILL.md", "agents/openai.yaml", "references/workflows.md"):
                expected = "d_pan_literature_pipeline-3.0.0/skills/" + skill + "/" + member
                if expected not in files:
                    findings.append({"path": expected, "rule": "required_skill_member_missing"})
    metadata_name=("d_pan_literature_pipeline-3.0.0.dist-info/METADATA" if kind=="wheel" else "d_pan_literature_pipeline-3.0.0/PKG-INFO")
    try:
        if metadata_name not in files:
            raise KeyError(metadata_name)
        if kind=="wheel":
            with zipfile.ZipFile(archive) as z: metadata=z.read(metadata_name).decode("utf-8")
        else:
            with tarfile.open(archive,"r:*") as t: metadata=t.extractfile(metadata_name).read().decode("utf-8")
    except (KeyError, AttributeError, UnicodeDecodeError):
        findings.append({"path":str(metadata_name),"rule":"metadata_missing_or_unreadable"}); metadata=""
    normalized={line.replace(" ", "") for line in metadata.splitlines() if line.startswith("Requires-Dist:") or line.startswith("Requires:")}
    for requirement in ("openpyxl>=3.1,<4", "pypdf>=5,<7"):
        package, constraints=requirement.split(">=",1); expected=(">="+constraints.split(",")[0], "<"+constraints.split(",")[1][1:])
        if not any(dependency_contract(line, package, expected) for line in normalized): findings.append({"path":str(metadata_name),"rule":"required_dependency_constraint_missing","detail":requirement})
    optional = {
        "writing": {"python-docx": (">=1.1", "<2")},
        "bibtex": {"bibtexparser": (">=2.1", "<3"), "pylatexenc": (">=2.10", "<3")},
        "citations": {"lxml": (">=5", "<7")},
        "tables": {"pdfplumber": (">=0.11", "<0.12")},
        "ocr": {"pdfplumber": (">=0.11", "<0.12"), "pypdfium2": (">=4.30", "<6"), "pillow": (">=10", "<13")},
        "parsing": {"pdfplumber": (">=0.11", "<0.12"), "pypdfium2": (">=4.30", "<6"),
                    "pillow": (">=10", "<13")},
    }
    for extra, requirements in optional.items():
        for package, bounds in requirements.items():
            if not any(dependency_contract(line, package, bounds, extra) for line in normalized):
                findings.append({"path":str(metadata_name), "rule":"optional_dependency_missing",
                                 "detail":extra + ":" + package})
    win32_markers = {'sys_platform=="win32"andextra=="citations"',
                     'extra=="citations"andsys_platform=="win32"'}
    has_word_bridge = False
    for line in normalized:
        requirement, _, marker = line.partition(";")
        if (dependency_contract(requirement, "pywin32", (">=306", "<400"))
                and marker.replace("'", '"') in win32_markers):
            has_word_bridge = True
    if not has_word_bridge:
        findings.append({"path":str(metadata_name), "rule":"optional_dependency_missing",
                         "detail":"citations:pywin32_windows_only"})
    entry_name = ("d_pan_literature_pipeline-3.0.0.dist-info/entry_points.txt"
                  if kind == "wheel" else "d_pan_literature_pipeline-3.0.0/d_pan_literature_pipeline.egg-info/entry_points.txt")
    expected_entries = {
        "literature-search": "litsearch.cli:main",
        "literature-synthesis": "litsearch.synthesis:main",
        "engineering-review": "litsearch.engineering:main",
        "literature-library": "litsearch.library_assistant:main",
        "literature-public-search": "litsearch.search_assistant:main",
        "literature-open-access": "litsearch.open_access:main",
        "literature-library-check": "litsearch.library_check:main",
        "literature-cite": "litsearch_zotero.dynamic_citations:main",
        "literature-evidence-audit": "litsearch.evidence_audit:main",
        "literature-cite-word": "litsearch_zotero.word_plugin:main",
        "literature-service-probe": "litsearch.service_probe:main",
        "literature-discover": "litsearch.discovery:main",
        "literature-parse": "litsearch.document_parse:main",
        "literature-parse-remote": "litsearch.document_source:main",
    }
    entries = configparser.ConfigParser(interpolation=None)
    entries.optionxform = str  # Executable names are case-sensitive on Unix.
    try:
        if entry_name not in files:
            raise KeyError(entry_name)
        if kind == "wheel":
            with zipfile.ZipFile(archive) as z: entry_text = z.read(entry_name).decode("utf-8")
        else:
            with tarfile.open(archive, "r:*") as t: entry_text = t.extractfile(entry_name).read().decode("utf-8")
        entries.read_string(entry_text)
        if (entries.defaults() or set(entries.sections()) != {"console_scripts"}
                or set(entries["console_scripts"]) - expected_entries.keys()):
            findings.append({"path": entry_name, "rule": "unexpected_tool_entrypoints"})
    except (KeyError, AttributeError, UnicodeDecodeError, configparser.Error):
        findings.append({"path":str(entry_name), "rule":"tool_entrypoints_missing_or_invalid"})
    for name, target in expected_entries.items():
        if entries.get("console_scripts", name, fallback="").strip() != target:
            findings.append({"path":str(entry_name), "rule":"tool_entrypoint_missing", "detail":name})
    return {"archive":str(archive),"kind":kind,"sha256":hashlib.sha256(archive.read_bytes()).hexdigest(),"members":names,"findings":findings,"result":"pass" if not findings else "fail"}
def main() -> int:
    p=argparse.ArgumentParser(); p.add_argument("--root",type=Path,default=Path.cwd()); p.add_argument("--prepare-stage",type=Path); p.add_argument("--archive",type=Path,action="append"); p.add_argument("--archive-only",action="store_true"); p.add_argument("--report",type=Path); a=p.parse_args(); root=a.root.resolve(); config=load_config(root)
    selected=[]; excluded=[]
    if a.prepare_stage:
        findings,selected,excluded=prepare_stage(root,a.prepare_stage.resolve(),config); checked=source_files(a.prepare_stage.resolve()) if not findings else []
        if not findings: findings+=inspect_paths(a.prepare_stage.resolve(),checked,config)+inspect_content(a.prepare_stage.resolve(),checked)
    elif a.archive_only: checked=[]; findings=[]
    else: checked=source_files(root); findings=inspect_paths(root,checked,config)+inspect_content(root,checked)
    archives=[inspect_archive(x.resolve(),config) for x in a.archive or []]; findings += [x for arc in archives for x in arc["findings"]]
    report={"root":str(root),"checked":[str(x) for x in checked],"selected":selected,"excluded":excluded,"findings":findings,"archives":archives,"result":"pass" if not findings else "fail"}; rendered=json.dumps(report,ensure_ascii=False,indent=2)+"\n"
    if a.report: a.report.parent.mkdir(parents=True,exist_ok=True); a.report.write_text(rendered,encoding="utf-8")
    print(rendered); return 0 if not findings else 1
if __name__=="__main__": raise SystemExit(main())
