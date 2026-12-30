"""Prepare and check a review offline, from outline to source-linked working copies."""
from __future__ import annotations

import argparse
import json
import sys
from collections import Counter
from pathlib import Path
from tempfile import TemporaryDirectory

from .discovery import execute
from .outputs import _write_csv
from .synthesis_draft import (CHANGE_COLUMNS, draft_text, read_draft, read_previous, review_draft,
                              revision_notes, revision_state)
from .synthesis_export import write_manuscript
from .synthesis_plan import (LEAD_COLUMNS, LEAD_GROUPS, assign, find_leads, initial_outline, normalize_outline,
                             recovery_plans)
from .synthesis_report import write_report, write_tables
from .synthesis_repeats import write_check_index
from .synthesis_sources import MAX_SYNTHESIS_JSON_BYTES, digest, load_catalog, read_json


def _save(path: Path, value: object) -> None:
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False) + "\n", encoding="utf-8")
    # Measure the actual UTF-8 bytes including native newlines. Omit formatting
    # only when it prevents reopening. read_previous still enforces the limit.
    if path.stat().st_size > MAX_SYNTHESIS_JSON_BYTES:
        compact = json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")
        if len(compact) > MAX_SYNTHESIS_JSON_BYTES:
            label = "规范化后的大纲" if path.name == "outline.json" else "生成的版本记录"
            raise ValueError(f"{path.name} {label}超出读取上限。去掉排版空白后仍有 {len(compact)} 字节，"
                             f"上限为 {MAX_SYNTHESIS_JSON_BYTES} 字节。请在副本中拆分大纲后重试。")
        path.write_bytes(compact)


