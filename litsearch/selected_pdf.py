"""Recheck an original offline selection with exactly one explicit local PDF."""
from __future__ import annotations

import argparse
from dataclasses import dataclass
import os
from pathlib import Path
import re
import sys

from . import pdfs, selected_checks as checks
from .core import key_for, norm_doi
from .jsonio import _redirected
from .models import AuditEvent, Record


@dataclass(frozen=True)
class LocalPDF:
    number: int
    doi: str
    root: Path
    file: Path
    sha256: str

    def check_selection(self, selection: checks.Selection) -> checks.Choice:
        if (type(self.number) is not int or self.number < 1 or not isinstance(self.doi, str)
                or not self.doi or norm_doi(self.doi) != self.doi
                or not isinstance(self.sha256, str) or not re.fullmatch("[a-f0-9]{64}", self.sha256)):
            raise ValueError("请提供原选篇编号、原表中的完整 DOI 和 PDF 的 64 位小写 SHA-256。")
        matches = [c for c in selection.choices if c.number == self.number]
        if len(matches) != 1 or matches[0].doi != self.doi or not matches[0].retained:
            raise ValueError("编号和 DOI 必须同时指向原选篇中保留的同一条候选。")
        return matches[0]

    def checked_path(self) -> Path:
        if (not isinstance(self.root, Path) or not isinstance(self.file, Path)
                or checks.network_path(self.root) or checks.network_path(self.file)
                or ".." in self.root.parts or ".." in self.file.parts
                or any(p.anchor and not p.is_absolute() for p in (self.root, self.file))):
            raise ValueError("请指定本机 PDF 库和其中的原件。")
        root = self.root.absolute()
        path = root / self.file
        if os.name == "nt" and any(":" in part for part in path.parts[1:]):
            raise ValueError("请指定普通文件。")
        try:
            if (path.suffix.lower() == ".pdf" and path.is_relative_to(root)
                    and not any(_redirected(p) for p in (*reversed(path.parents), path))
                    and root.is_dir() and path.is_file() and path.resolve(strict=True).is_relative_to(root.resolve())
                    and 0 < path.stat().st_size <= pdfs._MAX_PDF_READ_BYTES):
                return path
        except (OSError, RuntimeError) as exc:
            raise ValueError("无法读取指定的本地 PDF，请核对文件位置。") from exc
        raise ValueError("请选择 PDF 库内未重定向的普通 PDF 文件，最大 50 MiB。")

    def extract(self, selection: checks.Selection, merged: list[Record], candidates: list[Record],
                max_pages: int) -> list[AuditEvent]:
        choice = self.check_selection(selection)
        # SelectedChecks.targets already compared the complete choices on this replay.
        # Check the current record again after registry updates and batch notices.
        if self.number > len(merged):
            raise ValueError("重放后没有找到相同编号。")
        rec = merged[self.number - 1]
        if (norm_doi(rec.doi) != self.doi or (choice.pmid and rec.pmid != choice.pmid)
                or sum(norm_doi(r.doi) == self.doi for r in merged) != 1
                or not any(r is rec for r in candidates) or rec.identity_status != "verified" or rec.pdf_file
                or checks._needs_review(rec) or rec.relevance_status in ("excluded_document", "document_type_check")):
            raise ValueError("本次未能唯一核对该候选，请先检查核验快照、书目冲突、文献类型和出版通知。")
        path = self.checked_path()
        # Never pass the directory to the resolver. A failed binding must not try another file.
        rec.pdf_file = str(path)
        try:
            events = pdfs.enrich_from_pdfs([rec], max_pages=max_pages, expected_sha256=self.sha256)
            if rec.pdf_identity_status != "matched":
                reason = events[-1].message if events else "请核对首页题名和 DOI。"
                raise ValueError(f"指定的 PDF 未通过身份核对。{reason}")
            if (rec.pdf_sha256 != self.sha256 or self.checked_path() != path
                    or pdfs._sha256_file(path, max_bytes=pdfs._MAX_PDF_READ_BYTES) != self.sha256):
                raise ValueError("PDF 与给定的校验值不符或已变动，请核对原件后重试。")
        except BaseException:
            rec.pdf_file = ""
            pdfs._clear_pdf_derivatives(rec)
            raise
        events.append(AuditEvent("pdf_identity", "success", "已核对原选篇指定的单份 PDF 和文件校验值",
                                 source="existing_pdf", record_key=key_for(rec), url=str(path)))
        return events


class _Once(argparse.Action):
    def __call__(self, parser, namespace, values, option_string=None):
        if getattr(namespace, self.dest) is not None or values == "":
            parser.error(f"请仅提供一个非空的 {option_string or '原选篇核验目录'}")
        setattr(namespace, self.dest, values)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="在原选篇的本地快照范围内补查一份 PDF。仅生成待审材料。",
                                     allow_abbrev=False)
    parser.add_argument("selection", action=_Once, help="原联网选篇核验目录，包含 capture、cache 和 screen")
    parser.add_argument("--number", required=True, action=_Once, type=int, help="原选篇的编号")
    parser.add_argument("--doi", required=True, action=_Once, help="同一行原 DOI")
    parser.add_argument("--pdf-dir", required=True, action=_Once, help="本地 PDF 库")
    parser.add_argument("--pdf-file", required=True, action=_Once, help="相对 PDF 库的文件名或库内绝对路径")
    parser.add_argument("--source-sha256", required=True, action=_Once, help="这份 PDF 的 SHA-256")
    parser.add_argument("--out-parent", required=True, action=_Once, help="在原任务之外创建复核目录")
    args = parser.parse_args(argv)
    binding = LocalPDF(args.number, args.doi, Path(args.pdf_dir), Path(args.pdf_file), args.source_sha256.lower())
    try:
        result = checks.run(checks.SavedSelection(Path(args.selection)), Path(args.out_parent), local_pdf=binding)
    except (OSError, ValueError) as exc:
        print(f"无法完成单篇复核。{exc}", file=sys.stderr)
        return 1
    print(result.message)
    print(result.report.parent / "selected_review.html")
    print(result.report)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
