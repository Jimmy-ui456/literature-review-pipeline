"""Sync a native DeepSeek Harness plugin, or explicitly publish legacy workspace skills."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys
import tempfile

if __package__:
    from . import install_skills as installer
else:
    import install_skills as installer

ROOT = Path(__file__).resolve().parents[1]
RUNNER = ROOT / "scripts" / "dsh_run.py"
OWNER = "literature-search/deepseek-harness"
EXAMPLES = {
    "literature-research": "litsearch.discovery",
    "paper-data-extraction": "litsearch.document_parse",
    "word-zotero-citations": "litsearch_zotero.dynamic_citations",
}


def check_runtime(python: Path) -> dict:
    result = subprocess.run(
        [str(python), "-I", "-B", "-X", "utf8", str(RUNNER), "--probe"],
        cwd=ROOT, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=45,
    )
    if result.returncode:
        raise ValueError('请检查 Python 3.10+ 和项目依赖 .[parsing,citations]。\n' + result.stderr.strip())
    info = json.loads(result.stdout)
    if info.get("source") != str(ROOT):
        raise ValueError("运行入口未绑定当前源码")
    return info


def launch_prefix(python: Path, runner: Path) -> str:
    if os.name == "nt":
        def quote(path: Path) -> str:
            return "'" + str(path).replace("'", "''") + "'"
        return f"& {quote(python)} -I -X utf8 {quote(runner)}"
    return shlex.join([str(python), "-I", "-X", "utf8", str(runner)])


def render_skill(name: str, raw: bytes, python: Path) -> bytes:
    source = raw.decode("utf-8-sig").replace("\r\n", "\n")
    front, separator, body = source.partition("\n---\n")
    if (not front.startswith("---\n") or not separator
            or not re.search(rf"(?m)^name: +{re.escape(name)} *$", front)
            or not re.search(r"(?m)^description: +\S", front) or not body.strip()):
        raise ValueError(f"{name} 的 SKILL.md 缺少正确的名称、描述或正文")
    language = "powershell" if os.name == "nt" else "sh"
    hint = f"""
## DeepSeek Harness 本机入口

以下正文和 references 中的 `python -m` 示例都用下面的启动方式，保留 `-m` 后的模块名和实际参数。工作目录保持在用户项目内，使用新输出目录。启动器从当前源码加载模块。