def prepare(out: Path, *, runs: tuple[Path, ...] = (), outline_file: Path | None = None,
            title: str = "", terms: list[str] | None = None, draft: Path | None = None,
            previous: Path | None = None, lock: tuple[str, ...] = (), unlock: tuple[str, ...] = ()) -> dict:
    if out.exists() or out.is_symlink():
        raise ValueError("请使用尚不存在的新结果目录，保留之前的工作")
    if any(out.resolve().is_relative_to(folder.resolve()) for folder in (*runs, previous) if folder):
        raise ValueError("新结果目录不能放在输入结果或上一版目录中")
    if (outline_file or previous) and (title or terms):
        raise ValueError("继续已有大纲时请直接在大纲中修改题目和检索词")
    # An edited outline can be checked before replaying any screening results.
    supplied = normalize_outline(read_json(outline_file)) if outline_file else None
    older = read_previous(previous) if previous else None
    catalog = load_catalog(list(runs))
    if outline_file:
        outline = supplied
    else:
        raw = older.outline if older else initial_outline(catalog, title, terms)
        outline = normalize_outline(raw)
    items = assign(outline, catalog)
    leads = find_leads(items, catalog)
    plans = recovery_plans(items, outline["sources"])
    edited = read_draft(draft, outline) if draft else None
    blocks = review_draft(items, set(catalog.claims), older, edited, set(lock), set(unlock), title=outline["title"])
    changes = revision_notes(outline, blocks, older)
    linked = {row.uid for item in items for row in item.linked}
    groups = Counter(lead["复核分组"] for lead in leads)
    revisions = Counter(row["状态"] for row in changes)
    summary = {
        "runs": len(runs), "claims": len(catalog.claims), "linked": len(linked),
        "unused": sum(not row.caution and uid not in linked for uid, row in catalog.claims.items()),
        "withheld": sum(bool(c.caution) for c in catalog.claims.values()),
        "points": len(items), "gaps": sum(bool(item.gaps) for item in items),
        "blocked_links": sum(len(item.rejected) for item in items),
        "planned_terms": sum(len(plan["terms"]) for plan in plans), "plans": len(plans),
        "planned_dois": sum(len(plan["dois"]) for plan in plans),
        "deferred_dois": len({doi for item in items for doi in item.deferred_dois}),
        "network_requests": 0, "locked": sum(block.locked for block in blocks),
        "lead_rows": len(leads), "lead_matches": sum(sum(item.next_steps.values()) for item in items),
        "lead_groups": {key: groups[label] for key, label in LEAD_GROUPS.items()},
        "change_rows": len(changes), "added_points": revisions["新增"],
        "changed_points": revisions["变更"], "removed_points": revisions["移除"],
    }
    lines = {block.item.uid: block.lines for block in blocks}
    state = {"outline": digest(outline), "draft": digest(lines), "locked": sorted(b.item.uid for b in blocks if b.locked),
             "parent": older.version if older else None, "inputs": catalog.runs}
    state.update(revision_state(blocks))
    points = [{"id": b.item.uid, "gaps": b.item.gaps, "linked": [r.uid for r in b.item.linked],
               "rejected": b.item.rejected, "suggested": b.item.suggestions, "papers": b.item.papers,
               "deferred_dois": b.item.deferred_dois,
               "exported": b.exportable, "change": b.changes, "locked": b.locked, "next_steps": b.item.next_steps,
               "issues": [{"line": n, "level": level, "reason": why} for n, level, why in b.findings()]}
              for b in blocks]
    out.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=out.parent, prefix=".synthesis-") as directory:
        folder = Path(directory) / "work"
        folder.mkdir()
        _save(folder / "outline.json", outline)
        (folder / "draft.txt").write_text(draft_text(blocks), encoding="utf-8")
        for plan in plans:
            execute(plan.pop("plan"), (folder / plan["file"]).parent)
        write_tables(folder, blocks, catalog)
        _write_csv(folder / "reading_leads.csv", leads, LEAD_COLUMNS)
        if older:
            _write_csv(folder / "changes.csv", changes, CHANGE_COLUMNS)
        summary.update(write_check_index(folder, catalog, leads))
        summary.update(write_manuscript(folder, outline["title"], blocks))
        write_report(folder, outline, catalog, blocks, summary, plans, leads, changes if older else None)
        _save(folder / "synthesis_manifest.json", {"schema_version": 2, "state": state, "version": digest(state),
                                                  "summary": summary, "points": points, "search": plans})
        # Publish only a version that can actually be reopened with its locks.
        read_previous(folder)
        if out.exists():
            raise ValueError("输出目录已存在，请另选新目录")
        folder.rename(out)
    return summary


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="综述编排。按章节关联已审论点，规划补检索并核对工作稿。全程离线。")
    parser.add_argument("--run", type=Path, action="append", default=[], help="已完成的主管线结果目录，可多次指定")
    parser.add_argument("--outline", type=Path, help="编辑后的大纲 JSON")
    parser.add_argument("--title", default="", help="首次规划的题目")
    parser.add_argument("--keyword", action="append", help="首次规划的检索词，可重复")
    parser.add_argument("--previous", type=Path, help="上一版综述编排目录，继续保留已有文字和锁定状态")
    parser.add_argument("--draft", type=Path, help="已编辑的 draft.txt 副本")
    parser.add_argument("--lock", action="append", default=[], help="人工核对后锁定上一版的指定问题编号，可重复")
    parser.add_argument("--unlock", action="append", default=[], help="明确解除上一版指定问题的锁定，可重复")
    parser.add_argument("--out-dir", type=Path, required=True, help="尚不存在的新结果目录")
    args = parser.parse_args(argv)
    try:
        summary = prepare(args.out_dir, runs=tuple(args.run), outline_file=args.outline, title=args.title,
                          terms=args.keyword, draft=args.draft, previous=args.previous,
                          lock=tuple(args.lock), unlock=tuple(args.unlock))
    except (ValueError, OSError) as exc:
        print(f"综述编排未完成。{exc}", file=sys.stderr)
        return 1
    print(json.dumps({**summary, "report": str((args.out_dir / "index.html").resolve())}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
