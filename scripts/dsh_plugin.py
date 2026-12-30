"""Build and install a standalone developer snapshot through the DSH CLI."""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tarfile
import tempfile

if __package__:
    from . import build_release as release, install_skills as installer
else:
    import build_release as release
    import install_skills as installer

NAME = "dsh-literature-search"


def find_cli(explicit: Path | None) -> Path:
    override = explicit or os.environ.get("LITSEARCH_DSH_CLI")
    if override:
        path = Path(override)
        if path.is_absolute() and path.is_file():
            return path
        raise ValueError("请提供 dsh 命令的绝对路径。")
    if os.name == "nt":
        import winreg
        uninstall = r"Software\Microsoft\Windows\CurrentVersion\Uninstall"
        for hive in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
            try:
                with winreg.OpenKey(hive, uninstall) as apps:
                    for index in range(winreg.QueryInfoKey(apps)[0]):
                        try:
                            with winreg.OpenKey(apps, winreg.EnumKey(apps, index)) as key:
                                if winreg.QueryValueEx(key, "DisplayName")[0] != "DeepSeek Harness":
                                    continue
                                path = Path(winreg.QueryValueEx(key, "InstallLocation")[0])
                                cli = path / "resources/runtime/cli/bin/dsh.cmd"
                                if path.is_absolute() and cli.is_file():
                                    return cli
                        except OSError:
                            continue
            except OSError:
                continue
    if command := shutil.which("dsh"):
        return Path(command).absolute()
    raise ValueError("未找到 DSH，请先安装或用 --dsh 指定官方 dsh 命令。")


def safe_path(path: Path) -> None:
    if any(installer.redirected(p) for p in (path, *path.parents)):
        raise ValueError(f"为保护源码和用户文件，不能替换链接或目录联接。请核对 {path}")


def installed_archive(profile: Path) -> Path | None:
    """Never replace a source link, an unrelated install or a disabled bundle."""
    meta = profile / "package.json"
    folder = profile / "node_modules" / NAME
    safe_path(meta)
    safe_path(folder)
    if not meta.is_file():
        raise ValueError(f"请先打开一次对应的 DSH 配置，未找到 {meta}")
    profile_info = json.loads(meta.read_text(encoding="utf-8-sig"))
    spec = profile_info.get("dependencies", {}).get(NAME)
    if spec is None and not folder.exists():
        return None
    if not isinstance(spec, str) or not spec.startswith("file:") or not spec.lower().endswith(".tgz"):
        raise ValueError("已有不同来源的同名插件。请在 DSH 插件页管理该版本，已保留原配置。")
    if NAME not in profile_info.get("dsh", {}).get("profile", {}).get("bundles", []):
        raise ValueError("文献检索插件已停用。若要同步，请先在 DSH 启用插件。")
    # A package manager replacing a Windows junction can affect its target.
    # Check descendants without following them, even for an earlier tarball.
    pending = [folder] if folder.is_dir() else []
    while pending:
        for entry in pending.pop().iterdir():
            if installer.redirected(entry):
                raise ValueError(f"已保留含链接的插件目录 {folder}")
            if entry.is_dir():
                pending.append(entry)
    return Path(os.path.abspath(profile / Path(spec[5:]).expanduser()))


def matches_installed(archive: Path, profile: Path) -> bool:
    """Verify DSH actually installed the snapshot, even if its version did not change."""
    folder = profile / "node_modules" / NAME
    safe_path(folder)
    with tarfile.open(archive, "r:gz") as package:
        for member in package:
            # Compare only regular files from the freshly built archive. Never extract it.
            if not member.isfile() or not member.name.startswith("package/") or ".." in Path(member.name).parts:
                return False
            dest = folder / member.name[len("package/"):]
            if not dest.is_file() or installer.redirected(dest) or dest.read_bytes() != package.extractfile(member).read():
                return False
    return True


def prepare(root: Path, temporary: Path) -> Path:
    staged = temporary / "source"
    selected, _ = release.checked_stage(root, staged, release.load_config(root))
    return release.plugin_package(staged, temporary, selected)


def sync_package(root: Path, home: Path, profile_name: str, python: Path,
                 *, cli: Path | None = None, check: bool = False) -> list[str]:
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]*", profile_name):
        raise ValueError("DSH 配置名称无效")
    home = Path(os.path.abspath(home))
    profile = home / "profiles" / profile_name
    cache = home / "literature-search"
    runtime = cache / "python.json"
    safe_path(runtime)
    binding = {"owner": NAME, "python": str(python)}
    current = None
    if runtime.exists():
        current = json.loads(runtime.read_text(encoding="utf-8"))
        if not isinstance(current, dict) or current.get("owner") != NAME or set(current) != set(binding):
            raise ValueError(f"已保留未知的本地解释器配置 {runtime}")
    previous = installed_archive(profile)
    with tempfile.TemporaryDirectory(prefix="literature-dsh-") as tmp:
        package = prepare(root, Path(tmp))
        if previous:
            installed = profile / "node_modules" / NAME / "package.json"
            if installed.is_file():
                old = release.plugin_version(json.loads(installed.read_text(encoding="utf-8")))
                new = release.plugin_version(json.loads((Path(tmp) / "source/package.json").read_text(encoding="utf-8")))
                if tuple(map(int, old.split("."))) > tuple(map(int, new.split("."))):
                    raise ValueError(f"已安装的 v{old} 高于本地 v{new}，已阻止降级。")
        digest = installer.digest(package)
        target = cache / "packages" / (digest + ".tgz")
        safe_path(target)
        if target.exists() and installer.digest(target) != digest:
            raise ValueError(f"本地安装包摘要不符，已停止同步 {target}")
        changed = not (previous == target and target.is_file() and matches_installed(package, profile))
        actions = ([NAME] if changed else []) + (["Python"] if current != binding else [])
        if check or not actions:
            return actions
        if changed:
            executable = find_cli(cli)
            if os.name == "nt" and executable.suffix.lower() in {".cmd", ".bat"}:
                if any(char in str(target) + str(executable) for char in '&|<>^%!"\r\n'):
                    raise ValueError("安装路径含命令行特殊字符，请改用 DSH 插件窗口。")
            target.parent.mkdir(parents=True, exist_ok=True)
            if not target.exists():
                with target.open("xb") as handle:
                    handle.write(package.read_bytes())
            if installed_archive(profile) != previous:
                raise ValueError("插件来源已变化，请重新同步。")
            # Use DSH's own package manager and profile lock. Never patch a running profile.
            result = subprocess.run(
                [str(executable), "plugin", "--profile", profile_name, "add", str(target)],
                env={**os.environ, "DSH_HOME": str(home)}, cwd=target.parent, timeout=180,
            )
            if result.returncode or installed_archive(profile) != target or not matches_installed(package, profile):
                raise ValueError("未能验证 DSH 已安装当前插件，旧工作区技能已保留。请检查插件页。")
        if current != binding:
            cache.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(mode="w", dir=cache, encoding="utf-8", delete=False) as handle:
                json.dump(binding, handle, ensure_ascii=False)
            Path(handle.name).replace(runtime)
        return actions