```{language}
{launch_prefix(python, RUNNER)} -m {EXAMPLES[name]} --help
```
"""
    return (front + separator + hint + body).encode("utf-8")


def bundle(source: Path, name: str, python: Path) -> tuple[dict[str, bytes], dict]:
    folder = source / name
    files = {}
    for path in sorted(installer.skill_files(folder)):
        rel = path.relative_to(folder).as_posix()
        if rel == "agents/openai.yaml":
            continue
        data = path.read_bytes()
        files[rel] = render_skill(name, data, python) if rel == "SKILL.md" else data
    if "references/workflows.md" not in files:
        raise ValueError(f"{name} 缺少 references/workflows.md")
    runtime = {
        "schema_version": 2, "owner": OWNER, "python": str(python), "runner": str(RUNNER),
        "managed_files": {key: hashlib.sha256(data).hexdigest() for key, data in files.items()},
    }
    return files, runtime


def previous(folder: Path) -> dict:
    try:
        runtime = installer.validate_managed(folder)
        if runtime.get("owner") != OWNER:
            raise ValueError("目标不属于本项目的 DeepSeek 适配器")
        if set(runtime) != {"schema_version", "owner", "python", "runner", "managed_files"}:
            raise ValueError("runtime.json 存在额外配置或缺少字段")
        # The installer inventory covers SKILL.md, but intentionally excludes runtime.json.
        # Compare the previous binding to the previous command so a project can still move.
        if not all(isinstance(runtime[key], str) for key in ("python", "runner")):
            raise ValueError("运行环境路径无效")
        saved = launch_prefix(Path(runtime["python"]), Path(runtime["runner"]))
        if saved not in (folder / "SKILL.md").read_text(encoding="utf-8"):
            raise ValueError("runtime.json 的运行环境已被单独修改")
        return runtime
    except ValueError as exc:
        raise ValueError(f"已保护本地内容，请先核对 {folder}。{exc}") from exc


def sync(source: Path, workspace: Path, python: Path, *, check: bool = False) -> list[str]:
    destination = Path(os.path.abspath(workspace)) / ".dsh" / "skills"
    if any(installer.redirected(p) for p in (source, destination, *destination.parents)):
        raise ValueError("技能路径不能经过链接或目录联接")
    if not workspace.is_dir():
        raise ValueError(f"工作区不存在，请检查路径 {workspace}")
    bundles = {name: bundle(source, name, python) for name in installer.SKILLS}
    changed = []
    for name, (_, runtime) in bundles.items():
        target = destination / name
        if installer.redirected(target) or (destination / (name + ".md")).exists():
            raise ValueError(f"目标存在同名技能或链接，请先核对 {target}")
        if not target.exists() or previous(target) != runtime:
            changed.append(name)
    if check or not changed:
        return changed

    def prepare(name: str, folder: Path) -> None:
        files, runtime = bundles[name]
        for rel, data in files.items():
            target = folder / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
        (folder / "runtime.json").write_text(
            json.dumps(runtime, ensure_ascii=False, indent=2) + "\n", encoding="utf-8",
        )

    installer.publish_skills(destination, tuple(changed), prepare, update=True, validate_previous=previous)
    return changed


def legacy_skills(workspace: Path) -> list[Path]:
    """Validate all legacy destinations before a plugin installation can change anything."""
    if not workspace.is_dir():
        raise ValueError(f"工作区不存在 {workspace}")
    destination = Path(os.path.abspath(workspace)) / ".dsh" / "skills"
    if any(installer.redirected(p) for p in (destination, *destination.parents)):
        raise ValueError("工作区技能目录不能经过链接或目录联接")
    managed = []
    for name in installer.SKILLS:
        target = destination / name
        flat = destination / (name + ".md")
        if installer.redirected(target) or installer.redirected(flat) or flat.exists():
            raise ValueError(f"已保护同名技能或链接，请核对 {target}")
        if target.exists():
            previous(target)
            managed.append(target)
    return managed


def archive_legacy(workspace: Path, targets: list[Path]) -> Path:
    """Move just the verified copies outside Harness discovery. Roll back as a batch."""
    destination = targets[0].parent
    lock = destination / ".literature-skills-install.lock"
    with lock.open("x", encoding="utf-8") as handle:
        handle.write(str(os.getpid()))
    moved = []
    try:
        if legacy_skills(workspace) != targets:
            raise ValueError("工作区技能已变化，请重新检查。")
        backup = Path(tempfile.mkdtemp(prefix="literature-skills-backup-", dir=destination.parent))
        for source in targets:
            previous(source)
            saved = backup / source.name
            source.rename(saved)
            moved.append((source, saved))
        return backup
    except Exception:
        for source, saved in reversed(moved):
            saved.rename(source)
        raise
    finally:
        lock.unlink()


def sync_plugin(args, workspace: Path, python: Path) -> int:
    if __package__:
        from . import dsh_plugin
    else:
        import dsh_plugin
    existing = legacy_skills(workspace)
    for name in installer.SKILLS:
        bundle(ROOT / "skills", name, python)
    home = Path(os.environ.get("DSH_HOME") or Path.home() / ".dsh")
    changes = dsh_plugin.sync_package(ROOT, home, args.profile, python, cli=args.dsh, check=args.check)
    if existing and not args.check:
        print(f"原工作区技能已备份到  {archive_legacy(workspace, existing)}")
    print(f"DeepSeek Harness  ·  {args.profile}  ·  文献检索与证据整理")
    if changes:
        print(("待同步  " if args.check else "已同步  ") + ", ".join(changes))
        if not args.check:
            print("请在插件页核对启用状态。若 DSH 仍显示旧版，请重启应用。")
    else:
        print("本地插件内容与当前项目一致。")
    if args.check and existing:
        print("待备份的旧工作区技能  " + ", ".join(p.name for p in existing))
    return int(args.check and bool(changes or existing))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workspace", type=Path, default=ROOT, help="Directory selected in Harness")
    parser.add_argument("--python", type=Path, default=Path(sys.executable), help="Python with project dependencies")
    parser.add_argument("--check", action="store_true", help="Read-only check; exit 1 if sync is needed")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--plugin", action="store_true", help="Install a standalone native plugin with DSH")
    mode.add_argument("--skills", action="store_true", help="Use legacy workspace skills only")
    parser.add_argument("--profile", default="desktop", help="DSH profile for native installation")
    parser.add_argument("--dsh", type=Path, help="Absolute path to the DSH CLI")
    args = parser.parse_args(argv)
    python = args.python.absolute()  # Preserve venv symlinks on Unix.
    workspace = args.workspace.absolute()
    try:
        info = check_runtime(python)
        if args.plugin or (not args.skills and os.environ.get("LITSEARCH_DSH_MODE") == "plugin"):
            if info["missing_optional"]:
                print("可选功能缺少依赖  " + ", ".join(info["missing_optional"]))
            return sync_plugin(args, workspace, python)
        changed = sync(ROOT / "skills", workspace, python, check=args.check)
    except (ValueError, OSError, subprocess.TimeoutExpired) as exc:
        print(f"DeepSeek Harness 同步失败。{exc}", file=sys.stderr)
        return 2
    print(f"DeepSeek Harness  ·  {workspace / '.dsh' / 'skills'}")
    print(f"直接使用本地源码  {info['source']}")
    if not (workspace / ".git").exists():
        ancestor = next((path for path in workspace.parents if (path / ".git").exists()), None)
        if ancestor:
            print(f"注意，Harness 可能按上级 Git 根目录查找技能。请核对工作区 {ancestor}")
    if info["missing_optional"]:
        print("可选功能缺少依赖  " + ", ".join(info["missing_optional"]))
    if not info["tesseract"]:
        print("未找到 Tesseract，扫描件 OCR 需单独配置。")
    if changed:
        print(("待同步  " if args.check else "已同步  ") + ", ".join(changed))
    else:
        print(f"{len(installer.SKILLS)} 个技能均已是最新版本。")
    return 1 if args.check and changed else 0


if __name__ == "__main__":
    raise SystemExit(main())
