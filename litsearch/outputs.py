from __future__ import annotations

import csv
import hashlib
import html
import io
import json
import os
import re
import uuid
from collections import Counter
from contextlib import contextmanager
from dataclasses import fields
from itertools import groupby
from pathlib import Path
from typing import Any, BinaryIO, Callable, Iterable, Iterator, TextIO

from .core import subsection_summary_cn
from .jsonio import MAX_INPUT_JSON_BYTES, loads, read_bounded
from .models import SOURCE_QUARANTINE, AuditEvent, Record
from .source_notices import distinct_links


TABLE_HEADERS = [
    "序号",
    "文献层级",
    "标题",
    "期刊",
    "年份及期卷号",
    "通讯作者",
    "方法策略与对应成果",
    "产品",
    "产量核对状态（非自动结论）",
    "证据页码",
    "DOI",
    "筛选理由",
    "可靠性与参考价值",
]
_KEYWORD_LABELS = {"方法策略与对应成果": "证据核对提示", "产品": "检索主题",
                   "产量核对状态（非自动结论）": "数值核对状态"}
KEYWORD_TABLE_HEADERS = [_KEYWORD_LABELS.get(label, label) for label in TABLE_HEADERS]
_CELL_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ufffe\uffff]")


def excel_safe(value: Any) -> Any:
    """Prevent untrusted metadata from becoming a spreadsheet formula."""

    if not isinstance(value, str):
        return value
    # Printable strings cannot contain these controls. Bound the precheck
    # so a hidden character at the end of a long note never costs a second scan.
    if type(value) is not str or len(value) > 128 or not value.isprintable():
        value = _CELL_CONTROL.sub("", value)
    stripped = value.lstrip()
    if stripped.startswith(("=", "+", "-", "@")):
        return "'" + value
    return value


@contextmanager
def _atomic_text_writer(path: Path, *, encoding: str = "utf-8", newline: str | None = None,
                        buffering: int = -1) -> Iterator[TextIO]:
    temporary = path.with_name(path.name + f".{uuid.uuid4().hex}.part")
    handle = temporary.open("x", encoding=encoding, newline=newline, buffering=buffering)
    try:
        with handle:
            yield handle
        os.replace(temporary, path)
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise


def _atomic_write_text(path: Path, text: str, *, encoding: str = "utf-8") -> None:
    with _atomic_text_writer(path, encoding=encoding) as handle:
        handle.write(text)


def write_discovery_provenance(path: Path, provenance: dict[str, Any]) -> None:
    """Write the same compact object without encoding all observations in a single string."""
    encode = json.JSONEncoder(ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode
    batch = 16
    if not any(isinstance(value, list) and len(value) > batch for value in provenance.values()):
        _atomic_write_text(path, encode(provenance) + "\n")
        return
    with _atomic_text_writer(path) as handle:
        handle.write("{")
        for index, (key, value) in enumerate(provenance.items()):
            if index:
                handle.write(",")
            if not isinstance(value, list) or len(value) <= batch or not isinstance(key, str):
                # Keep the standard encoder's key escaping and scalar formatting.
                handle.write(encode({key: value})[1:-1])
                continue
            handle.write(encode(key) + ":[")
            for start in range(0, len(value), batch):
                if start:
                    handle.write(",")
                handle.write(encode(value[start:start + batch])[1:-1])
            handle.write("]")
        handle.write("}\n")


_RECORD_FIELDS = tuple(field.name for field in fields(Record))


def _row_batches(rows: Iterable[dict]) -> Iterator[list[dict]]:
    """Bound both ordinary rows and nested cards per pretty-printed block."""
    batch, weight = [], 0
    for row in rows:
        size = len(row.get("evidence", ())) + len(row.get("cards", ()))
        if batch and (len(batch) >= 128 or weight + size > 256):
            yield batch
            batch, weight = [], 0
        batch.append(row)
        weight += size
    if batch:
        yield batch


@contextmanager
def _array_writer(handle: TextIO, *, newline: bool = False) -> Iterator[Callable[[str], None]]:
    """Each array owns its separators, even when two files share a block."""
    handle.write("[")
    started = False

    def append(block: str) -> None:
        nonlocal started
        handle.write(",\n" if started else "\n")
        handle.write(block)
        started = True

    yield append
    handle.write("\n]" if started else "]")
    if newline:
        handle.write("\n")


def _json_block(batch: list[dict]) -> str:
    # Omit only the outer "[\n" and "\n]".
    return json.dumps(batch, ensure_ascii=False, indent=2, allow_nan=False)[2:-2]


def _append_rows(rows: Iterable[dict], *writers: Callable[[str], None]) -> None:
    for batch in _row_batches(rows):
        block = _json_block(batch)
        for append in writers:
            append(block)
        del block


def _write_json_array(path: Path, rows: Iterable[dict], *, newline: bool = False) -> None:
    with _atomic_text_writer(path) as handle, _array_writer(handle, newline=newline) as append:
        _append_rows(rows, append)


def _record_rows(records: Iterable[Record]) -> Iterator[dict]:
    for record in records:
        yield {name: getattr(record, name) for name in _RECORD_FIELDS}


def write_records_json(path: Path, records: list[Record], *, checkpoint: bool = False) -> bytes | None:
    """Write a JSON array. Only a nonempty checkpoint returns a body digest."""
    path.parent.mkdir(parents=True, exist_ok=True)
    if checkpoint:
        return _write_checkpoint(path, records)
    _write_json_array(path, _record_rows(records), newline=True)
    return None


def _ordered_subset(kept: list[Record], screened: list[Record]) -> bool:
    """Use one advancing iterator so repeated objects must match distinct positions."""
    source = iter(screened)
    for target in kept:
        if not any(row is target for row in source):
            return False
    return True


@contextmanager
def _record_outputs(out: Path, kept: list[Record], screened: list[Record] | None) -> Iterator[None]:
    """Publish candidates before their reports, and the full screen only after the reports."""
    candidates = out / "literature_records.json"
    full = out / "all_screened_records.json"
    # Abstract recovery can append a record out of order. Never match by value or DOI.
    if screened is None or not kept or not _ordered_subset(kept, screened):
        write_records_json(candidates, kept)
        yield
        if screened is not None:
            write_records_json(full, screened)
        return

    remaining = iter(kept)
    target: Record | None = next(remaining)

    def selected(record: Record) -> bool:
        nonlocal target
        if record is not target:
            return False
        target = next(remaining, None)
        return True

    with _atomic_text_writer(full) as screen_file:
        with (_atomic_text_writer(candidates) as kept_file,
              _array_writer(screen_file, newline=True) as append_all,
              _array_writer(kept_file, newline=True) as append_kept):
            for included, group in groupby(screened, selected):
                if included:
                    _append_rows(_record_rows(group), append_all, append_kept)
                else:
                    _append_rows(_record_rows(group), append_all)
        # Defer replacement, but release the handle before the spreadsheet is built.
        screen_file.close()
        yield


def _checked_screen_file(folder: Path, manifest: dict, *, retained: bool) -> tuple[bytes, str]:
    path = folder / ("literature_records.json" if retained else "all_screened_records.json")
    hashes = manifest.get("record_files_sha256")
    if not isinstance(hashes, dict) or path.name not in hashes:
        raise ValueError("需要包含筛选记录 SHA-256 校验值的运行清单")
    mismatch = "筛选记录超出大小限制或与运行清单不一致"
    raw = read_bounded(path, MAX_INPUT_JSON_BYTES, mismatch)
    checksum = hashlib.sha256(raw).hexdigest()
    if checksum != hashes[path.name]:
        raise ValueError(mismatch)
    return raw, checksum


def _check_screen_count(manifest: dict, size: int | None, *, retained: bool) -> None:
    count = manifest["counts"].get("retained" if retained else "deduplicated")
    if type(count) is not int or count != size:
        raise ValueError("筛选记录格式或条数与清单不一致")


def recheck_retained_copy(folder: Path, manifest: dict, checksum: str, count: int) -> None:
    """Re-read an exact copy of previously validated candidate rows before reusing their signatures."""
    recheck_screen_copy(folder, manifest, checksum, count, retained=True)


def recheck_screen_copy(folder: Path, manifest: dict, checksum: str, count: int, *, retained: bool) -> None:
    """Bind previously validated content to the bytes and count of this particular file."""
    _, actual = _checked_screen_file(folder, manifest, retained=retained)
    if actual != checksum:
        raise ValueError("筛选记录超出大小限制或与运行清单不一致")
    _check_screen_count(manifest, count, retained=retained)


def checked_screen_rows(folder: Path, manifest: dict, *, retained: bool = False) -> list[dict]:
    """Read a saved output for local comparison only. Never restore approval or verification from it."""
    raw, _ = _checked_screen_file(folder, manifest, retained=retained)
    data = loads(raw)
    del raw
    _check_screen_count(manifest, len(data) if isinstance(data, list) else None, retained=retained)
    if any(not isinstance(item, dict) or "evidence" not in item for item in data):
        raise ValueError("筛选记录格式或条数与清单不一致")
    return data


class CheckpointError(OSError):
    """Local persistence failures are fatal even if a search source is optional."""


_EOL = os.linesep.encode("ascii")
_ARRAY_START = b"[" + _EOL
_ARRAY_END = _EOL + b"]" + _EOL


def _write_checkpoint(path: Path, records: list[Record]) -> bytes:
    """Compare a single block directly. Never hold a whole multi-block page."""
    if not records:
        raise CheckpointError(f"检索批次为空：{path.name}")
    original = None
    digest = hashlib.sha256()
    with _atomic_text_writer(path) as handle:
        binary = handle.buffer
        binary.write(_ARRAY_START)
        for index, batch in enumerate(_row_batches(_record_rows(records))):
            if index:
                binary.write(b"," + _EOL)
                digest.update(b"," + _EOL)
            data = _json_block(batch).encode("utf-8").replace(b"\n", _EOL)
            binary.write(data)
            if len(batch) == len(records):
                original = data
            else:
                digest.update(data)
            del data
        binary.write(_ARRAY_END)
    observed = _checkpoint_body(path, original=original)
    if original is None and observed != digest.digest():
        raise CheckpointError(f"检索批次已变更：{path.name}")
    return observed


def _checkpoint_body(path: Path, destination: BinaryIO | None = None, *, original: bytes | None = None) -> bytes:
    """Check the framing of a nonempty local batch. Hash exactly the bytes copied."""
    invalid = f"检索批次不完整或已变更：{path.name}"
    digest = hashlib.sha256()
    with path.open("rb") as source:
        remaining = os.fstat(source.fileno()).st_size - len(_ARRAY_START) - len(_ARRAY_END)
        if remaining <= 0 or source.read(len(_ARRAY_START)) != _ARRAY_START:
            raise CheckpointError(invalid)
        if original is not None and len(original) != remaining:
            raise CheckpointError(invalid)
        while remaining:
            chunk = source.read(min(remaining, 256 * 1024))
            if not chunk:
                raise CheckpointError(invalid)
            if original is not None:
                offset = len(original) - remaining
                if chunk != original[offset:offset + len(chunk)]:
                    raise CheckpointError(invalid)
            digest.update(chunk)
            if destination is not None:
                destination.write(chunk)
            remaining -= len(chunk)
            del chunk
        if source.read(len(_ARRAY_END) + 1) != _ARRAY_END:
            raise CheckpointError(invalid)
    return digest.digest()


def _source_restrictions(rows: tuple[Record, ...]) -> dict[int, tuple[bool, list[dict]]]:
    """Only additive holds can arrive after a page has been checkpointed."""
    return {index: (SOURCE_QUARANTINE in row.processing_warnings, [dict(link) for link in row.source_notices])
            for index, row in enumerate(rows) if row.source_notices or SOURCE_QUARANTINE in row.processing_warnings}


def _copy_with_restrictions(part: Path, expected: bytes, destination: BinaryIO, restrictions: dict) -> None:
    """Apply late warnings to the exact verified snapshot, never to a reread file."""
    body = io.BytesIO()
    body.write(b"[")
    if _checkpoint_body(part, body) != expected:
        raise CheckpointError(f"检索批次已变更：{part.name}")
    body.write(b"]")
    rows = json.loads(body.getvalue())
    for index, (quarantine, links) in restrictions.items():
        original = rows[index]
        if quarantine and SOURCE_QUARANTINE not in original["processing_warnings"]:
            original["processing_warnings"].append(SOURCE_QUARANTINE)
        if links:
            original["source_notices"] = distinct_links(original["source_notices"] + links)
    block = json.dumps(rows, ensure_ascii=False, indent=2, allow_nan=False)[2:-2]
    destination.write(block.replace("\n", os.linesep).encode("utf-8"))


class RawRecordCheckpoints:
    """Commit each received page separately, then join the verified snapshots."""

    def __init__(self, out_dir: Path, records: list[Record]):
        self.path = out_dir / "raw_records.json"
        self.records = records
        self.batches: list[tuple[Path, bytes, tuple[Record, ...], dict]] = []

    def append(self, batch: list[Record]) -> None:
        if not batch:
            return
        part = self.path.with_name(f"raw_records.batch-{len(self.batches) + 1:06d}.json")
        try:
            digest = write_records_json(part, batch, checkpoint=True)
            if digest is None:
                raise CheckpointError(f"检索批次未核对：{part.name}")
        except (OSError, TypeError, ValueError) as exc:
            raise CheckpointError(f"无法保存检索批次 {part.name}: {exc}") from exc
        rows = tuple(batch)
        self.batches.append((part, digest, rows, _source_restrictions(rows)))
        self.records.extend(batch)

    def finish(self) -> None:
        # A killed process leaves independent, readable JSON arrays. Keep them
        # until the final atomic replace succeeds, including on a failed search.
        if not self.batches:
            write_records_json(self.path, self.records)
            return
        # Write the verified bytes to a new file even for a single batch.
        # The batch may change between a separate validation and a rename.
        with _atomic_text_writer(self.path) as handle:
            binary = handle.buffer  # Preserve existing UTF-8 and platform newlines.
            binary.write(_ARRAY_START)
            for i, (part, expected, rows, initial) in enumerate(self.batches):
                if i:
                    binary.write(b"," + _EOL)
                current = _source_restrictions(rows)
                if current != initial:
                    _copy_with_restrictions(part, expected, binary, current)
                elif _checkpoint_body(part, binary) != expected:
                    raise CheckpointError(f"检索批次已变更：{part.name}")
            binary.write(_ARRAY_END)
        for part, *_ in self.batches:
            part.unlink()


def _write_events(path: Path, events: Iterable[AuditEvent]) -> None:
    with _atomic_text_writer(path) as handle:
        for event in events:
            handle.write(json.dumps(event.to_dict(), ensure_ascii=False) + "\n")


def write_run_audit(
    out_dir: Path,
    events: list[AuditEvent],
    manifest: dict[str, Any],
) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    statuses = Counter(success=0, failed=0, rejected=0, skipped=0, truncated=0)
    statuses.update(event.status for event in events)
    manifest["event_summary"] = dict(statuses)
    _atomic_write_text(
        out_dir / "run_manifest.json",
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
    )
    _write_events(out_dir / "events.jsonl", events)


def _write_csv(path: Path, rows: Iterable[dict[str, Any]], fieldnames: list[str]) -> None:
    with _atomic_text_writer(path, encoding="utf-8-sig", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(fieldnames)
        for row in rows:
            writer.writerow([excel_safe(row[key]) if key in row else "" for key in fieldnames])


def year_volume_issue(record: Record) -> str:
    citation = record.volume
    if record.issue:
        citation += f"({record.issue})"
    if record.pages:
        citation += f":{record.pages}"
    return " ".join(part for part in (record.year, citation) if part)


def _table_rows(records: list[Record], fieldnames: list[str] = TABLE_HEADERS) -> Iterator[dict[str, Any]]:
    for index, record in enumerate(records, 1):
        yield dict(zip(fieldnames, (
            index, record.library_tier, record.title, record.journal, year_volume_issue(record),
            record.corresponding_author, record.method_result_cn, record.product, record.final_yield,
            ",".join(map(str, record.results_pages)), record.doi, "；".join(record.screening_reasons),
            (
                record.reliability_cn
                + (f" 警告：{'；'.join(record.processing_warnings)}" if record.processing_warnings else "")
                + f" 来源：{'; '.join(record.source_ids[:6])}"
            ),
        ), strict=True))


def _write_workbook(rows: Iterable[dict[str, Any]], output: Path, fieldnames: list[str] = TABLE_HEADERS) -> None:
    from openpyxl import Workbook
    from openpyxl.cell import WriteOnlyCell
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter

    workbook = Workbook(write_only=True)
    sheet = workbook.create_sheet("文献总结")
    sheet.freeze_panes = "A2"
    widths = [8, 19, 48, 26, 18, 34, 72, 20, 32, 14, 30, 52, 58]
    for index, width in enumerate(widths, 1):
        sheet.column_dimensions[get_column_letter(index)].width = width
    heading_font = Font(bold=True, color="FFFFFF")
    heading_fill = PatternFill("solid", fgColor="1F4E78")
    centered = Alignment(horizontal="center", vertical="center", wrap_text=True)
    body = Alignment(vertical="top", wrap_text=True)
    headers = [WriteOnlyCell(sheet, value=label) for label in fieldnames]
    for cell in headers:
        cell.font, cell.fill, cell.alignment = heading_font, heading_fill, centered
    sheet.append(headers)
    last = 1
    for last, row in enumerate(rows, 2):
        cells = []
        for header in fieldnames:
            value = excel_safe(row.get(header, ""))
            cell = WriteOnlyCell(sheet, value=value)
            if isinstance(value, str):
                cell.data_type = "s"  # Preserve literal titles such as "#N/A".
            cell.alignment = body
            cells.append(cell)
        sheet.append(cells)
    sheet.auto_filter.ref = f"A1:{get_column_letter(len(fieldnames))}{last}"
    temporary = output.with_name(output.stem + f".{uuid.uuid4().hex}.part" + output.suffix)
    try:
        workbook.save(temporary)
        os.replace(temporary, output)
    finally:
        workbook.close()
        temporary.unlink(missing_ok=True)


def result_subsections(text: str, max_sections: int = 12) -> list[tuple[str, str]]:
    if not text:
        return []
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    sections: list[tuple[str, list[str]]] = []
    current_title = "Results / Results and Discussion"
    current_body: list[str] = []
    heading_re = re.compile(
        r"^((?:\d+(?:\.\d+){0,3}|[A-Z])\.?\s+)?"
        r"([A-Z][A-Za-z0-9βαγδµμ/(),:;+\-\s]{8,140})$"
    )
    for line in lines:
        if line.startswith("[[PAGE "):
            current_body.append(line)
            continue
        is_heading = bool(heading_re.match(line)) and len(line.split()) <= 18 and not line.endswith(".")
        if is_heading and current_body:
            sections.append((current_title, current_body))
            current_title = line
            current_body = []
            if len(sections) >= max_sections:
                break
        else:
            current_body.append(line)
    if current_body and len(sections) < max_sections:
        sections.append((current_title, current_body))
    return [(title, " ".join(body)[:1_800]) for title, body in sections if body]


def _md_text(value: str) -> str:
    escaped = html.escape(value, quote=False)
    escaped = escaped.replace("\\", "\\\\").replace("\r", " ").replace("\n", " ")
    return re.sub(r"([`*_{}\[\]()#!|~])", r"\\\1", escaped)


def _digest(records: list[Record]) -> str:
    lines = ["# 课题文献候选证据定位（不是综述结论）", ""]
    lines.append("> 自动提取只用于定位，不能替代人工阅读；页码以 PDF 页序为准。")
    for index, record in enumerate(records, 1):
        lines.extend(
            [
                "",
                f"## {index}. {_md_text(record.title)}",
                "",
                f"- DOI: {_md_text(record.doi or '无')}",
                f"- PDF: {_md_text(record.pdf_file or '未下载')}",
                f"- 证据页码: {','.join(map(str, record.results_pages)) or '未定位'}",
                f"- 筛选理由: {_md_text('；'.join(record.screening_reasons))}",
            ]
        )
        if record.results_excerpt:
            for section_index, (heading, body) in enumerate(result_subsections(record.results_excerpt), 1):
                safe_body = body.replace("```", "'''")
                lines.extend(
                    [
                        "",
                        f"### {index}.{section_index} {_md_text(heading)}",
                        "",
                        f"- 中文提炼：{_md_text(subsection_summary_cn(record, heading, body))}",
                        "",
                        "```text",
                        safe_body[:1_200],
                        "```",
                    ]
                )
        else:
            lines.extend(
                [
                    "",
                    "### 未可靠定位结果段",
                    "",
                    f"- 中文提炼：{_md_text(record.method_result_cn)}",
                ]
            )
    return "\n".join(lines) + "\n"


def write_screening_log(records: list[Record], retained: list[Record], out_dir: Path) -> None:
    retained_ids = {id(record) for record in retained}
    rows = (
        {
            "标题": record.title,
            "DOI": record.doi,
            "分数": record.relevance_score,
            "文献层级": record.library_tier,
            "是否纳入": "是" if id(record) in retained_ids else "否",
            "筛选理由": "；".join(record.screening_reasons),
        }
        for record in records
    )
    _write_csv(
        out_dir / "screening_decisions.csv",
        rows,
        ["标题", "DOI", "分数", "文献层级", "是否纳入", "筛选理由"],
    )


def write_outputs(
    records: list[Record],
    out_dir: Path,
    *,
    all_screened_records: list[Record] | None = None,
    manifest: dict[str, Any] | None = None,
    events: list[AuditEvent] | None = None,
    keyword_only: bool = False,
) -> list[AuditEvent]:
    out_dir.mkdir(parents=True, exist_ok=True)
    output_events = list(events or [])
    with _record_outputs(out_dir, records, all_screened_records):
        _write_candidate_reports(records, out_dir, keyword_only, output_events)
    if all_screened_records is not None:
        write_screening_log(all_screened_records, records, out_dir)
    if manifest is not None:
        write_run_audit(out_dir, output_events, manifest)
    else:
        _write_events(out_dir / "events.jsonl", output_events)
    return output_events


def _write_candidate_reports(records: list[Record], out_dir: Path, keyword_only: bool,
                             output_events: list[AuditEvent]) -> None:
    fieldnames = KEYWORD_TABLE_HEADERS if keyword_only else TABLE_HEADERS
    _write_csv(out_dir / "literature_candidates.csv", _table_rows(records, fieldnames), fieldnames)
    coverage_rows = (
        {
            "序号": index,
            "标题": record.title,
            "DOI": record.doi,
            "PDF状态": "已下载/已关联" if record.pdf_file else "未取得可验证PDF",
            "PDF路径": record.pdf_file,
            "Results解析状态": "已定位结果段" if record.results_excerpt else "未可靠定位结果段",
            "证据页码": ",".join(map(str, record.results_pages)),
            "备注": record.reliability_cn,
        }
        for index, record in enumerate(records, 1)
    )
    _write_csv(
        out_dir / "download_coverage.csv",
        coverage_rows,
        ["序号", "标题", "DOI", "PDF状态", "PDF路径", "Results解析状态", "证据页码", "备注"],
    )
    try:
        _write_workbook(_table_rows(records, fieldnames), out_dir / "literature_candidates.xlsx", fieldnames)
    except (ImportError, OSError, ValueError) as exc:
        output_events.append(
            AuditEvent(
                stage="output",
                status="failed",
                source="openpyxl",
                message=f"{type(exc).__name__}: {exc}",
            )
        )
    _atomic_write_text(out_dir / "results_digest.md", _digest(records))
