"""Offline, provenance-preserving PDF/HTML/JATS/image extraction.

Nothing in this module interprets scientific quantities or approves evidence.
HTML spans are explicit; PDF spans and OCR rows are geometric observations.
CLI parsing runs in an isolated process with a wall-clock deadline. Optional
dependencies are imported only by the adapter which needs them.
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import importlib
import io
import json
import math
import multiprocessing
import os
import re
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
from bisect import bisect_left, bisect_right
from collections import Counter
from contextlib import contextmanager
from dataclasses import asdict, dataclass, replace
from functools import cache, cached_property
from html.parser import HTMLParser
from itertools import islice
from pathlib import Path
from statistics import median
from typing import Any, Iterator

from .table_area import AreaError, PagePreview, area_edges, area_pixels, ink_at_edges, render_preview, selected_pdf_page
from .pdf_notation import table_scripts
from .pdf_ruling import bind_below_labels, check_open_sides, check_rule_positions
from .jats_tables import JATS_SUFFIXES, read_article
from .pdf_forms import visible_form_page
from .pdf_regions import (bind_table_labels, captioned_regions, comparison_column_gap, frame_gaps, framed_grid,
                          matches_printed_lines, matches_printed_text, overlapping_pairs,
                          region_covered, same_table_area, wide_glyph_gap)
from .ocr_layout import (Span, aligned_candidates, compare_ocr_grids, is_numeric_cell,
                         join_header_units, mark_review_items, mark_selected_area, ocr_cell_text, opposite_numeric_rows,
                         page_box, page_size)
from .ocr_rules import (group_ruled_words, header_divider, reconcile_grids, ruled_candidates, split_frames,
                        unassigned_gaps, unresolved_header)
from .ocr_skew import check_raster, tilted_grid

_IN_WORKER = False
IMAGE_SUFFIXES = (".png", ".jpg", ".jpeg", ".tif", ".tiff", ".bmp", ".webp")
_HTML_BREAK_TAGS = {"address", "article", "aside", "blockquote", "dd", "div", "dl", "dt",
                    "fieldset", "figcaption", "figure", "footer", "form", "h1", "h2", "h3",
                    "h4", "h5", "h6", "header", "hr", "li", "main", "nav", "ol", "p", "pre",
                    "section", "table", "tr", "ul"}


class ParseError(ValueError):
    """Invalid input, missing dependency, or exceeded resource limit."""


class _RowspanOverflow(ParseError):
    """A cell in the last row group extends beyond the end of this table."""

    def __init__(self, table_id: str, row: int, cell: int, span: int, rows: int):
        super().__init__(f"JATS rowspan extends beyond explicit rows "
                         f"({table_id}, XML row {row} of {rows}, cell {cell}, rowspan {span})")
        # Keep only the four source counts, never the cell or a partial grid.
        self.location = [row, cell, span, rows]


class _LanguageLoadError(ParseError):
    def __init__(self, missing: list[str]):
        self.missing = missing
        super().__init__("Cannot load requested Tesseract language data for " + ", ".join(missing))


def _ocr_failure(exc: Exception, layer: str = "ocr") -> dict:
    error = {"layer": layer, "error": str(exc)}
    if isinstance(exc, _LanguageLoadError):
        error["missing_languages"] = exc.missing
    return error


# Both readings must report the same layout defects even if all values match.
_LAYOUT_ISSUES = (
    ("selection_edges", "selection", "Ink touches a manual selection boundary. Check for clipped text or rules"),
    ("partial_grids", "fragment", "OCR grid covers only part of a larger ruled area"),
    ("crossed_grids", "split", "Table may extend beyond the selected page half. Check the full table"),
    ("opposite_numeric_rows", "parallel", "Numbers line up on the other half. Check for separate tables"),
    ("empty_edge_markers", "layout", "Empty OCR edge marks retained only in raw TSV; check the page layout"),
    ("unassigned_ink", "gap", "Repeated marks between or beside OCR columns; check for missing content"),
    ("unassigned_rows", "row_gap", "Ink across multiple columns in an unusually large gap. Check for a missed row"),
    ("uncertain_readings", "reading", "Unclear reading in an otherwise numeric column"),
    ("uncertain_headers", "header", "Check incomplete header, unit or row alignment"),
    ("uncertain_rows", "rows", "Overlapping incomplete OCR rows. Check alignment with the original"),
    ("tilted_row_conflict", "tilt", "Scan angle contradicts OCR row assignments. Check the original page"),
)


def _ocr_issues(reading: dict, *, second: bool = False) -> Iterator[dict]:
    detection = reading.get("table_detection", {})
    for key, name, message in _LAYOUT_ISSUES:
        if detection.get(key):
            # The fragment layer is shared by the two readings.
            prefix = "ocr_check_" if second and name != "fragment" else "ocr_"
            yield {"layer": prefix + name, "error": ("Second reading. " if second else "") + message}
    # Low confidence in the second reading is already part of ocr_comparison.
    if not second and reading["quality"] == "noisy_or_empty":
        yield {"layer": "ocr_quality", "error": "OCR empty or contains low-confidence words; requires review"}


def _check_ocr_languages(path: Path, language: str) -> None:
    """Tesseract can exit successfully when only one requested model loaded."""
    requested = set(language.split("+"))
    missing = set()
    with path.open("rb") as messages:
        for line in messages:
            match = re.match(rb"""^\s*Failed (?:loading|to load) language\s+['"]?([a-z0-9_]+)""", line, re.I)
            if not match and line.lstrip().lower().startswith(b"error opening data file "):
                match = re.search(rb"""(?:^|[/\\ ])([a-zA-Z0-9_]+)\.traineddata['"]?\s*$""", line)
            if match and (name := match[1].decode("ascii")) in requested:
                missing.add(name)
    if missing:
        raise _LanguageLoadError(sorted(missing))


@dataclass(frozen=True)
class DocumentBytes:
    """An already-fetched source that does not need a local file."""

    raw: bytes
    suffix: str
    keep_pdf_characters: bool = True


@dataclass
class Options:
    ocr: str = "off"
    pages: str = ""
    dpi: int = 200
    language: str = "eng"
    tesseract: str = "tesseract"
    ocr_timeout: float = 30.0
    max_seconds: float = 120.0
    max_input_bytes: int = 50_000_000
    max_output_bytes: int = 20_000_000
    max_pages: int = 200
    max_cells: int = 100_000
    max_span: int = 256
    max_pixels: int = 40_000_000
    min_native_chars: int = 20
    min_ocr_confidence: float = 70.0
    table_strategy: str = "lines"
    ocr_layout: str = "auto"
    omit_page_characters: bool = False
    ocr_check_dpi: int | None = None
    ocr_check_region: bool = False
    ocr_check_layout: str | None = None
    ocr_check_side: str | None = None
    table_area: str | None = None
    source_sha256: str | None = None
    tessdata_dir: str | None = None
    ocr_check_deskew: bool = False
    compare_jats: str | None = None

    def validate(self) -> None:
        if self.compare_jats is not None:
            if not isinstance(self.compare_jats, str) or Path(self.compare_jats).suffix.lower() not in JATS_SUFFIXES:
                raise ParseError("PDF/XML comparison requires a local .xml or .nxml file")
            if self.table_area:
                raise ParseError("PDF/XML comparison requires a full PDF page, not --table-area")
        if self.table_area is not None:
            try:
                area_edges(self.table_area)
            except AreaError as exc:
                raise ParseError(str(exc)) from exc
            if not isinstance(self.pages, str) or not re.fullmatch(r"[0-9]{1,9}", self.pages) or not int(self.pages):
                raise ParseError("--table-area requires a single explicit page, e.g. --pages 1")
            if self.ocr_check_side or self.ocr_check_region:
                raise ParseError("--table-area cannot be combined with --ocr-check-side or --ocr-check-region")
        if self.source_sha256 is not None and (
                not isinstance(self.source_sha256, str) or not re.fullmatch("[0-9a-fA-F]{64}", self.source_sha256)):
            raise ParseError("--source-sha256 must be a SHA-256 digest")
        if self.ocr not in {"off", "auto", "always"}:
            raise ParseError("ocr must be off, auto or always")
        if self.ocr_layout not in {"auto", "column"}:
            raise ParseError("ocr_layout must be auto or column")
        if self.ocr == "off" and self.ocr_layout != "auto":
            raise ParseError("--ocr-layout column requires --ocr auto or always")
        if type(self.ocr_check_deskew) is not bool or (self.ocr_check_deskew and self.ocr == "off"):
            raise ParseError("--ocr-check-deskew requires --ocr auto or always")
        if self.ocr_check_layout is not None:
            if self.ocr == "off":
                raise ParseError("--ocr-check-layout requires --ocr auto or always")
            if self.ocr_check_layout not in ("auto", "column") or self.ocr_check_layout == self.ocr_layout:
                raise ParseError("--ocr-check-layout must be auto or column and different from --ocr-layout")
        if self.ocr_check_side is not None:
            if self.ocr == "off" or self.ocr_check_side not in ("left", "right"):
                raise ParseError("--ocr-check-side requires left or right and --ocr auto or always")
            if self.ocr_check_region:
                raise ParseError("--ocr-check-side cannot be combined with --ocr-check-region")
        if self.table_strategy not in {"lines", "text"}:
            raise ParseError("table strategy must be lines or text")
        if not 72 <= self.dpi <= 600:
            raise ParseError("dpi must be between 72 and 600")
        if type(self.ocr_check_region) is not bool or (self.ocr_check_region and self.ocr_check_dpi is None):
            raise ParseError("--ocr-check-region requires --ocr-check-dpi")
        if self.ocr_check_dpi is not None:
            if self.ocr == "off":
                raise ParseError("--ocr-check-dpi requires --ocr auto or always")
            if (type(self.ocr_check_dpi) is not int or not 72 <= self.ocr_check_dpi <= 600
                    or self.ocr_check_dpi == self.dpi):
                raise ParseError("--ocr-check-dpi must be between 72 and 600 and different from --dpi")
        if not re.fullmatch(r"[A-Za-z0-9_]+(?:\+[A-Za-z0-9_]+)*", self.language):
            raise ParseError("language must be a Tesseract language code, e.g. eng or eng+chi_sim")
        if self.tessdata_dir is not None:
            if self.ocr == "off":
                raise ParseError("--tessdata-dir requires --ocr auto or always")
            try:
                valid = bool(os.fspath(self.tessdata_dir).strip()) and Path(self.tessdata_dir).is_dir()
            except (TypeError, OSError, ValueError):
                valid = False
            if not valid:
                raise ParseError("--tessdata-dir requires an existing folder of Tesseract language files")
        for name in ("ocr_timeout", "max_seconds", "max_input_bytes", "max_output_bytes",
                     "max_pages", "max_cells", "max_span", "max_pixels"):
            value = getattr(self, name)
            if not math.isfinite(value) or value <= 0:
                raise ParseError(f"{name} must be finite and positive")
        if self.min_native_chars < 0 or not 0 <= self.min_ocr_confidence <= 100:
            raise ParseError("invalid native-character threshold or OCR confidence threshold")


def _dependency(name: str, extra: str):
    try:
        return importlib.import_module(name)
    except ImportError as exc:
        raise ParseError(f"Missing {name}; install pip install 'd-pan-literature-pipeline[{extra}]'") from exc


def _check(deadline: float) -> None:
    if time.monotonic() >= deadline:
        raise ParseError("Document parsing exceeded max_seconds")


def _stop_tree(pid: int, fallback, *, process_group: bool = True) -> None:
    """Stop a known group leader/tree, or kill an exact nonleader process.

    OCR engines inside a worker inherit its session and are not group leaders.
    Never assume their PID names a group; the parent cleans the worker group.
    """
    stopped = False
    if os.name == "nt":
        try:
            result = subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"],
                                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                    shell=False, timeout=5, check=False)
            stopped = result.returncode == 0
        except (OSError, subprocess.TimeoutExpired):
            pass
    elif process_group:
        try:
            os.killpg(pid, signal.SIGKILL)
            stopped = True
        except OSError:
            pass
    if not stopped:
        try:
            fallback()
        except ProcessLookupError:
            pass  # The exact process exited between observation and cleanup.


def _fresh_output(path: Path) -> None:
    """Reject symlink/junction parents before creating a new output tree."""
    for component in (path, *path.parents):
        try:
            info = component.lstat()
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
            raise ParseError("Output path contains a symlink/junction/reparse point")
    if path.exists():
        raise ParseError("Output directory already exists; choose a fresh path (no overwrites)")


def selected_pages(spec: str, total: int, maximum: int) -> list[int]:
    """Return 1-based pages, never silently truncate or accept invalid pages."""
    if not spec:
        if total > maximum:
            raise ParseError(f"Document has {total} pages; select pages or raise --max-pages")
        return list(range(1, total + 1))
    pages: set[int] = set()
    for token in spec.split(","):
        match = re.fullmatch(r"\s*(\d+)(?:-(\d+))?\s*", token)
        if not match:
            raise ParseError("pages must be 1-based comma-separated pages/ranges, e.g. 1,3-5")
        first, last = int(match[1]), int(match[2] or match[1])
        if first < 1 or last < first or last > total or last - first + 1 > maximum:
            raise ParseError(f"Invalid or excessive page range: {token}")
        pages.update(range(first, last + 1))
        if len(pages) > maximum:
            raise ParseError("Selected page count exceeds max_pages")
    return sorted(pages)


def _units(text: str) -> list[str]:
    # Only label candidates, retain spelling, never transform numbers/units.
    return list(dict.fromkeys(re.findall(r"\([^()\n]{1,80}\)|\[[^\[\]\n]{1,80}\]", text)))


def _table(table_id: str, page: int, method: str) -> dict[str, Any]:
    return {"id": table_id, "page": page, "method": method, "status": "unresolved",
            "cells": [], "raw_matrix": [], "grid": [], "header_rows": [],
            "header_status": "unresolved", "caption": None, "notes": [],
            "unit_candidates": [], "continuation": {"status": "unresolved", "candidate_ids": []}}


def _expand_explicit_grid(table: dict, rows: list[list[dict]], row_groups: list[int], opts: Options,
                          deadline: float, markup: str) -> int:
    """Expand only declared spans. A covered slot refers to its anchor, a missing one stays empty."""
    reconstruction = ("Decoded HTML text with explicit br/block boundaries as newlines; raw_html retained"
                      if markup == "HTML" else "JATS cell text with explicit line breaks; see source table and row")
    for r, row in enumerate(rows):
        _check(deadline)
        for cell in row:
            span = cell["rowspan"]
            if span == 1:
                continue
            last_row = r + span - 1
            if last_row >= len(rows):
                if markup == "JATS" and row_groups[r] == row_groups[-1]:
                    # Source order only. There is no trustworthy expanded column here.
                    ordinal = next(i for i, item in enumerate(row, 1) if item is cell)
                    raise _RowspanOverflow(table["id"], r + 1, ordinal, span, len(rows))
                raise ParseError(f"{markup} rowspan extends beyond explicit rows")
            if row_groups[last_row] != row_groups[r]:
                raise ParseError(f"{markup} rowspan crosses a row group")
    occupied: dict[tuple[int, int], str] = {}
    anchors: dict[tuple[int, int], str] = {}
    for r, row in enumerate(rows):
        col = 0
        if any(cell["section"] == "thead" or cell["attributes"].get("scope") in {"col", "colgroup"}
               for cell in row) or (row and all(cell["kind"] == "th" and
               cell["attributes"].get("scope") not in {"row", "rowgroup"} for cell in row)):
            table["header_rows"].append(r)
        for cell in row:
            while (r, col) in occupied:
                col += 1
            count = cell["rowspan"] * cell["colspan"]
            if len(occupied) + count > opts.max_cells:
                raise ParseError(f"Expanded {markup} grid exceeds max_cells")
            cell_id = f"{table['id']}-cell-{len(table['cells']) + 1}"
            for rr in range(r, r + cell["rowspan"]):
                for cc in range(col, col + cell["colspan"]):
                    if (rr, cc) in occupied:
                        raise ParseError(f"Overlapping {markup} spans; unresolved layout")
                    occupied[rr, cc] = cell_id
            cell.update({"id": cell_id, "row": r, "column": col, "bbox": None,
                         "coordinates": markup.lower() + "_grid", "span_evidence": "explicit_attributes",
                         "text_reconstruction": reconstruction})
            anchors[r, col] = cell["raw_text"]
            table["cells"].append(cell)
            if cell["section"] == "tfoot":
                table["notes"].append({"raw_text": cell["raw_text"], "cell_id": cell_id,
                                       "association": "explicit_tfoot"})
            col += cell["colspan"]
    width = max((c + 1 for _, c in occupied), default=0)
    if len(rows) * width > opts.max_cells:
        raise ParseError(f"Rectangular {markup} matrix exceeds max_cells")
    table["grid"] = [[occupied.get((r, c)) for c in range(width)] for r in range(len(rows))]
    table["raw_matrix"] = [[anchors.get((r, c)) for c in range(width)] for r in range(len(rows))]
    table["header_status"] = "explicit_markup" if table["header_rows"] else "unresolved"
    table["unit_candidates"] = _units(" ".join(c["raw_text"] for c in table["cells"]))
    table["status"] = "extracted_pending_review"
    return len(rows) * width


class _TablesHTML(HTMLParser):
    """Bounded explicit HTML table expansion; no network/XML/entity resolver."""
    def __init__(self, source: str, opts: Options, deadline: float):
        super().__init__(convert_charrefs=True)
        self.source, self.opts, self.deadline = source, opts, deadline
        self.tables: list[dict[str, Any]] = []
        self.current: dict[str, Any] | None = None
        self.cell: dict[str, Any] | None = None
        self.rows: list[list[dict[str, Any]]] = []
        self.row_groups: list[int] = []
        self.row_group = 0
        self.row: list[dict[str, Any]] | None = None
        self.section = "body"
        self.caption = False
        self.table_depth = 0
        self.ignore_depth = 0
        self.template_depth = 0
        self.page_text: list[str] = []
        self.after: list[str] = []
        self.total_cells = 0
        self.total_grid_cells = 0
        self.structure: list[str] = []
        self._newlines: Iterator[re.Match[str]] | None = None
        self._source_line = 1
        self._line_start = 0

    def _offset(self) -> int:
        # HTMLParser visits tags in source order and counts only LF as a line break.
        line, column = self.getpos()
        if line != self._source_line:
            if self._newlines is None:
                self._newlines = re.finditer("\n", self.source)
            skip = line - self._source_line - 1
            breaks = islice(self._newlines, skip, None) if skip else self._newlines
            self._line_start = next(breaks).end()
            self._source_line = line
        return self._line_start + column

    def _span(self, attrs: dict, name: str) -> int:
        raw = attrs.get(name, "1")
        if not re.fullmatch(r"[1-9]\d{0,5}", raw or ""):
            raise ParseError(f"Invalid HTML {name}: {raw!r}; zero/negative/noninteger spans need manual review")
        value = int(raw)
        if value > self.opts.max_span:
            raise ParseError(f"HTML {name} exceeds max_span")
        return value

    def handle_starttag(self, tag: str, attrs: list) -> None:
        _check(self.deadline)
        if tag == "template":
            self.template_depth += 1
        if self.template_depth:
            return
        parent = self.structure[-1] if self.structure else None
        parents = {"table": {None}, "thead": {"table"}, "tbody": {"table"},
                   "tfoot": {"table"}, "caption": {"table"},
                   "tr": {"table", "thead", "tbody", "tfoot"}, "td": {"tr"}, "th": {"tr"}}
        if tag in parents:
            if parent not in parents[tag]:
                raise ParseError(f"Invalid/unclosed HTML table structure before <{tag}>")
            self.structure.append(tag)
        if tag == "br" or tag in _HTML_BREAK_TAGS or tag in {"td", "th"}:
            self._boundary(force=tag == "br")
        if tag in {"script", "style"}:
            self.ignore_depth += 1
        if tag == "table":
            if self.current is not None:
                raise ParseError("Nested HTML tables require manual extraction; not flattened")
            if self.tables and self.after:
                self.tables[-1]["notes"].append({"raw_text": "".join(self.after),
                                               "association": "following_context_candidate"})
            self.after = []
            self.current = _table(f"table-{len(self.tables) + 1}", 1, "html_explicit_spans")
            self.current["source_start"] = self._offset()
            self.current["source_line"] = self._source_line
            self.rows = []
            self.row_groups = []
            self.row_group = 0
            self.section = "body"
        elif self.current is not None:
            # Adjacent explicit groups need distinct IDs, even with the same tag.
            if parent == "table" and tag in {"thead", "tbody", "tfoot", "caption", "colgroup", "col"}:
                self.row_group += 1
            if tag in {"thead", "tbody", "tfoot"}:
                self.section = tag
            elif tag == "caption":
                self.caption = True
                self.current["caption"] = {"raw_text": "", "association": "explicit_caption"}
            elif tag == "tr":
                if self.row is not None:
                    raise ParseError("Unclosed/nested HTML row")
                self.row = []
                self.rows.append(self.row)
                self.row_groups.append(self.row_group)
                if len(self.rows) > self.opts.max_cells:
                    raise ParseError("HTML row count exceeds max_cells")
            elif tag in {"td", "th"}:
                if self.row is None or self.cell is not None:
                    raise ParseError("HTML cell outside row or unclosed cell")
                attributes = dict(attrs)
                start = self._offset()
                self.cell = {"raw_text": "", "rowspan": self._span(attributes, "rowspan"),
                             "colspan": self._span(attributes, "colspan"), "kind": tag,
                             "section": self.section, "source_line": self._source_line,
                             "source_start": start, "attributes": attributes}
                self.row.append(self.cell)
                self.total_cells += 1
                if self.total_cells > self.opts.max_cells:
                    raise ParseError("HTML cell count exceeds max_cells")

    def handle_startendtag(self, tag: str, attrs: list) -> None:
        if tag == "template":
            raise ParseError("Self-closing HTML template has ambiguous extent")
        super().handle_startendtag(tag, attrs)

    def _boundary(self, *, force: bool = False) -> None:
        """Retain rendered breaks explicitly, without silently joining numbers."""
        if self.ignore_depth:
            return
        if force or (self.page_text and not self.page_text[-1].endswith("\n")):
            self.page_text.append("\n")
        target = self.cell
        if target is None and self.caption and self.current is not None:
            target = self.current["caption"]
        if target is not None:
            value = target["raw_text"]
            if force or (value and not value.endswith("\n")):
                target["raw_text"] += "\n"
        elif self.current is None and self.tables and (force or (self.after and not self.after[-1].endswith("\n"))):
            self.after.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag == "template":
            if not self.template_depth:
                raise ParseError("Unmatched HTML template closing tag")
            self.template_depth -= 1
            return
        if self.template_depth:
            return
        structural = {"table", "thead", "tbody", "tfoot", "caption", "tr", "td", "th"}
        if tag in structural:
            if not self.structure or self.structure[-1] != tag:
                raise ParseError(f"Mismatched HTML table closing tag </{tag}>")
            self.structure.pop()
        if tag in _HTML_BREAK_TAGS:
            self._boundary()
        if tag in {"script", "style"}:
            self.ignore_depth = max(0, self.ignore_depth - 1)
        if self.current is None:
            return
        if tag in {"td", "th"} and self.cell is not None:
            self.cell["raw_html"] = self.source[self.cell["source_start"]:self.source.find(">", self._offset()) + 1]
            self.cell = None
        elif tag == "tr":
            if self.cell is not None:
                raise ParseError("Unclosed HTML cell")
            self.row = None
        elif tag == "caption":
            self.caption = False
        elif tag in {"thead", "tbody", "tfoot"}:
            self.section = "body"
            self.row_group += 1
        elif tag == "table":
            if self.row is not None or self.cell is not None:
                raise ParseError("Unclosed HTML row/cell")
            self._finish()

    def handle_data(self, data: str) -> None:
        if self.ignore_depth or self.template_depth:
            return
        self.page_text.append(data)
        if self.cell is not None:
            self.cell["raw_text"] += data
        elif self.caption and self.current is not None:
            self.current["caption"]["raw_text"] += data
        elif self.current is None and self.tables:
            self.after.append(data)

    def _finish(self) -> None:
        table = self.current
        assert table is not None
        table["raw_html"] = self.source[table["source_start"]:self.source.find(">", self._offset()) + 1]
        self.total_grid_cells += _expand_explicit_grid(
            table, self.rows, self.row_groups, self.opts, self.deadline, "HTML")
        if self.total_grid_cells > self.opts.max_cells:
            raise ParseError("Document HTML grid count exceeds max_cells")
        self.tables.append(table)
        self.current = None

    def finish(self) -> None:
        self.close()
        if self.template_depth:
            raise ParseError("Unclosed HTML template")
        if self.current is not None:
            raise ParseError("Unclosed HTML table")
        if self.tables and self.after:
            self.tables[-1]["notes"].append({"raw_text": "".join(self.after),
                                           "association": "following_context_candidate"})


class _TablePage:
    """Reuse coordinates and layout only for this page's read-only table checks."""

    def __init__(self, page: Any):
        self._page = page
        self.extract_words = cache(page.extract_words)

    @cached_property
    def table_layout(self):
        rows = _raw_pdf_word_lines(self)
        gutter = _pdf_column_gutter(self, rows)
        lines = _pdf_word_lines(rows, gutter)
        return lines, _pdf_caption_indices(lines, self), gutter

    def __getattr__(self, name: str):
        return getattr(self._page, name)


def _group_pdf_words(words: list[dict]) -> list[dict]:
    lines: list[dict] = []
    for word in sorted(words, key=lambda item: (float(item["top"]), float(item["x0"]))):
        top = float(word["top"])
        # Top-sorted input can only join the latest line, anchored at its first word.
        if not lines or top - lines[-1]["top"] > 2.5:
            lines.append({"top": top, "words": []})
        lines[-1]["words"].append(word)
    return lines


def _raw_pdf_word_lines(page: Any) -> list[dict]:
    lines = _group_pdf_words(page.extract_words() or [])
    for line in lines:
        line["words"].sort(key=lambda word: float(word["x0"]))
        line["x0"] = float(line["words"][0]["x0"])
        line["x1"] = max(float(word["x1"]) for word in line["words"])
    return lines


def _pdf_word_lines(rows: list[dict], gutter: tuple[float, float] | None) -> list[dict]:
    """Reconstruct lines while keeping wide cross-column headings intact."""
    result: list[dict] = []
    for raw in rows:
        words = raw["words"]
        groups = [words]
        if gutter:
            left = [word for word in words if float(word["x1"]) <= gutter[0] + 1]
            right = [word for word in words if float(word["x0"]) >= gutter[1] - 1]
            crosses_gutter = any(float(word["x0"]) < gutter[1] - 1
                                 and float(word["x1"]) > gutter[0] + 1 for word in words)
            if left and right and not crosses_gutter:
                groups = [left, right]
        for group in groups:
            result.append({"top": raw["top"], "x0": min(float(word["x0"]) for word in group),
                           "x1": max(float(word["x1"]) for word in group),
                           "bottom": max(float(word["bottom"]) for word in group),
                           "text": " ".join(str(word["text"]) for word in group)})
    return sorted(result, key=lambda line: (line["top"], line["x0"]))


def _pdf_column_gutter(page: Any, rows: list[dict]) -> tuple[float, float] | None:
    """Require repeated, prose-like local evidence; table column gaps do not count."""
    minimum = max(18.0, float(page.width) * 0.025)
    gap_rows: list[dict] = []
    for line in rows:
        words = [word for word in line["words"]
                 if not (float(word["top"]) >= page.height - 50
                         and re.fullmatch(r"\d+", str(word["text"]).strip()))]
        if len(words) < 6 or 2 * sum(is_numeric_cell(w["text"]) for w in words) >= len(words):
            continue
        x0 = min(float(word["x0"]) for word in words)
        x1 = max(float(word["x1"]) for word in words)
        # A spanning title/header may bridge the center; it is not evidence
        # that the body below is single-column.
        if x1 - x0 < page.width * 0.55:
            continue
        # Both sides need ordinary word spacing, not only widely spaced cells.
        spaces = [float(b["x0"]) - float(a["x1"]) for a, b in zip(words, words[1:])]
        typical_height = median(float(w["bottom"]) - float(w["top"]) for w in words)
        near = [i for i, gap in enumerate(spaces) if 0 <= gap < .95 * typical_height]
        if len(near) < 2:
            continue
        for i, (left_word, right_word) in enumerate(zip(words, words[1:])):
            left, right = float(left_word["x1"]), float(right_word["x0"])
            center = (left + right) / 2
            if (right - left < minimum
                    or not 0.34 * page.width <= center <= 0.66 * page.width):
                continue
            if i < 2 or len(words) - i - 1 < 3 or not near[0] < i < near[-1]:
                continue
            gap_rows.append({"top": line["top"], "left": left, "right": right,
                             "center": center})
    # Count distinct scan lines in a moving horizontal window. Ties retain
    # the first candidate in page order as in the pairwise comparison.
    ordered = sorted(enumerate(gap_rows), key=lambda item: item[1]["center"])
    tolerance = max(10.0, page.width * 0.02)
    counts = Counter()
    left = right = 0
    best_key, best_window = (0, 0), (0, 0)
    for index, row in ordered:
        while right < len(ordered) and ordered[right][1]["center"] <= row["center"] + tolerance:
            counts[round(ordered[right][1]["top"], 1)] += 1
            right += 1
        while ordered[left][1]["center"] < row["center"] - tolerance:
            y = round(ordered[left][1]["top"], 1)
            counts[y] -= 1
            if not counts[y]:
                del counts[y]
            left += 1
        if (len(counts), -index) > best_key:
            best_key, best_window = (len(counts), -index), (left, right)
    best = [item for _, item in ordered[slice(*best_window)]]
    tops = sorted({float(row["top"]) for row in best})
    if len(tops) < 3 or tops[-1] - tops[0] < 35:
        return None
    return (sorted(row["left"] for row in best)[len(best) // 2],
            sorted(row["right"] for row in best)[len(best) // 2])


_PDF_CAPTION_LABEL = re.compile(r"^\s*(?:supplementary\s+)?tables?\s+[A-Za-z]?\d+[A-Za-z]?\b", re.I)


def _pdf_caption_indices(lines: list[dict], page: Any) -> list[int]:
    indices = []
    for index, line in enumerate(lines):
        match = _PDF_CAPTION_LABEL.match(line["text"])
        if not match or line["top"] >= page.height * 0.9:
            continue
        remainder = line["text"][match.end():].strip()
        if remainder:
            # Captions use a visible label separator or a title-like initial;
            # lowercase sentence continuations such as “Table 1 shows …” do not.
            title_start = re.match(r"^[.:：–—-]\s*", remainder) or remainder[:1].isupper()
            if not title_start:
                continue
        else:
            next_line = next((candidate for candidate in lines[index + 1:]
                              if 0 < candidate["top"] - line["top"] <= 18
                              and abs(candidate["x0"] - line["x0"]) <= 24), None)
            if next_line is None or not next_line["text"][:1].isupper():
                continue
        indices.append(index)
    return indices


_IMAGE_LABEL = re.compile(
    r"^\s*(?:(?:supplementary\s+)?(?:table|tab\.)\s+|表\s*)"
    r"(?:[A-Z]?[0-9]{1,3}[A-Z]?|[IVX]{1,6})(?=$|\s|[.:：、–—-])", re.I)


def _image_title(text: str) -> bool:
    """Allow a bare label only in the presence of the separate image below it."""
    label = _IMAGE_LABEL.match(text)
    if not label:
        return False
    rest = text[label.end():].strip()
    if not rest:
        return True
    if re.match(r"(?:\.\d|[–—-]\s*\d)", rest):
        return False
    if rest[0] in ".:：、–—-":
        return True
    return not rest.endswith((".", "。", "?", "？", "!", "！")) and (
        rest[0].isupper() or label.group().lstrip().startswith("表"))


def _captioned_image(page: _TablePage) -> dict | None:
    """Find one nearby raster without a text overlay on a searchable PDF page."""
    if page.rotation or not page.images:
        return None
    width, height = float(page.width), float(page.height)
    if page.bbox != (0, 0, width, height) or page.cropbox != page.bbox:
        return None
    lines, _, _ = page.table_layout
    labels = [line for line in lines if _image_title(line["text"])]
    if len(labels) != 1:
        return None
    title = labels[0]
    images = []
    for image in page.images:
        x0, y0, x1, y1 = (float(image[k]) for k in ("x0", "top", "x1", "bottom"))
        if (not image.get("imagemask") and 0 <= x0 < x1 <= width and 0 <= y0 < y1 <= height
                and x1 - x0 >= 108 and y1 - y0 >= 40
                and -1 <= y0 - title["bottom"] <= 24
                and x0 - 5 <= title["x0"] and title["x1"] <= x1 + 5):
            images.append((x0, y0, x1, y1))
    if len(images) != 1:
        return None
    x0, y0, x1, y1 = images[0]
    # An intervening line or an existing text layer makes the association
    # ambiguous. Do not duplicate the text layer as another set of readings.
    if any(w["bottom"] > title["bottom"] + 1 and w["top"] < y1 and
           w["x0"] < x1 and w["x1"] > x0 for w in page.extract_words()):
        return None
    return {"kind": "captioned_image", "caption": title["text"],
            "coordinates": "pdf_points_top_left", "page_size_pdf_points": [width, height],
            "image_bbox": [x0, y0, x1, y1],
            "bbox": [max(0, min(x0, title["x0"])), max(0, title["top"] - 2),
                     min(width, max(x1, title["x1"])), y1]}


def _pdf_text_candidates(page: _TablePage, settings: dict) -> list[Any]:
    """Find tables in local crops; do not silently truncate at a fixed height."""
    lines, caption_indices, gutter = page.table_layout
    candidates: list[Any] = []
    headings = [line for line in lines
                if re.match(r"^\s*\d+(?:\.\d+)*\.?\s+[A-Z]", line["text"])]
    caption_lines = [lines[index] for index in caption_indices]
    for caption in caption_lines:
        if gutter and caption["x1"] - caption["x0"] < page.width * 0.72:
            if caption["x1"] <= gutter[0] + 8:
                x0, x1 = 0.0, gutter[0] + 8
            elif caption["x0"] >= gutter[1] - 8:
                x0, x1 = gutter[1] + 3, float(page.width)
            else:
                x0, x1 = 0.0, float(page.width)
        else:
            x0, x1 = 0.0, float(page.width)
        boundaries = [line["top"] for line in [*headings, *caption_lines]
                      if line["top"] > caption["top"] + 4 and x0 - 8 <= line["x0"] <= x1 + 8]
        # Begin below the caption glyphs so a text-grid finder cannot treat
        # caption words as an extra row (or split them into phantom columns).
        y0 = max(0.0, float(caption.get("bottom", caption["top"] + 12)) + 1.0)
        # Use an actual heading/caption boundary when present; otherwise expose
        # the page remainder to the structure gate rather than clipping rows.
        y1 = min(boundaries) - 2.0 if boundaries else float(page.height)
        if y1 <= y0 + 12:
            continue
        try:
            candidates.extend(page.crop((x0, y0, x1, y1), strict=False).find_tables(settings))
        except Exception:
            continue
    if not candidates and gutter:
        for x0, x1 in ((0.0, gutter[0] - 3), (gutter[1] + 3, float(page.width))):
            try:
                candidates.extend(page.crop((x0, 0.0, x1, float(page.height)), strict=False).find_tables(settings))
            except Exception:
                continue
    if not candidates:
        candidates = page.find_tables(settings)
    unique = []
    seen = set()
    for found in candidates:
        key = tuple(round(float(value), 1) for value in found.bbox)
        if key not in seen:
            unique.append(found)
            seen.add(key)
    return unique


def _pdf_neighbor_text(page: _TablePage, bbox: tuple[float, float, float, float], *, above: bool) -> str:
    x0, top, x1, bottom = bbox
    edge = top if above else bottom
    distance = 35.0 if above else 32.0
    lines, caption_indices, _ = page.table_layout
    accepted_captions = {(round(lines[index]["top"], 1), round(lines[index]["x0"], 1),
                          lines[index]["text"])
                         for index in caption_indices}
    selected = []
    marker = None
    for line in lines:
        if line["x1"] < x0 - 4 or line["x0"] > x1 + 4:
            continue
        if above:
            starts_caption = (round(line["top"], 1), round(line["x0"], 1), line["text"]) in accepted_captions
            margin = 32 if starts_caption else 12
            if line["x0"] < x0 - margin or line["x1"] > x1 + margin:
                continue
            # A text grid can absorb the caption baseline. Cap the distance
            # on BOTH sides and associate only the nearest recognized label.
            if line["bottom"] >= edge - distance and (line["top"] < edge or starts_caption and line["top"] <= edge + 3):
                if starts_caption:
                    marker = len(selected)
                selected.append(line)
        elif edge < line["top"] <= edge + distance and line["x0"] >= x0 - 12 and line["x1"] <= x1 + 12:
            if re.match(r"\s*(?:notes?\b|[*†‡§])", line["text"], re.I):
                selected.append(line)
    if above:
        if marker is None:
            return ""
        selected = selected[marker:]
    return "\n".join(line["text"] for line in selected)


def _untrusted_pdf_table(table_id: str, number: int, bbox: Any, matrix: list,
                         reason: str) -> dict:
    table = _table(table_id, number, "pdfplumber_geometry")
    nonempty_rows = [row for row in matrix if any(str(value or "").strip() for value in row)]
    table.update({"status": "untrusted", "extraction_status": "not_reliably_extracted",
                  "bbox": list(bbox), "raw_matrix": [], "grid": [], "cells": [],
                  "candidate_shape": [len(nonempty_rows),
                                      max((len(row) for row in nonempty_rows), default=0)],
                  "failure_reason": reason,
                  "limitations": ["Candidate table geometry was rejected; no cell values are exposed as extracted data"]})
    return table


def _pdf_text_extension(page: Any, bbox: tuple[float, float, float, float],
                        x_edges: list[float]) -> tuple[list[str], float] | None:
    """Recover a compact final row omitted by pdfplumber's text-grid boundary."""
    if len(x_edges) < 3:
        return None
    bottom = bbox[3]
    words = [word for word in (page.extract_words() or [])
             if bottom - 1 <= float(word["top"]) <= bottom + 18
             and x_edges[0] - 2 <= float(word["x0"])
             and float(word["x1"]) <= x_edges[-1] + 2]
    row = None
    for line in _group_pdf_words(words):
        if row is not None and line["top"] > top + 10:
            break
        groups = [[] for _ in range(len(x_edges) - 1)]
        for word in line["words"]:
            center = (float(word["x0"]) + float(word["x1"])) / 2
            for i, (left, right) in enumerate(zip(x_edges, x_edges[1:])):
                if left - 1 <= center < right + (1 if i == len(x_edges) - 2 else 0):
                    groups[i].append((float(word["x0"]), str(word["text"])))
                    break
        if row is None:
            cells = [" ".join(word for _, word in sorted(group)).strip() for group in groups]
            if not cells[0] or not cells[-1]:
                continue
            top, row = line["top"], cells
            extension_bottom = max(float(w["bottom"]) for w in line["words"])
        # Only a nearby middle-only line can continue the recovered row.
        elif not groups[0] and not groups[-1] and any(groups[1:-1]):
            row[len(row) // 2] += "\n" + " ".join(
                word for group in groups[1:-1] for _, word in sorted(group)).strip()
            extension_bottom = max(extension_bottom, max(float(w["bottom"]) for w in line["words"]))
    return (row, extension_bottom) if row is not None else None


def _ruled_tail(page: Any, xs: list[float], ys: list[float],
                matrix: list[list[str]]) -> tuple[list[str], float] | None:
    """A PDF grid can end one row early if its vertical rules break at the bottom."""
    columns = len(xs) - 1
    if (columns < 2 or len(ys) < 5 or len(ys) != len(matrix) + 1
            or not all(len(row) == columns for row in matrix[-3:])):
        return None
    heights = [b - a for a, b in zip(ys[-4:], ys[-3:])]
    if max(heights) - min(heights) > 2:
        return None
    top, expected = ys[-1], ys[-1] + median(heights)
    rules = set()
    stops = set()
    for edge in getattr(page, "edges", ()):
        if edge["orientation"] == "v" and edge["top"] < top and top + 1 < edge["bottom"] < expected - 1:
            rules.add(round(edge["x0"], 1))
        if (edge["orientation"] == "h" and abs(edge["top"] - expected) <= 2
                and abs(edge["x0"] - xs[0]) <= 1 and abs(edge["x1"] - xs[-1]) <= 1):
            stops.add(edge["top"])
    if not all(round(x, 1) in rules for x in xs) or len(stops) != 1:
        return None
    bottom, = stops
    words = [w for w in page.extract_words() if top < w["top"] < bottom
             and xs[0] < w["x1"] and w["x0"] < xs[-1]]
    lines = _group_pdf_words(words)
    if len(lines) != 1:
        return None
    groups = [[] for _ in range(columns)]
    for word in sorted(words, key=lambda w: w["x0"]):
        col = bisect_right(xs, word["x0"]) - 1
        if not 0 <= col < columns or word["x1"] > xs[col + 1] or word["bottom"] > bottom:
            return None
        groups[col].append(word["text"])
    tail = [" ".join(group) for group in groups]
    if (not all(tail) or re.match(r"^(?:notes?|table|fig\.?)\b", tail[0], re.I)
            or not any(is_numeric_cell(v) for v in tail)):
        return None
    for j, value in enumerate(tail):
        if any(is_numeric_cell(r[j]) != is_numeric_cell(value) for r in matrix[-3:]):
            return None
    return tail, bottom


@dataclass
class _WordGrid:
    """A fully separated text grid based on PDF words, before structural checks."""
    bbox: tuple[float, float, float, float]
    cells: list[tuple[float, float, float, float]]
    rows: list[list[str]]
    caption: str = ""
    layout: str = ""
    note_column: int | None = None
    adjacent_prose: bool = False

    def extract(self) -> list[list[str]]:
        return self.rows


def _grid_edges(groups: list[list[Span | None]], axis: int) -> list[float]:
    intervals = [(min(s.bounds[axis] for s in group if s), max(s.bounds[axis + 2] for s in group if s))
                 for group in groups]
    if any(left[1] + .5 >= right[0] for left, right in zip(intervals, intervals[1:])):
        return []
    return [intervals[0][0], *((a[1] + b[0]) / 2 for a, b in zip(intervals, intervals[1:])), intervals[-1][1]]


def _underlined_grid(page: _TablePage, xs: list[float], top: float, divider: float,
                     bottom: float, opts: Options) -> _WordGrid | None:
    """Combine horizontal PDF rules only with a local caption and complete rows."""
    words = [w for w in page.extract_words() if top - 35 <= w["top"] < bottom
             and xs[0] <= (w["x0"] + w["x1"]) / 2 < xs[-1]]
    titles = _pdf_word_lines(_group_pdf_words([w for w in words if w["bottom"] <= top + .5]), None)
    labels = _pdf_caption_indices(titles, page)
    if not labels:
        return None
    caption = "\n".join(line["text"] for line in titles[labels[-1]:])
    records = [{"raw_text": w["text"], "bbox_pixels": [w["x0"], w["top"], w["x1"], w["bottom"]]}
               for w in words if w["text"].strip() and w["bottom"] > top + .5]
    if not records:
        return None
    height = median(w["bbox_pixels"][3] - w["bbox_pixels"][1] for w in records)
    grid = group_ruled_words(records, height, (xs[0], top, xs[-1], bottom), divider, xs[1:-1], native=True)
    if not grid:
        return None
    if len(grid.rows) * len(grid.rows[0]) > opts.max_cells:
        raise ParseError("PDF table grid exceeds max_cells")
    body = _grid_edges(grid.rows[1:], 1)
    if not body:
        return None
    xs = [xs[0], *grid.cuts, xs[-1]]
    ys = [min(s.bounds[1] for s in grid.rows[0]), divider, *body[1:-1], bottom]
    matrix = [[s.text for s in row] for row in grid.rows]
    boxes = [(a, c, b, d) for c, d in zip(ys, ys[1:]) for a, b in zip(xs, xs[1:])]
    return _WordGrid((xs[0], ys[0], xs[-1], bottom), boxes, matrix, caption)


def _underlined_grids(page: _TablePage, opts: Options) -> Iterator[_WordGrid]:
    """Match a captioned frame without treating internal separators as the table end."""
    edges = [e for e in getattr(page, "edges", ()) if e.get("orientation") == "h" and e["width"] >= 4]
    if not edges or not page.extract_words():
        return
    bands = []
    for line in _group_pdf_words(edges):
        segments = []
        for e in sorted(line["words"], key=lambda w: (w["x0"], w["x1"])):
            left, right = e["x0"], e["x1"]
            if segments and abs(left - segments[-1][0]) < 1 and abs(right - segments[-1][1]) < 1:
                continue  # Both edges of the same thin printed stroke.
            segments.append((left, right))
        bands.append((line["top"], segments))
    height = median(w["bottom"] - w["top"] for w in page.extract_words())
    if height <= 0:
        return
    rules = [(y, a, b) for y, spans in bands for a, b in spans if b - a >= 10 * height]
    if len(rules) > 256:
        return
    labels = [w for w in page.extract_words() if w["text"].casefold().startswith("table")]
    for top, left, right in rules:
        if not any(top - 35 <= w["top"] < top and left - 1 <= w["x0"] < right for w in labels):
            continue
        header = header_divider(bands, left, top, right, height)
        if not header:
            continue
        mid, cuts = header
        stop = min((w["top"] for w in labels if w["top"] > top and left <= w["x0"] < right),
                   default=page.height)
        bottoms = [y for y, a, b in rules if mid + 3 * height <= y < stop
                   and max(abs(a - left), abs(b - right)) <= 1]
        if not bottoms:
            continue
        grid = _underlined_grid(page, [left, *cuts, right], top, mid, bottoms[-1], opts)
        if grid:
            yield grid


def _pdf_word_grids(page: _TablePage, opts: Options) -> Iterator[_WordGrid]:
    """Recover unruled numeric columns when text geometry clips their headers."""
    yield from _underlined_grids(page, opts)
    words = [{"raw_text": w["text"], "bbox_pixels": [w["x0"], w["top"], w["x1"], w["bottom"]]}
             for w in page.extract_words() if w["text"].strip()]
    for rows in aligned_candidates(words, Counter(), native=True):
        if len(rows) < 4 or len(rows) * len(rows[0]) > opts.max_cells or not all(rows[0]):
            continue
        xs = _grid_edges([list(col) for col in zip(*rows)], 0)
        ys = _grid_edges(rows, 1)
        if not xs or not ys:
            continue
        # Never skip a wrapped line or an intervening note inside the rectangle.
        used = {id(w) for row in rows for span in row if span for w in span.words}
        if any(id(w) not in used and xs[0] <= w["bbox_pixels"][0] < xs[-1]
               and ys[0] <= w["bbox_pixels"][1] < ys[-1] for w in words):
            continue
        matrix = [[span.text if span else "" for span in row] for row in rows]
        boxes = [(x0, y0, x1, y1) for y0, y1 in zip(ys, ys[1:]) for x0, x1 in zip(xs, xs[1:])]
        note = next((i for i, span in enumerate(rows[0]) if span.note_column), None)
        yield _WordGrid((xs[0], ys[0], xs[-1], ys[-1]), boxes, matrix, note_column=note,
                        adjacent_prose=rows[0][0].adjacent_prose)


def _pdf_text_structure_failure(page: Any, bbox: tuple[float, float, float, float],
                                found: Any, matrix: list[list[Any]]) -> str | None:
    """Require local anchors and repeated geometric row/column evidence.

    Text-grid detection can turn paragraph whitespace into columns. Grammar is
    not used as a proxy: candidate rows must form a stable table-like grid and
    be locally anchored by an accepted caption or a distinct header row.
    """
    rows = [[str(value or "").strip() for value in row] for row in matrix]
    nonempty_indexes = [index for index, row in enumerate(rows) if any(row)]
    if len(nonempty_indexes) < 4:
        return "fewer_than_three_repeated_data_rows"
    header_index = nonempty_indexes[0]
    header = rows[header_index]
    columns = max(map(len, rows), default=0)
    header_cells = [header[column] if column < len(header) else ""
                    for column in range(columns)]
    if sum(bool(value) for value in header_cells) < 2:
        return "missing_distinct_header_or_caption_anchor"
    data_indexes = [index for index in nonempty_indexes if index > header_index
                    and sum(bool(value) for value in rows[index]) >= 2]
    if len(data_indexes) < 3:
        return "fewer_than_three_repeated_data_rows"

    caption = found.caption if isinstance(found, _WordGrid) else ""
    caption = caption or _pdf_neighbor_text(page, bbox, above=True)
    if not caption:
        # An uncaptioned candidate needs a compact, label-like header whose
        # values differ structurally from the repeated data beneath it.
        label_cells = [value for value in header_cells if value]
        label_like = sum(
            len(re.findall(r"[\w’-]+", value, re.UNICODE)) <= 3
            and value[:1].isupper()
            and not re.search(r"[.!?][\"'’)]?$", value)
            for value in label_cells
        )
        data_token_counts = [
            sum(len(re.findall(r"[\w’-]+", str(value or ""), re.UNICODE))
                for value in rows[index])
            for index in data_indexes
        ]
        data_token_counts.sort()
        median_data_tokens = data_token_counts[len(data_token_counts) // 2]
        header_tokens = sum(len(re.findall(r"[\w’-]+", value, re.UNICODE))
                            for value in label_cells)
        if (label_like < 2 or (header_tokens >= median_data_tokens and not isinstance(found, _WordGrid))
                or not any(len(re.findall(r"[\w’-]+", value, re.UNICODE)) == 1
                           for value in label_cells)):
            return "missing_distinct_header_or_caption_anchor"

    boxes = [tuple(float(value) for value in box) for box in (found.cells or []) if box is not None]
    x_edges = sorted({value for box in boxes for value in (box[0], box[2])})
    y_edges = sorted({value for box in boxes for value in (box[1], box[3])})
    if len(x_edges) != columns + 1 or len(y_edges) != len(rows) + 1:
        return "unstable_geometric_row_or_column_grid"

    if (caption and not isinstance(found, _WordGrid) and columns >= 3
            and sum(len(rows[i][0].split()) >= 5 for i in data_indexes) * 2 >= len(data_indexes)):
        # A separate paragraph can align exactly with the numeric rows on
        # its right. Its lines sit *outside* the start of that table's title.
        lines, indices, _ = page.table_layout
        if any(lines[i]["text"] == caption.splitlines()[0] and lines[i]["x0"] >= x_edges[1] - 3
               and bbox[1] - 35 <= lines[i]["bottom"] <= bbox[1] + 3 for i in indices):
            return "candidate_crosses_two_column_gutter"

    words = [word for word in (page.extract_words() or [])
             if bbox[1] - 2 <= float(word["top"]) <= bbox[3] + 2
             and bbox[0] - 2 <= float(word["x0"]) <= bbox[2] + 2]
    if (not (isinstance(found, _WordGrid) and found.layout == "pairs")
            and any(not w.get("upright", True) for w in words)):
        # A sideways label can span several rows and introduce bogus row
        # boundaries. Only the explicit block geometry can place it safely.
        return "unsupported_rotated_text_grid"
    words.sort(key=lambda word: float(word["top"]))
    tops = [float(word["top"]) for word in words]
    anchors: list[list[tuple[float, float]]] = [[] for _ in range(columns)]
    column_gaps: list[list[float]] = [[] for _ in range(columns - 1)]
    ordinary_gaps: list[float] = []
    for row_index in data_indexes:
        top, bottom = y_edges[row_index], y_edges[row_index + 1]
        row_words = words[bisect_left(tops, top - 2):bisect_right(tops, bottom + 2)]
        by_column: list[list[Any]] = [[] for _ in range(columns)]
        for word in row_words:
            center = (float(word["x0"]) + float(word["x1"])) / 2
            if x_edges[0] - 1 <= center <= x_edges[-1] + 1:
                column = min(columns - 1, max(0, bisect_right(x_edges, center) - 1))
                by_column[column].append(word)
        for column, cell_words in enumerate(by_column):
            cell_words.sort(key=lambda word: float(word["x0"]))
            if not cell_words:
                continue
            anchors[column].append((float(cell_words[0]["x0"]), float(cell_words[-1]["x1"])))
            for left, right in zip(cell_words, cell_words[1:]):
                gap = float(right["x0"]) - float(left["x1"])
                if 0 <= gap <= 12:
                    ordinary_gaps.append(gap)
        for column in range(columns - 1):
            if by_column[column] and by_column[column + 1]:
                right_edge = max(float(word["x1"]) for word in by_column[column])
                left_edge = min(float(word["x0"]) for word in by_column[column + 1])
                column_gaps[column].append(left_edge - right_edge)

    if any(len(values) < 3 for values in anchors):
        return "columns_lack_repeated_text_anchors"
    for values in anchors:
        left_positions = [value[0] for value in values]
        right_positions = [value[1] for value in values]
        centers = [(left + right) / 2 for left, right in values]
        centered = isinstance(found, _WordGrid) and max(centers) - min(centers) <= 2
        if not centered and min(max(left_positions) - min(left_positions),
                                max(right_positions) - min(right_positions)) > 14:
            return "columns_lack_stable_alignment_anchors"

    spacing = sorted(ordinary_gaps)
    typical_word_gap = spacing[len(spacing) // 2] if spacing else 2.0
    typical_height = median(float(w["bottom"]) - float(w["top"]) for w in words)
    significant_gap = max(5.0, typical_word_gap * 2.0, typical_height * .75)
    if any(sum(gap >= significant_gap for gap in values) < 2 for values in column_gaps):
        return "columns_lack_repeated_whitespace_separators"
    return None


def _pdf_ambiguous_numeric_column(matrix: list[list[Any]]) -> bool:
    """Reject a text grid that split an unlabelled numeric suffix into a column."""
    rows = [[str(value or "").strip() for value in row] for row in matrix]
    rows = [row for row in rows if any(row)]
    if len(rows) < 6:
        return False
    columns = max(map(len, rows), default=0)
    for column in range(columns):
        if column < len(rows[0]) and rows[0][column]:
            continue
        values = [row[column] for row in rows[1:]
                  if column < len(row) and row[column]]
        if len(values) < 5 or len(values) < 0.7 * (len(rows) - 1):
            continue
        if all(re.fullmatch(r"[+-]?(?:\d+(?:[.,]\d+)?|[.,]\d+)", value) for value in values):
            return True
    return False


def _pdf_text_grid_splits_words(page: Any, bbox: tuple[float, float, float, float],
                                found: Any) -> bool:
    """Flag grid seams and outer edges that cut through original PDF words."""
    boxes = [tuple(float(value) for value in box) for box in (found.cells or []) if box is not None]
    boundaries = sorted({round(x, 2) for box in boxes for x in (box[0], box[2])
                         if bbox[0] + 2 < x < bbox[2] - 2})
    if not boundaries:
        return False
    parents = []
    if isinstance(found, _WordGrid) and found.layout in ("pairs", "measurements", "triangle"):
        parents = [b for b in boxes if b[1] == bbox[1]]
    if isinstance(found, _WordGrid) and found.layout == "sections":
        parents = [b for b in boxes if b[0] == bbox[0] and b[2] == bbox[2]]
    split_words = 0
    # A text extractor can stop after the first few letters of adjacent prose
    # on *every* row, leaving all internal separators perfectly aligned.
    check_edges = not isinstance(found, _WordGrid)
    edge_lines: list[dict] = []
    for word in page.extract_words() or []:
        if not (bbox[1] - 2 <= float(word["top"]) <= bbox[3] + 2):
            continue
        if check_edges and any(float(word["x0"]) + .5 < edge < float(word["x1"]) - .5
                               for edge in (bbox[0], bbox[2])):
            return True
        if check_edges and any(abs(float(word[key]) - edge) <= 8
                               for edge in (bbox[0], bbox[2]) for key in ("x0", "x1")):
            edge_lines.append(word)
        pos = bisect_right(boundaries, float(word["x0"]) + 0.5)
        if pos < len(boundaries) and boundaries[pos] < float(word["x1"]) - 0.5:
            if any(x <= word["x0"] and word["x1"] <= z and y <= word["top"] and word["bottom"] <= t
                   for x, y, z, t in parents):
                continue  # The cut does not extend through a spanning label.
            split_words += 1
    # A clipped header can also end on a word boundary, e.g. after "Bias"
    # but immediately before "(mV)". Ordinary word spacing is not a margin.
    clipped_lines = 0
    for line in _group_pdf_words(edge_lines):
        adjacent = sorted(line["words"], key=lambda w: w["x0"])
        for left, right in zip(adjacent, adjacent[1:]):
            end, start = float(left["x1"]), float(right["x0"])
            height = float(left["bottom"]) - float(left["top"])
            if (0 <= start - end <= min(8, height * .55)
                    and any(end - .5 <= edge <= start + .5 for edge in (bbox[0], bbox[2]))):
                # One overhanging column label may be restored by the
                # original glyphs and frame. Repeated clipping is unsafe.
                clipped_lines += 1
                if clipped_lines >= 2:
                    return True
                break
    return split_words >= 2


def _pdf_table(page: Any, found: Any, table_id: str, number: int, opts: Options,
               *, text_strategy: bool = False) -> dict:
    bbox, extractor_matrix = (), []
    try:
        bbox = tuple(float(value) for value in found.bbox)
        if (len(bbox) != 4 or not all(math.isfinite(value) for value in bbox)
                or bbox[0] < -1 or bbox[1] < -1 or bbox[2] > page.width + 1
                or bbox[3] > page.height + 1 or bbox[2] <= bbox[0] or bbox[3] <= bbox[1]):
            return _untrusted_pdf_table(table_id, number, (), [],
                                        "invalid_or_out_of_page_geometry")
        if len(getattr(found, "cells", ()) or ()) > opts.max_cells:
            raise ParseError("PDF table grid exceeds max_cells")
        raw_matrix = found.extract() or []
        if not isinstance(raw_matrix, (tuple, list)) or any(not isinstance(row, (tuple, list)) for row in raw_matrix):
            return _untrusted_pdf_table(table_id, number, bbox, [], "invalid_extractor_matrix")
        extractor_matrix = raw_matrix
        nonempty = [[str(value or "").strip() for value in row] for row in extractor_matrix]
        nonempty_rows = [row for row in nonempty if any(row)]
        columns = max((len(row) for row in nonempty), default=0)
        populated_columns = {column for row in nonempty for column, value in enumerate(row) if value}
        nonempty_cell_count = sum(bool(value) for row in nonempty for value in row)
        if columns < 2 or len(populated_columns) < 2 or nonempty_cell_count < 2:
            return _untrusted_pdf_table(table_id, number, bbox, extractor_matrix,
                                        "insufficient_repeated_column_structure")
        if not text_strategy:
            # Plot frames and grid lines can surround only a few panel labels
            # or fragments of a legend. Count physical cells, not merged slots.
            sparse = (2 * len(nonempty_rows) < len(nonempty)
                      and 3 * nonempty_cell_count < len(found.cells))
            repeated = len(nonempty_rows) >= 2 and any(
                sum(bool(value) for value in row) >= 2 for row in nonempty_rows)
            if (sparse or not repeated) and not _pdf_neighbor_text(page, bbox, above=True):
                return _untrusted_pdf_table(table_id, number, bbox, extractor_matrix,
                                            "insufficient_ruled_table_evidence")
            if len(nonempty) == 1:
                # A caption can sit above a row of shaded headings with no
                # body grid. Recover the full frame separately if supported.
                return _untrusted_pdf_table(table_id, number, bbox, extractor_matrix,
                                            "isolated_table_band")
        if text_strategy:
            structure_failure = _pdf_text_structure_failure(page, bbox, found, extractor_matrix)
            if structure_failure:
                return _untrusted_pdf_table(table_id, number, bbox, extractor_matrix,
                                            structure_failure)
            if _pdf_text_grid_splits_words(page, bbox, found):
                return _untrusted_pdf_table(table_id, number, bbox, extractor_matrix,
                                            "text_grid_boundary_splits_original_words")
            if _pdf_ambiguous_numeric_column(extractor_matrix):
                return _untrusted_pdf_table(table_id, number, bbox, extractor_matrix,
                                            "ambiguous_text_grid_column_segmentation")
            if bbox[3] >= page.height - 5:
                return _untrusted_pdf_table(table_id, number, bbox, extractor_matrix,
                                            "candidate_reaches_page_boundary_without_structural_end")
            _, _, gutter = page.table_layout
            if gutter and isinstance(found, _WordGrid):
                # Adjacent prose can make a gap inside a narrow table look
                # like the center of the page. Use only words inside this box.
                local_rows = [
                    {"top": row["top"], "words": [w for w in row["words"]
                                                  if bbox[0] <= (w["x0"] + w["x1"]) / 2 < bbox[2]]}
                    for row in _raw_pdf_word_lines(page) if bbox[1] - 2 <= row["top"] < bbox[3]
                ]
                gutter = _pdf_column_gutter(page, local_rows)
                # Repeated two-word labels such as "Mode A" can look like
                # paragraphs when several cells are concatenated.
                if (gutter and found.layout == "comparison"
                        and comparison_column_gap(gutter, found.cells, found.rows)):
                    gutter = None
            if gutter and bbox[0] < gutter[0] - 3 and bbox[2] > gutter[1] + 3:
                return _untrusted_pdf_table(table_id, number, bbox, extractor_matrix,
                                            "candidate_crosses_two_column_gutter")
            large_full_page_grid = (bbox[2] - bbox[0] >= page.width * 0.78
                                    and bbox[3] - bbox[1] >= page.height * 0.72)
            if large_full_page_grid and not _pdf_neighbor_text(page, bbox, above=True):
                return _untrusted_pdf_table(table_id, number, bbox, extractor_matrix,
                                            "unanchored_full_page_text_grid")
    except ParseError:
        raise
    except Exception:
        return _untrusted_pdf_table(table_id, number, bbox, extractor_matrix, "candidate_geometry_unavailable")

    table = _table(table_id, number, "pdfplumber_text_geometry" if text_strategy else "pdfplumber_geometry")
    boxes = sorted(set(tuple(float(v) for v in box) for box in found.cells if box is not None))
    if not boxes or any(len(b) != 4 or not all(math.isfinite(v) for v in b)
                        or not bbox[0] - 1 <= b[0] < b[2] <= bbox[2] + 1
                        or not bbox[1] - 1 <= b[1] < b[3] <= bbox[3] + 1 for b in boxes):
        return _untrusted_pdf_table(table_id, number, bbox, extractor_matrix, "invalid_cell_geometry")
    xs = sorted({v for box in boxes for v in (box[0], box[2])})
    ys = sorted({v for box in boxes for v in (box[1], box[3])})
    text_matrix = [[str(value or "") for value in row] for row in extractor_matrix]
    tail = None
    if not text_strategy and len(boxes) == (len(xs) - 1) * (len(ys) - 1):
        tail = _ruled_tail(page, xs, ys, text_matrix)
        if tail:
            _, bottom = tail
            boxes.extend((left, ys[-1], right, bottom) for left, right in zip(xs, xs[1:]))
            bbox = (*bbox[:3], bottom)
            ys.append(bottom)
            table["limitations"] = ["Last row inferred from interrupted rules and aligned words; check the page"]
    if text_strategy and not isinstance(found, _WordGrid):
        extension = _pdf_text_extension(page, bbox, xs)
        if extension:
            extra_row, extra_bottom = extension
            if extra_bottom > bbox[3] + 1:
                top = bbox[3]
                bottom = min(float(page.height), extra_bottom + 2)
                if bottom > top:
                    boxes.extend((xs[column], top, xs[column + 1], bottom)
                                 for column in range(len(xs) - 1))
                    boxes = sorted(set(boxes))
                    text_matrix.append(extra_row)
                    bbox = (bbox[0], bbox[1], bbox[2], bottom)
                    ys = sorted({v for box in boxes for v in (box[1], box[3])})
    if len(boxes) > opts.max_cells or max(0, len(xs) - 1) * max(0, len(ys) - 1) > opts.max_cells:
        raise ParseError("PDF table grid exceeds max_cells")
    rows, columns = len(ys) - 1, len(xs) - 1
    matrix = [[None] * columns for _ in range(rows)]
    grid = [[None] * columns for _ in range(rows)]
    xi, yi = {x: i for i, x in enumerate(xs)}, {y: i for i, y in enumerate(ys)}
    char_lists: dict[str, list] = {}
    # pdfplumber's geometric extraction already assigned text by glyph center.
    # Key it by its original boxes, as merged cells can skip a row/column index.
    text_by_box = {}
    if not text_strategy:
        for row, values in zip(getattr(found, "rows", ()), text_matrix):
            for box, value in zip(row.cells, values):
                if box is not None:
                    text_by_box[tuple(box)] = value
    for box in boxes:
        r, c = yi[box[1]], xi[box[0]]
        rs, cs = yi[box[3]] - r, xi[box[2]] - c
        inferred_tail = tail is not None and r == rows - 1
        if inferred_tail:
            extracted = tail[0][c]
        elif text_strategy and r < len(text_matrix) and c < len(text_matrix[r]):
            extracted = text_matrix[r][c]
        elif box in text_by_box:
            extracted = text_by_box[box]
        else:
            extracted = page.crop(box, strict=False).extract_text() or ""
        cid = f"{table_id}-cell-{len(table['cells']) + 1}"
        char_lists[cid] = []
        cell = {"id": cid, "row": r, "column": c, "rowspan": rs, "colspan": cs,
                "bbox": list(box), "coordinates": "pdf_points_top_left",
                "raw_text": extracted, "raw_characters": char_lists[cid],
                "text_reconstruction": "pdfplumber table text; original character objects retained by center",
                "span_evidence": "text_inferred" if text_strategy else "geometric_edges",
                "kind": "unknown", "status": "pending_review"}
        if inferred_tail:
            cell.update({"review_flags": ["check_interrupted_rules"], "span_evidence": "text_inferred",
                         "status": "unresolved", "text_reconstruction": "PDF words grouped under interrupted rules"})
        table["cells"].append(cell)
        matrix[r][c] = extracted
        for rr in range(r, r + rs):
            for cc in range(c, c + cs):
                if grid[rr][cc] is not None:
                    raise ParseError("PDF geometric cells overlap; unresolved layout")
                grid[rr][cc] = cid
    # Assign each original character once. A half-open interval keeps a glyph
    # exactly on a border in the right/lower cell, including spans and gaps.
    for char in page.chars:
        c = bisect_right(xs, (char["x0"] + char["x1"]) / 2) - 1
        r = bisect_right(ys, (char["top"] + char["bottom"]) / 2) - 1
        if 0 <= c < columns and 0 <= r < rows and (cid := grid[r][c]) is not None:
            char_lists[cid].append(char)
    overprints = set()
    if text_strategy:
        for cid, glyphs in char_lists.items():
            hits = overlapping_pairs(glyphs)
            if hits >= 2 or (hits and isinstance(found, _WordGrid)
                             and found.layout in ("comparison", "measurements", "triangle", "shaded")):
                return _untrusted_pdf_table(table_id, number, bbox, extractor_matrix, "overlapping_pdf_characters")
            if hits:
                overprints.add(cid)
    table.update({"bbox": list(bbox), "raw_matrix": matrix, "grid": grid,
                  "extractor_matrix": text_matrix if text_strategy else extractor_matrix,
                  "status": "extracted_pending_review"})
    above = found.caption if isinstance(found, _WordGrid) else ""
    above = above or _pdf_neighbor_text(page, bbox, above=True)
    below = _pdf_neighbor_text(page, bbox, above=False)
    if above:
        table["caption"] = {"raw_text": above, "association": "adjacent_table_caption_candidate"}
    if below:
        table["notes"] = [{"raw_text": below, "association": "nearby_below_candidate"}]
    table["unit_candidates"] = _units(" ".join(c["raw_text"] for c in table["cells"]))
    if isinstance(found, _WordGrid):
        table["method"] = "pdfplumber_aligned_words"
        for cell in table["cells"]:
            cell["text_reconstruction"] = "Original PDF words grouped by alignment; spaces inserted"
            if cell["column"] == found.note_column:
                cell["status"] = "unresolved"
                cell.setdefault("review_flags", []).append("check_note_column")
            if found.adjacent_prose and not cell["row"] and not cell["column"]:
                cell["status"] = "unresolved"
                cell.setdefault("review_flags", []).append("check_adjacent_prose")
            if cell["column"] == 0 and cell["row"] and "\n" in cell["raw_text"]:
                cell.setdefault("review_flags", []).append("check_wrapped_label")
    elif text_strategy:
        _merge_pdf_wrapped_rows(table)
    for cell in table["cells"]:
        if overprints and overprints.intersection(cell.get("source_cell_ids", [cell["id"]])):
            cell["status"] = "unresolved"
            cell.setdefault("review_flags", []).append("check_pdf_overprint")
        if (text_strategy and (not cell["row"] or not cell["column"])
                and cell["colspan"] == cell["rowspan"] == 1 and wide_glyph_gap(cell["raw_characters"])):
            cell["status"] = "unresolved"
            flag = "check_pdf_label_gap" if cell["row"] else "check_pdf_header_gap"
            cell.setdefault("review_flags", []).append(flag)
        if re.search(r"\(cid:\d+\)|\ufffd", cell["raw_text"]):
            cell["status"] = "unresolved"
            cell.setdefault("review_flags", []).append("check_pdf_glyph")
        elif display := table_scripts(cell["raw_text"], cell["raw_characters"]):
            cell["review_text"], flags = display
            cell["status"] = "unresolved"
            cell.setdefault("review_flags", []).extend(flags)
    return table


def _intersects_table(box: tuple, table: dict) -> bool:
    other = table.get("bbox")
    if not other or len(other) != 4:
        return False
    return min(box[2], other[2]) > max(box[0], other[0]) and min(box[3], other[3]) > max(box[1], other[1])


def _retains_text(original: list, proposed: list) -> bool:
    """A successful earlier extraction must not lose a cell or a wrapped line."""
    if len(original) != len(proposed):
        return False
    for index, (row, new_row) in enumerate(zip(original, proposed)):
        if len(row) == len(new_row) and all(str(a or "") in str(b or "") for a, b in zip(row, new_row)):
            continue
        # A word may be in the adjacent header cell, or a unit may have been
        # split off as an extra column. Require the complete text in row order.
        if " ".join(v for v in row if v) == " ".join(v for v in new_row if v):
            continue
        # Whitespace inserted by a boundary inside a label is not in the PDF.
        # The text grid may additionally clip the rightmost unit. Only repair
        # the header when every printed character survives, in order.
        if index == 0 and not any(is_numeric_cell(v) for v in new_row if v):
            old = "".join("".join(v for v in row if v).split())
            new = "".join("".join(v for v in new_row if v).split())
            if old and new.startswith(old):
                continue
        return False
    return True


def _printed_signature(cells: list[dict]) -> tuple[str, tuple[int, ...]]:
    return ("".join("".join(c["raw_text"].split()) for c in cells),
            tuple(id(g) for c in cells for g in c["raw_characters"] if g["text"].strip()))


def _cell_evidence(table: dict, *, combine_units: bool = False, whole_heading: bool = False) -> Counter:
    """Match the same text and original glyphs, even when a number repeats."""
    groups = {}
    for c in table["cells"]:
        if not c["raw_text"].strip():
            continue
        r = 0 if combine_units and c["row"] == 1 else c["row"]
        col = 0 if whole_heading and r == 0 else c["column"]
        groups.setdefault((r, col), []).append(c)
    return Counter(_printed_signature(cells) for cells in groups.values())


def _keeps_shared_heading(prior: dict, proposal: dict) -> bool:
    """Only re-partition the two printed header lines. Never move a reading."""
    grid = proposal["grid"]
    if (len(prior["grid"]) != len(grid) or any(len(a) != len(b) for a, b in zip(prior["grid"], grid))
            or any(c["rowspan"] != 1 or c["colspan"] != 1 for c in prior["cells"])):
        return False

    def body(table):
        return {(c["row"], c["column"]): _printed_signature([c])
                for c in table["cells"] if c["row"] >= 2}

    def ink(table):
        return sorted(id(g) for c in table["cells"] if c["row"] < 2
                      for g in c["raw_characters"] if g["text"].strip())

    def line(values):
        return "".join("".join((v or "").split()) for v in values)

    # A prior boundary can bisect the parent title, even outside the
    # proposed span. Compare complete printed lines in reading order.
    upper, lower = proposal["raw_matrix"][:2]
    names = [v.partition("\n") for v in upper if v]
    before = prior["raw_matrix"]
    return (line(before[0]) == line(x[0] for x in names)
            and line(before[1]) == line(x[2] for x in names) + line(lower)
            and ink(prior) == ink(proposal) and body(prior) == body(proposal))


def _keeps_section_cells(prior: dict, proposal: dict) -> bool:
    """Only a clipped outer header may grow. No reading may change its slot."""
    rows = prior["grid"]
    if (prior["method"] != "pdfplumber_text_geometry" or len(rows) != len(proposal["grid"])
            or any(len(a) != len(b) for a, b in zip(rows, proposal["grid"]))
            or any(c["rowspan"] != 1 or c["colspan"] != 1 for c in prior["cells"])):
        return False

    def evidence(table):
        # A label spans empty slots. Never discard a glyph in an apparently
        # empty slot, even when the earlier extractor produced no text there.
        return {(c["row"], c["column"]): signature for c in table["cells"]
                if any(signature := _printed_signature([c]))}

    before, after = evidence(prior), evidence(proposal)
    last = 0, len(rows[0]) - 1
    if last not in before or last not in after:
        return False
    prefix, glyphs = before.pop(last)
    label, printed = after.pop(last)
    return bool(before == after and prefix and glyphs
                and label.startswith(prefix) and printed[:len(glyphs)] == glyphs)


def _unit_subheader(matrix: list, rows: list) -> bool:
    if len(matrix) != len(rows) + 1 or len(matrix[1]) != len(rows[0]):
        return False
    labels = [x.strip() for x in matrix[1] if x and x.strip()]
    return (len(labels) >= 2 and all(re.fullmatch(r"(?:\([^()]+\)|\[[^\[\]]+\])", x) and
            any(c.isalpha() or c in "%‰°" for c in x) for x in labels))


_FRAME_NOTES = {
    "shaded": ("caption_and_shaded_columns", "check_pdf_shaded_columns"),
    "comparison": ("caption_and_comparison_rows", "check_pdf_comparison"),
    "measurements": ("caption_and_shared_heading", "check_pdf_shared_heading"),
    "triangle": ("caption_and_triangular_pairs", "check_pdf_triangular_pairs"),
    "sections": ("caption_and_repeated_section_rows", "check_pdf_section"),
    "pairs": ("caption_and_repeated_column_groups", "check_pdf_column_groups"),
    "groups": ("caption_and_repeated_rule_groups", "check_pdf_group"),
    "three_rules": ("caption_three_rules_and_repeated_columns", "check_pdf_alignment"),
}


def _framed_table(page, region, number, table_id, opts, prior):
    box = tuple(region["bbox"])
    layout, result = framed_grid(page, region, prior["method"] if prior else None)
    if not result:
        return None
    boxes, rows = result
    units = heading = False
    sections, paired = layout == "sections", layout == "pairs"
    if prior and layout == "three_rules":
        old = prior["raw_matrix"]
        units = _unit_subheader(old, rows)
        # A shifted text boundary can split a heading and leave the final
        # column nameless. Require the identical heading text in print order.
        heading = (len(old) == len(rows) and len(old[0]) == len(rows[0])
                   and any(not value for value in old[0]) and all(rows[0]))
        if not (units or heading):
            return None
    if len(rows) * len(rows[0]) > opts.max_cells:
        raise ParseError("PDF table grid exceeds max_cells")
    grid = _WordGrid(box, boxes, rows, _pdf_neighbor_text(page, box, above=True) or region["label"],
                     layout=layout)
    proposal = _pdf_table(page, grid, table_id, number, opts, text_strategy=True)
    if not proposal["cells"]:
        return None
    if prior and layout == "measurements":
        if not _keeps_shared_heading(prior, proposal):
            return None
    elif prior and sections:
        if not _keeps_section_cells(prior, proposal):
            return None
    elif prior:
        original = _cell_evidence(prior, combine_units=units, whole_heading=heading)
        if original - _cell_evidence(proposal, whole_heading=heading):
            return None
    evidence, flag = _FRAME_NOTES[layout]
    section_by_row = {}
    if sections:
        label = None
        for index, row in enumerate(proposal["grid"]):
            if len(set(row)) == 1:
                label = row[0]
            elif label:
                section_by_row[index] = label
    for cell in proposal["cells"]:
        # A glyph omitted by word extraction or moved across a row boundary
        # invalidates the entire proposal, including superscripts and footnotes.
        if layout in ("measurements", "triangle"):
            if not matches_printed_lines(cell["raw_text"], cell["raw_characters"]):
                return None
            if cell["column"] and cell["row"] >= 2 and "\n" in cell["raw_text"]:
                cell.setdefault("review_flags", []).append("check_wrapped_cell")
        elif not matches_printed_text(cell["raw_text"], cell["raw_characters"],
                                      single_line=layout in ("comparison", "shaded") or sections or
                                      (paired and cell["column"] > 0)):
            return None
        if layout in ("triangle", "shaded") and cell["raw_text"] in ("–", "—", "-"):
            cell["status"] = "unresolved"
            cell.setdefault("review_flags", []).append("check_pdf_dash")
        if paired and not cell["column"] and cell["row"] >= 2 and cell["raw_text"]:
            cell["text_reconstruction"] = "Rotated PDF characters in baseline order; spaces inferred from gaps"
        if sections and prior and cell["row"] == 0 and cell["column"] == len(rows[0]) - 1:
            previous = prior["raw_matrix"][0][-1]
            if "".join(previous.split()) != "".join(cell["raw_text"].split()):
                cell["previous_header_text"] = previous
                cell["status"] = "unresolved"
                cell.setdefault("review_flags", []).append("check_pdf_header_extension")
        if cell["row"] in section_by_row:
            cell["section_label_cell"] = section_by_row[cell["row"]]
            raw = cell["raw_text"]
            if cell["column"] and raw.count("(") != raw.count(")"):
                cell["status"] = "unresolved"
                cell.setdefault("review_flags", []).append("check_pdf_parenthesis")
        cell.setdefault("review_flags", []).append(flag)
    proposal["layout_evidence"] = evidence
    return proposal


def _partial_heading_rule(page: _TablePage, table: dict, labels: set[int]) -> bool:
    """A short horizontal rule between two printed lines can group several columns."""
    boxes = {(c["row"], c["column"]): c["bbox"] for c in table["cells"]
             if c["row"] <= 1 and c["column"] in labels and c.get("bbox")}
    if len(boxes) != 2 * len(labels):
        return False
    top = max((boxes[0, i][1] + boxes[0, i][3]) / 2 for i in labels)
    bottom = min((boxes[1, i][1] + boxes[1, i][3]) / 2 for i in labels)
    centers = [(boxes[1, i][0] + boxes[1, i][2]) / 2 for i in labels]
    left, right = min(centers), max(centers)
    return any(edge.get("orientation") == "h" and top < edge["top"] < bottom
               and table["bbox"][0] + 1 < edge["x0"] < left and edge["x1"] > right
               for edge in page.edges)


def _flag_flat_headings(page: _TablePage, table: dict) -> None:
    """A shared label can land in a single slot or be split across occupied slots."""
    if table["method"] not in ("pdfplumber_text_geometry", "pdfplumber_aligned_words") or not table["cells"]:
        return
    if table.get("layout_evidence") or len(table["grid"]) < 4:
        return
    upper, lower = table["raw_matrix"][:2]
    if lower[0]:
        return
    units = {i for i, s in enumerate(lower) if s and s.startswith(("[", "("))}
    labels = {i for i, s in enumerate(lower) if i not in units and s and any(ch.isalpha() for ch in s)}
    if len(labels) < 2 or not any(upper[i] for i in labels):
        return
    uncertain = (units and any(not upper[i] for i in labels)) or _partial_heading_rule(page, table, labels)
    for cell in table["cells"]:
        if cell["row"] <= 1 and cell["column"] in labels and uncertain:
            cell["status"] = "unresolved"
            cell.setdefault("review_flags", []).append("check_pdf_uncertain_heading")
        elif cell["row"] == 1 and cell["column"] in units:
            text = cell["raw_text"]
            if text.count("[") != text.count("]") or text.count("(") != text.count(")"):
                cell["status"] = "unresolved"
                cell.setdefault("review_flags", []).append("check_pdf_unit_brackets")


def _flag_flat_sections(table: dict) -> None:
    """Warn when repeated names in separate blocks have no reliable group mapping."""
    if table["method"] != "pdfplumber_text_geometry" or not table["cells"]:
        return
    groups = 0
    first_seen = {}
    repeated = set()
    for row in table["raw_matrix"][1:]:
        if not row or not row[0]:
            continue
        if not any(s and any(ch.isdigit() for ch in s) for s in row[1:]):
            groups += 1
        elif groups and first_seen.setdefault(row[0], groups) != groups:
            repeated.add(row[0])
    if len(repeated) < 2:
        return
    for cell in table["cells"]:
        if cell["row"] and cell["raw_text"]:
            cell["status"] = "unresolved"
            cell.setdefault("review_flags", []).append("check_pdf_section_order")


def _flag_incomplete_frame(page, region: dict, table: dict) -> bool:
    box = region["bbox"]
    if table["bbox"][3] > box[3] + 1 and same_table_area(box, table["bbox"]):
        for cell in table["cells"]:
            if any(g["text"].strip() and g["top"] >= box[3] for g in cell["raw_characters"]):
                cell["status"] = "unresolved"
                cell.setdefault("review_flags", []).append("check_pdf_below_frame")
    missing, tail = frame_gaps(page, box, table)
    if not missing and not tail:
        return False
    last = len(table["grid"]) - 1
    for cell in table["cells"]:
        if cell["id"] in missing:
            cell["status"] = "unresolved"
            cell.setdefault("review_flags", []).append("check_pdf_frame_coverage")
        if tail and cell["row"] == last:
            cell["status"] = "unresolved"
            cell.setdefault("review_flags", []).append("check_pdf_table_tail")
    if missing:
        table["partial_region"] = region["label"]
    return bool(missing)


def _recover_captioned_tables(page: _TablePage, tables: list[dict], number: int, first_id: int,
                              opts: Options, joined_edges=()) -> list[dict]:
    """Only replace a flat grid if all its readings are retained in the same places."""
    remaining = []
    frames = captioned_regions(page)
    def extract(found, ident):
        return _pdf_table(page, found, ident, number, opts)

    if joined_edges:
        check_rule_positions(page, tables, extract)
    for frame in check_open_sides(page, tables, joined_edges, extract):
        if not any(same_table_area(frame["bbox"], existing["bbox"]) for existing in frames):
            frames.append(frame)
    for region in frames:
        box = tuple(region["bbox"])
        hits = [i for i, t in enumerate(tables) if _intersects_table(box, t)]
        prior = [i for i in hits if tables[i]["cells"]]
        covered = region_covered(box, tables) and not any(
            tables[i].get("partial_region") == region["label"] for i in prior)
        inferred = ("pdfplumber_text_geometry", "pdfplumber_aligned_words")
        if prior and (len(prior) > 1 or tables[prior[0]]["method"] not in inferred):
            if not covered:
                remaining.append(region)
            continue
        index = prior[0] if prior else len(tables)
        if prior and not covered:
            _flag_incomplete_frame(page, region, tables[index])
            remaining.append(region)
            continue
        if not prior and len(hits) == 1:
            rejected = tables[hits[0]]
            a, b, c, d = rejected["bbox"]
            # Text bounds end at the outer glyphs, a few points inside the rules.
            # Retain small subregions and candidates extending outside the frame.
            inside = box[0] <= a and box[1] <= b and c <= box[2] and d <= box[3]
            header_edges = region.get("column_edges", ())
            shaded_heading = (region.get("method") == "caption_and_shaded_header"
                              and abs(box[1] - b) <= 1 and abs(region["header_bottom"] - d) <= 1
                              and all(any(abs(edge - x) <= 1 for edge in header_edges) for x in (a, c)))
            if (shaded_heading or all(abs(x - y) <= 1 for x, y in zip(rejected["bbox"], box))
                    or (inside and (rejected.get("failure_reason") == "unsupported_rotated_text_grid"
                                    or same_table_area(box, rejected["bbox"])))):
                index = hits[0]
        candidate = _framed_table(page, region, number, f"table-{first_id + index}", opts,
                                  tables[index] if prior else None)
        if candidate:
            if index < len(tables) and not prior:
                candidate["rejected_candidate"] = {
                    key: tables[index][key] for key in ("bbox", "failure_reason", "candidate_shape")
                    if key in tables[index]
                }
            tables[index:index + 1] = [candidate]
        elif prior:
            if _flag_incomplete_frame(page, region, tables[index]):
                remaining.append(region)
        elif not covered:
            remaining.append(region)
    bind_table_labels(tables, frames)
    bind_below_labels(page, tables, frames)
    for table in tables:
        _flag_flat_headings(page, table)
        _flag_flat_sections(table)
    return remaining


def _refine_text_grids(page: _TablePage, tables: list[dict], number: int, first_id: int, opts: Options) -> None:
    for grid in _pdf_word_grids(page, opts):
        matches = [i for i, table in enumerate(tables) if _intersects_table(grid.bbox, table)]
        if len(matches) > 1:
            continue
        index = matches[0] if matches else len(tables)
        if matches and tables[index]["status"] != "untrusted":
            original = tables[index]["raw_matrix"]
            if len(original) == len(grid.rows) + 1:
                footer = " ".join(v for v in original[-1] if v).strip()
                note_text = _pdf_neighbor_text(page, grid.bbox, above=False)
                if footer and footer in note_text.splitlines():
                    original = original[:-1]
            if original == grid.rows or not _retains_text(original, grid.rows):
                continue
        proposal = _pdf_table(page, grid, f"table-{first_id + index}", number, opts, text_strategy=True)
        if proposal["status"] == "untrusted":
            continue
        if matches:
            tables[index] = proposal
        else:
            tables.append(proposal)


def _merge_pdf_wrapped_rows(table: dict) -> None:
    """Join text-strategy continuation lines while retaining every source glyph."""
    matrix = table.get("raw_matrix", [])
    if not matrix:
        return
    cells_by_pos = {(cell["row"], cell["column"]): cell for cell in table["cells"]}
    groups: list[list[int]] = []
    for row_index, row in enumerate(matrix):
        if not any(str(value or "").strip() for value in row):
            continue
        if groups and _pdf_wrapped_row_evidence(matrix[groups[-1][-1]], row,
                                                groups[-1][-1], row_index, cells_by_pos):
            groups[-1].append(row_index)
        else:
            groups.append([row_index])
    if all(len(group) == 1 for group in groups) and len(groups) == len(matrix):
        return
    columns = max((len(row) for row in matrix), default=0)
    merged_cells, merged_matrix, merged_grid = [], [], []
    for new_row, source_rows in enumerate(groups):
        values, grid_row = [], []
        for column in range(columns):
            source_cells = [cells_by_pos[(row, column)] for row in source_rows
                            if (row, column) in cells_by_pos]
            texts = [cell["raw_text"] for cell in source_cells if cell["raw_text"].strip()]
            value = "\n".join(texts) if texts else ("" if source_cells else None)
            values.append(value)
            if not source_cells:
                grid_row.append(None)
                continue
            cid = f"{table['id']}-cell-{len(merged_cells) + 1}"
            boxes = [cell["bbox"] for cell in source_cells]
            chars = sorted((char for cell in source_cells for char in cell["raw_characters"]),
                           key=lambda char: (float(char.get("top", 0)), float(char.get("x0", 0))))
            merged = {**source_cells[0], "id": cid, "row": new_row, "column": column,
                      "rowspan": 1, "colspan": 1,
                      "bbox": [min(box[0] for box in boxes), min(box[1] for box in boxes),
                               max(box[2] for box in boxes), max(box[3] for box in boxes)],
                      "raw_text": value or "", "raw_characters": chars,
                      "source_cell_ids": [cell["id"] for cell in source_cells]}
            merged_cells.append(merged)
            grid_row.append(cid)
        merged_matrix.append(values)
        merged_grid.append(grid_row)
    table["cells"] = merged_cells
    table["raw_matrix"] = merged_matrix
    table["grid"] = merged_grid


def _pdf_wrapped_row_evidence(previous: list[Any], current: list[Any], previous_index: int,
                              current_index: int, cells_by_pos: dict) -> bool:
    """Merge only a physically adjacent, multi-column lexical continuation.

    An empty leading cell alone is deliberately insufficient: it is common in
    hierarchical tables with real values in the remaining columns.
    """
    columns = max(len(previous), len(current))
    if columns < 3:
        return False
    prev = [str(value or "").strip() for value in previous] + [""] * (columns - len(previous))
    curr = [str(value or "").strip() for value in current] + [""] * (columns - len(current))
    populated = [index for index, value in enumerate(curr) if value]
    if not populated or not all(prev[index] for index in populated):
        return False
    if len(populated) == 1:
        column = populated[0]
        if column in (0, columns - 1) or not prev[0] or not prev[-1]:
            return False
        continuation = curr[column]
        if not (continuation[:1] in {"Δ", "δ", "β", "γ", "α", "κ", "λ", "μ", "ν", "ω"}
                or prev[column].rstrip().endswith(("-", "–", "—"))
                or continuation[:1].islower()):
            return False
    elif (len(populated) == 2 and populated[0] == 0 and populated[1] == columns - 1
          and all(not curr[index] for index in range(1, columns - 1))):
        # Multiple alignment/content clues: both edge columns continue, an
        # inner cell remains occupied only in the preceding row, and the source
        # fragment begins as a lowercase continuation (e.g. Laboratory/stored).
        first, last = curr[0], curr[-1]
        if (len(first.split()) > 1 or not re.fullmatch(r"[A-Z0-9][A-Za-z0-9._-]*", first)
                or not last[:1].islower() or not re.search(r"\s", prev[0])
                or not prev[0] or not prev[-1]):
            return False
    else:
        return False
    prev_cells = [cells_by_pos.get((previous_index, column)) for column in populated]
    curr_cells = [cells_by_pos.get((current_index, column)) for column in populated]
    if any(cell is None for cell in [*prev_cells, *curr_cells]):
        return False
    for before, after in zip(prev_cells, curr_cells):
        if abs(float(before["bbox"][3]) - float(after["bbox"][1])) > 1.5:
            return False
    return True


def _continuations(tables: list[dict]) -> None:
    """Flag explicit continued captions + previous same table number, never merge."""
    for table in tables:
        caption = (table.get("caption") or {}).get("raw_text", "")
        if not re.search(r"\bcontinu(?:ed|ation)\b", caption, re.I):
            continue
        label = re.search(r"\btable\s+([A-Za-z]?\d+)\b", caption, re.I)
        if not label:
            continue
        candidates = []
        for earlier in tables:
            old = (earlier.get("caption") or {}).get("raw_text", "")
            old_label = re.search(r"\btable\s+([A-Za-z]?\d+)\b", old, re.I)
            if earlier["page"] == table["page"] - 1 and old_label and old_label[1].lower() == label[1].lower():
                if earlier["raw_matrix"] and table["raw_matrix"] and len(earlier["raw_matrix"][0]) == len(table["raw_matrix"][0]):
                    candidates.append(earlier["id"])
        table["continuation"] = {"status": "explicit_caption_candidate" if candidates else "unresolved",
                                 "candidate_ids": candidates, "merged": False,
                                 "headers_copied": False}


def parse_tsv(raw: str, width: int, height: int, *, expected_page: int | None = None,
              diagnostics: dict | None = None) -> list[dict]:
    columns = ["level", "page_num", "block_num", "par_num", "line_num", "word_num",
               "left", "top", "width", "height", "conf", "text"]
    # Tesseract emits literal text (including quotes), not CSV quoting.
    reader = csv.reader(io.StringIO(raw), delimiter="\t", quoting=csv.QUOTE_NONE)
    if next(reader, None) != columns:
        raise ParseError("Tesseract returned invalid TSV header")
    words = []
    seen_words: set[tuple[int, ...]] = set()
    for fields in reader:
        try:
            if len(fields) != len(columns):
                raise ValueError("TSV row must have exactly 12 columns")
            row = dict(zip(columns, fields))
            level = int(row["level"])
            hierarchy = tuple(int(row[k]) for k in columns[1:6])
            if expected_page is not None and hierarchy[0] != expected_page:
                raise ValueError(f"TSV input page must be {expected_page}")
            if not 1 <= level <= 5 or hierarchy[0] < 1 or any(v < 0 for v in hierarchy):
                raise ValueError("invalid hierarchy identifiers")
            # At each level its IDs are positive and all lower-level IDs zero.
            if any(v < 1 for v in hierarchy[:level]) or any(hierarchy[level:]):
                raise ValueError("invalid hierarchy identifiers for level")
            if level != 5:
                if row["text"]:
                    raise ValueError("text on a nonword TSV row")
                continue
            x, y, w, h = (int(row[k]) for k in ("left", "top", "width", "height"))
            conf = float(row["conf"])
            origin_marker = (x, y, w, h) == (0, 0, 0, 0)
            if (min(x, y, w) < 0 or (h <= 0 and not origin_marker) or x + w > width or y + h > height
                    or not math.isfinite(conf)):
                raise ValueError("invalid bounds or confidence")
            if not -1 <= conf <= 100:
                raise ValueError("confidence outside range")
            if hierarchy in seen_words:
                raise ValueError("duplicate word hierarchy identifiers")
            seen_words.add(hierarchy)
            if w == 0:
                # Tesseract may emit a zero-width ASCII space at the left edge,
                # including an all-zero rectangle. Never erase a visible value.
                if (diagnostics is None or expected_page != 1 or x != 0 or conf < 0
                        or not re.fullmatch(r" +", row["text"])):
                    raise ValueError("invalid bounds or confidence")
                diagnostics["empty_edge_markers"] = diagnostics.get("empty_edge_markers", 0) + 1
                continue
            if not row["text"]:
                continue
            words.append({"raw_text": row["text"], "bbox_pixels": [x, y, x + w, y + h],
                          "confidence": conf, "line": [int(row[k]) for k in
                                                         ("page_num", "block_num", "par_num", "line_num")]})
        except (TypeError, ValueError, KeyError) as exc:
            raise ParseError(f"Invalid Tesseract word: {exc}") from exc
    return words


def _ocr_grid_box(table):
    evidence = table.get("rule_evidence", {})
    if evidence.get("coordinates") == "image_pixels_top_left":
        return evidence["bbox"]
    boxes = [c["bbox"] for c in table["cells"] if c.get("bbox")]
    if boxes:
        return [fn(b[i] for b in boxes) for i, fn in enumerate((min, min, max, max))]
    return None


def _collect_scan_regions(report, page=None, tables=()) -> bool:
    """Deduplicate location hints against native areas and the primary OCR grid."""
    readings = [report.get(k) for k in ("ocr", "ocr_check")]
    readings = [r for r in readings if r and r.get("table_detection", {}).get("regions_to_review")]
    if not readings:
        return False
    primary = report["ocr"]
    width, height = page_size(primary)
    known = [page_box(box, primary) for t in primary["table_candidates"] if (box := _ocr_grid_box(t))]
    if page is not None and not page.rotation and page.cropbox:
        left, top, right, bottom = page.cropbox
        if left < right and top < bottom:
            sx, sy = width / (right - left), height / (bottom - top)
            native = [t for t in tables if t.get("cells")] + report.get("table_regions", [])
            for item in native:
                if item.get("bbox"):
                    a, b, c, d = item["bbox"]
                    known.append([(a - left) * sx, (b - top) * sy, (c - left) * sx, (d - top) * sy])
    added = False
    for reading in readings:
        w, h = page_size(reading)
        for item in reading["table_detection"]["regions_to_review"]:
            a, b, c, d = page_box(item["bbox"], reading)
            if not (0 <= a < c <= w and 0 <= b < d <= h):
                continue
            box = [a * width / w, b * height / h, c * width / w, d * height / h]
            if any(same_table_area(box, prior) for prior in known):
                continue
            known.append(box)
            report.setdefault("table_regions", []).append({
                **item, "coordinates": "page_pixels_top_left", "bbox": [a, b, c, d],
                "page_size_pixels": [w, h], "reading": "ocr" if reading is primary else "ocr_check"})
            added = True
    return added


def _ocr_rows(words: list[dict], number: int, *, diagnostics: dict | None = None,
              min_confidence: float = 70.0, image: Any = None, propose_region: bool = False,
              raster_top: int = 0) -> list[dict]:
    """Expose only spatially supported OCR grids. All remain unresolved."""
    rejected = Counter()
    tables = []
    # A native title outside the raster may anchor visible rules. It cannot
    # turn an aligned reference list inside the raster into a grid on its own.
    inside = [w for w in words if w["bbox_pixels"][1] >= raster_top] if raster_top else words
    aligned = list(aligned_candidates(inside, rejected, external_title=bool(raster_top)))
    tilt = tilted_grid(image, inside, aligned)
    if tilt and tilt.rows:
        aligned = [tilt.rows]
    hint = {} if propose_region and not aligned else None
    regions = []
    frames = (ruled_candidates(image, words, rejected, hint=hint, regions=regions, tilt=tilt)
              if image is not None else iter(()))
    candidates = reconcile_grids(aligned, frames)
    for rows, frame in candidates:
        if frame is None:
            if tilt and tilt.conflict:
                rejected["tilted_row_conflict"] += 1
                if diagnostics is not None:
                    diagnostics["tilted_row_conflict"] = True
                continue
            rows = join_header_units(rows)
            if unresolved_header(rows, regions):
                rejected["multiline_header_unresolved"] += 1
                continue
        index = len(tables) + 1
        suffix = "" if index == 1 else f"-{index}"
        method = "ocr_captioned_rules" if frame else "ocr_aligned_rows_heuristic"
        table = _table(f"ocr-table-page-{number}{suffix}", number, method)
        if tilt and rows is tilt.rows and frame is None:
            table["layout_rotation_degrees_ccw"] = tilt.angle
        if rows[0][0] and rows[0][0].preceding_words:
            table["preceding_words"] = list(rows[0][0].preceding_words)
        if frame:
            table["rule_evidence"] = {
                "coordinates": "image_pixels_top_left", "bbox": list(frame.bounds),
                "header_divider": frame.divider, "column_cuts": frame.cuts,
                "caption_words": frame.caption.words,
                "unassigned_header": frame.unassigned_header,
            }
            if frame.uncertain_readings:
                positions = [{"row": r, "column": c} for r, c in frame.uncertain_readings]
                if len(positions) == 1:
                    table["rule_evidence"]["uncertain_reading"] = positions[0]
                else:
                    table["rule_evidence"]["uncertain_readings"] = positions
                if diagnostics is not None:
                    diagnostics.setdefault("uncertain_readings", []).extend(
                        {"matrix": index - 1, **position} for position in positions)
            if frame.rotation_ccw is not None:
                table["rule_evidence"].update({
                    "coordinates": "deskewed_image_pixels_top_left",
                    "layout_rotation_degrees_ccw": frame.rotation_ccw,
                    "rotation_center_pixels": [image.width / 2, image.height / 2],
                })
        table["limitations"] = ["Row and column assignments are provisional; blanks are not zero",
                                "Compare every value, sign, unit and decimal point with the page image"]
        for r, row in enumerate(rows):
            texts, ids = [], []
            for c, span in enumerate(row):
                if span is None:
                    texts.append(None)
                    ids.append(None)
                    continue
                cid = f"{table['id']}-cell-{len(table['cells']) + 1}"
                text = ocr_cell_text(span)
                table["cells"].append({"id": cid, "row": r, "column": c, "rowspan": None,
                                       "colspan": None, "raw_text": text, "bbox": list(span.bounds),
                                       "coordinates": "image_pixels_top_left", "word_records": span.words,
                                       "span_evidence": "unresolved", "status": "unresolved"})
                if text != span.text:
                    table["cells"][-1]["text_reconstruction"] = (
                        "No inserted space between adjacent Han tokens on one line, see word_records")
                if span.dividers:
                    table["cells"][-1]["divider_records"] = list(span.dividers)
                if span.split_header:
                    table["cells"][-1]["split_header"] = True
                if span.offset_header:
                    table["cells"][-1]["offset_header"] = True
                if span.possible_page_number:
                    table["cells"][-1]["possible_page_number"] = True
                if span.note_column:
                    table["cells"][-1]["note_column"] = True
                if span.adjacent_prose:
                    table["cells"][-1]["adjacent_prose"] = True
                if span.missing_unit:
                    table["cells"][-1]["missing_unit"] = True
                if span.joined_row:
                    table["cells"][-1]["joined_row"] = True
                texts.append(text)
                ids.append(cid)
            table["raw_matrix"].append(texts)
            table["grid"].append(ids)
        row_gaps = []
        gaps = unassigned_gaps(image, rows, page_words=words, row_gaps=row_gaps)
        if gaps and diagnostics is not None:
            diagnostics.setdefault("unassigned_ink", []).extend({"matrix": index - 1, **gap} for gap in gaps)
        if row_gaps and diagnostics is not None:
            diagnostics.setdefault("unassigned_rows", []).extend({"matrix": index - 1, **gap} for gap in row_gaps)
        if regions and diagnostics is not None and (box := _ocr_grid_box(table)):
            a, b, c, d = box
            for region in regions:
                left, top, right, bottom = region["bbox"]
                if (left <= a < c <= right and top <= b < d <= bottom
                        and not same_table_area(region["bbox"], box)):
                    table["partial_region"] = region["label"]
                    diagnostics.setdefault("partial_grids", []).append(index - 1)
                    break
        mark_review_items(table, min_confidence, gaps=gaps, image=image, row_gaps=row_gaps)
        warnings = table["review_summary"]["by_reason"]
        if diagnostics is not None and any(reason in warnings for reason in (
                "check_row_origin", "check_missing_unit", "check_header_alignment")):
            diagnostics.setdefault("uncertain_headers", []).append(index - 1)
        if diagnostics is not None and "check_row_boundary" in warnings:
            start = min(c["row"] for c in table["cells"] if "check_row_boundary" in c["review_flags"])
            diagnostics.setdefault("uncertain_rows", []).append({"matrix": index - 1, "from_row": start})
        tables.append(table)
    if diagnostics is not None:
        diagnostics.update({"provisional_grids": len(tables), "rejected_groups": dict(rejected)})
        if regions:
            grids = [box for table in tables if (box := _ocr_grid_box(table))]
            remaining = [r for r in regions if not any(same_table_area(r["bbox"], box) for box in grids)]
            if remaining:
                diagnostics["regions_to_review"] = remaining
        if not tables and hint:
            diagnostics["region_hint"] = hint
    return tables


@contextmanager
def _ocr_workspace(deadline: float) -> Iterator[Path]:
    directory = tempfile.TemporaryDirectory(prefix="literature-ocr-")
    try:
        yield Path(directory.name)
    finally:
        try:
            directory.cleanup()
        except PermissionError as exc:
            # On Windows a just-closed engine file can still have a sharing violation.
            remaining = deadline - time.monotonic()
            if getattr(exc, "winerror", None) != 32 or remaining <= 0:
                raise
            time.sleep(min(0.05, remaining))
            # cleanup() can detach its finalizer on the first attempt. Retry removal directly.
            shutil.rmtree(directory.name)


def _ocr_image(image: Any, number: int, opts: Options, deadline: float, mapper=None, *, raster_top: int = 0) -> dict:
    _check(deadline)
    if image.width * image.height > opts.max_pixels:
        raise ParseError("Rendered image exceeds max_pixels; reduce DPI or raise limit")
    executable = shutil.which(opts.tesseract)
    if not executable:
        raise ParseError("Tesseract executable missing; install Tesseract and language data, then use --tesseract PATH")
    model_args = []
    if opts.tessdata_dir is not None:
        # Only preflight files when OCR is needed. Never let a missing local
        # model fall back to a different directory or change the parent process.
        models = Path(opts.tessdata_dir).absolute()
        requested = set(opts.language.split("+"))
        try:
            missing = sorted(code for code in requested if not (models / f"{code}.traineddata").is_file())
        except OSError as exc:
            raise ParseError("Cannot read --tessdata-dir") from exc
        if missing:
            raise _LanguageLoadError(missing)
        model_args = ["--tessdata-dir", str(models)]
    psm = 4 if opts.ocr_layout == "column" else 3
    with _ocr_workspace(deadline) as td:
        png = td / "page.png"
        image.save(png, format="PNG")
        # File-backed stdout avoids unbounded capture of a hostile/noisy engine.
        out_path, err_path = td / "engine.tsv", td / "engine.err"
        with out_path.open("wb") as out, err_path.open("wb") as err:
            try:
                # The named "tsv" config may be absent in a local folder of
                # language models. Request TSV explicitly instead of plain text.
                process = subprocess.Popen([executable, str(png), "stdout", *model_args, "-l", opts.language,
                                            "--dpi", str(opts.dpi), "--psm", str(psm),
                                            "-c", "tessedit_create_tsv=1"], shell=False,
                                           stdout=out, stderr=err,
                                           start_new_session=os.name != "nt" and not _IN_WORKER)
                engine_deadline = min(deadline, time.monotonic() + opts.ocr_timeout)
                try:
                    while process.poll() is None:
                        if out_path.stat().st_size > opts.max_output_bytes or err_path.stat().st_size > opts.max_output_bytes:
                            raise ParseError("Tesseract output exceeds max_output_bytes")
                        if time.monotonic() >= engine_deadline:
                            raise ParseError("Tesseract exceeded OCR timeout")
                        time.sleep(min(.05, max(.001, engine_deadline - time.monotonic())))
                    completed_code = process.wait(timeout=5)
                finally:
                    if process.poll() is None:
                        _stop_tree(process.pid, process.kill, process_group=not _IN_WORKER)
                        try:
                            process.wait(timeout=5)
                        except subprocess.TimeoutExpired:
                            # A tree tool can return success before termination,
                            # or fail to reap the exact process. Still enforce it.
                            process.kill()
                            process.wait(timeout=5)
            except OSError as exc:
                raise ParseError(f"Cannot start Tesseract: {exc}") from exc
        if out_path.stat().st_size > opts.max_output_bytes or err_path.stat().st_size > opts.max_output_bytes:
            raise ParseError("Tesseract output exceeds max_output_bytes")
        _check_ocr_languages(err_path, opts.language)
        if completed_code:
            if model_args:
                raise ParseError(f"Tesseract failed ({completed_code}) with local language data; check --tessdata-dir")
            with err_path.open("rb") as errors:
                detail = errors.read(2000).decode("utf-8", errors="replace")
            raise ParseError(f"Tesseract failed ({completed_code}): {detail}")
        raw = out_path.read_text(encoding="utf-8")
    # The OCR input is one PNG, independent of its page number in the source document.
    detection = {}
    words = parse_tsv(raw, image.width, image.height, expected_page=1, diagnostics=detection)
    if len(words) + detection.get("empty_edge_markers", 0) > opts.max_cells:
        raise ParseError("OCR word count exceeds max_cells")
    for word in words:
        if mapper:
            x0, y0, x1, y1 = word["bbox_pixels"]
            points = [mapper(x0, y0), mapper(x1, y1)]
            word["bbox_pdf_points_bottom_left"] = [min(p[0] for p in points), min(p[1] for p in points),
                                                   max(p[0] for p in points), max(p[1] for p in points)]
    mean = sum(w["confidence"] for w in words) / len(words) if words else None
    lines: dict[tuple, list[str]] = {}
    for word in words:
        lines.setdefault(tuple(word["line"]), []).append(word["raw_text"])
    candidates = _ocr_rows(words, number, diagnostics=detection, min_confidence=opts.min_ocr_confidence,
                           image=image, propose_region=opts.ocr_check_region and not raster_top,
                           raster_top=raster_top)
    _check(deadline)
    return {"engine": "tesseract", "language": opts.language, "dpi": opts.dpi,
            "page_segmentation_mode": psm,
            "raw_tsv": raw, "text": "\n".join(" ".join(line) for line in lines.values()),
            "text_reconstruction": "TSV word order with inserted spaces/newlines; raw_tsv retained",
            "words": words, "mean_word_confidence": mean, "image_size_pixels": [image.width, image.height],
            "status": "pending_review", "quality": "noisy_or_empty" if mean is None or
            any(w["confidence"] < opts.min_ocr_confidence for w in words) else "confidence_only_not_validated",
            "table_detection": detection, "table_candidates": candidates}


def _deskewed_check(image, number: int, opts: Options, deadline: float) -> dict:
    """Keep raw TSV in check coordinates. Use the inverse transform for review and comparison."""
    _check(deadline)
    if image.width * image.height > opts.max_pixels:
        raise ParseError("Rendered image exceeds max_pixels")
    with check_raster(image, opts.max_pixels) as (scan, registration):
        reading = _ocr_image(scan, number, opts, deadline)
    reading["deskew"] = registration
    return reading


def _read_raster(image, number: int, opts: Options, deadline: float, mapper=None, *, deskew=False) -> dict:
    """Apply an explicit area at this pass's resolution, even on a large source."""
    if not opts.table_area:
        if deskew:
            return _deskewed_check(image, number, opts, deadline)
        return _ocr_image(image, number, opts, deadline, mapper) if mapper else _ocr_image(image, number, opts, deadline)
    if image.width * image.height > opts.max_pixels:
        raise ParseError("Rendered image exceeds max_pixels")
    box = area_pixels(opts.table_area, image.size)
    x0, y0 = box[:2]
    with image.crop(box) as crop:
        edges = ink_at_edges(crop, box, image.size)
        if deskew:
            result = _deskewed_check(crop, number, opts, deadline)
        else:
            result = _ocr_image(crop, number, opts, deadline,
                                (lambda x, y: mapper(x + x0, y + y0)) if mapper else None)
        if edges:
            result["table_detection"]["selection_edges"] = edges
    result["region"] = {"kind": "manual", "page_size_pixels": list(image.size),
                        "bbox_pixels": list(box), "origin_pixels": [x0, y0],
                        "padding_pixels": 0, "coordinates": "image_pixels_top_left"}
    return result


def _ocr_pdf(raw: bytes, number: int, opts: Options, deadline: float, *,
             region: dict | None = None, deskew=False) -> dict:
    pdfium = _dependency("pypdfium2", "ocr")
    pil = _dependency("PIL.Image", "ocr")
    with pdfium.PdfDocument(raw) as pdf:
        page = pdf[number - 1]
        try:
            width, height = page.get_size()
            scale = opts.dpi / 72
            if math.ceil(width * scale) * math.ceil(height * scale) > opts.max_pixels:
                raise ParseError("PDF raster would exceed max_pixels; reduce DPI")
            bitmap = page.render(scale=scale)
            try:
                mapper = bitmap.get_posconv(page).to_page
                image = bitmap.to_pil()
                if region:
                    focused = region.get("kind") == "captioned_image"
                    side = region.get("side")
                    if side:
                        # Split the displayed page at the second render's own
                        # midpoint. A first-pass crop can have a different origin.
                        sw, sh = image.size
                        mid = round(sw / 2)
                        if not 0 < mid < sw:
                            raise ParseError("Page too narrow for --ocr-check-side")
                        box = (0, 0, mid, sh) if side == "left" else (mid, 0, sw, sh)
                        padding = 0
                    elif focused:
                        sw, sh = region["page_size_pdf_points"]
                        if abs(sw - width) > .1 or abs(sh - height) > .1:
                            raise ParseError("PDF page dimensions disagree; cannot locate the image")
                        box, padding = region["bbox"], 4
                    else:
                        sw, sh = region["image_size_pixels"]
                        box, padding = region["bbox_pixels"], region["padding_pixels"]
                    sx, sy = image.width / sw, image.height / sh
                    x0, y0, x1, y1 = (round(v * s) for v, s in zip(box, (sx, sy, sx, sy)))
                    pad = round(padding * sy)
                    size = (x1 - x0 + 2 * pad, y1 - y0 + 2 * pad)
                    if (0 <= x0 < x1 <= image.width and 0 <= y0 < y1 <= image.height and pad >= 0
                            and size[0] * size[1] < image.width * image.height):
                        dx, dy = x0 - pad, y0 - pad
                        raster_top = round(region["image_bbox"][1] * sy) - dy if focused else 0
                        with pil.new("L", size, 255) as block, image.crop((x0, y0, x1, y1)) as crop:
                            block.paste(crop, (pad, pad))
                            if deskew and not focused:
                                result = _deskewed_check(block, number, opts, deadline)
                            else:
                                result = _ocr_image(block, number, opts, deadline,
                                                    lambda x, y: mapper(x + dx, y + dy), raster_top=raster_top)
                                if deskew:
                                    # The separate native title has a different baseline.
                                    result["deskew"] = {"status": "mixed_layout"}
                        result["region"] = {
                            "page_size_pixels": list(image.size), "bbox_pixels": [x0, y0, x1, y1],
                            "origin_pixels": [dx, dy], "padding_pixels": pad,
                            "coordinates": "image_pixels_top_left",
                        }
                        if side:
                            result["region"]["side"] = side
                            if result["table_candidates"] and result.get("words"):
                                height_px = median(w["bbox_pixels"][3] - w["bbox_pixels"][1] for w in result["words"])
                                boxes = (page_box(_ocr_grid_box(t), result) for t in result["table_candidates"])
                                if crossed := split_frames(image, boxes, height_px):
                                    result["table_detection"]["crossed_grids"] = crossed
                        return result
                    if focused:
                        raise ParseError("Cannot isolate captioned image within page bounds")
                return _read_raster(image, number, opts, deadline, mapper, deskew=deskew)
            finally:
                bitmap.close()
        finally:
            page.close()


def _report_json(report: dict):
    """Compact JSON, using bounded batches for high-volume glyph and cell lists.

    The C encoder handles one batch instead of yielding separate Python strings
    for every key, comma and coordinate. Preserve the original field order and
    byte representation for output size checks and provenance comparisons.
    """
    encode = json.JSONEncoder(ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode

    def chunks(value, key=""):
        if isinstance(value, dict) and key in {"", "native", "ocr"}:
            yield "{"
            for i, (name, item) in enumerate(value.items()):
                prefix = ("," if i else "") + encode(name) + ":"
                # Withheld tables keep their empty grids and cell lists.
                if isinstance(item, list) and not item:
                    yield prefix + "[]"
                else:
                    yield prefix
                    yield from chunks(item, name)
            yield "}"
        elif isinstance(value, list) and key in {"pages", "tables", "table_candidates", "cells"}:
            yield "["
            for i, item in enumerate(value):
                if i:
                    yield ","
                if (key == "cells" and len(item.get("raw_characters", ())) <= 128
                        and len(item.get("word_records", ())) <= 128
                        and len(item.get("raw_text", "")) <= 65536 and len(item.get("raw_html", "")) <= 65536):
                    yield encode(item)
                else:
                    yield from chunks(item)
            yield "]"
        elif isinstance(value, list) and len(value) > 128:
            yield "["
            for start in range(0, len(value), 128):
                if start:
                    yield ","
                yield encode(value[start:start + 128])[1:-1]
            yield "]"
        elif isinstance(value, str) and len(value) > 65536:
            yield '"'
            for start in range(0, len(value), 65536):
                yield encode(value[start:start + 65536])[1:-1]
            yield '"'
        else:
            yield encode(value)

    yield from chunks(report)
    yield "\n"


def _report_bytes(report: dict, limit: int) -> int:
    size = 0
    try:
        for chunk in _report_json(report):
            size += len(chunk.encode("utf-8"))
            if size > limit:
                raise ParseError("Extraction exceeds max_output_bytes; select fewer pages")
    except ParseError:
        raise
    except ValueError as exc:
        raise ParseError("Extraction contains invalid JSON values") from exc
    return size


def _document_input(path: Path | str | DocumentBytes, opts: Options) -> tuple[bytes, str, Path | None]:
    if isinstance(path, DocumentBytes):
        raw = path.raw
        suffix = path.suffix.lower()
        local_path = None
        if not raw:
            raise ParseError("Input must be nonempty")
    else:
        local_path = Path(os.path.abspath(path))
        size = local_path.stat().st_size if local_path.is_file() else 0
        if not size:
            raise ParseError("Input must be a nonempty file")
        if size > opts.max_input_bytes:
            raise ParseError("Input exceeds max_input_bytes")
        with local_path.open("rb") as source:
            raw = source.read(size + 1)
        if len(raw) != size:
            raise ParseError("Source changed during extraction; output rejected")
        suffix = local_path.suffix.lower()
    if len(raw) > opts.max_input_bytes:
        raise ParseError("Input exceeds max_input_bytes")
    return raw, suffix, local_path


def _article_tables(report, raw, opts, deadline, *, isolate_overflow=False):
    selected_pages(opts.pages, 1, opts.max_pages)
    try:
        info, tables = read_article(raw, max_span=opts.max_span, max_cells=opts.max_cells)
    except ValueError as exc:
        raise ParseError(str(exc)) from exc
    report["jats"] = info
    report["limitations"].append("JATS document order only. No PDF page or verified bibliographic identity is inferred.")
    issues = []
    first_overflow = None
    total = 0
    for number, (fields, rows, groups) in enumerate(tables, 1):
        table = _table(f"table-{number}", 1, "jats_explicit_spans")
        table.update(fields)
        if rows:
            try:
                total += _expand_explicit_grid(table, rows, groups, opts, deadline, "JATS")
            except _RowspanOverflow as exc:
                # Span checks run before any cell is emitted. Never truncate or invent rows.
                if not isolate_overflow:
                    raise
                first_overflow = first_overflow or str(exc)
                table.update(status="untrusted", failure_reason="jats_rowspan_overflow", overflow=exc.location)
                issues.append({"layer": "jats_rowspan_overflow", "table": table["id"], "error": "Span overflow"})
                report["tables"].append(table)
                continue
            if total > opts.max_cells:
                raise ParseError("Document JATS grid count exceeds max_cells")
            gaps = {i for i, row in enumerate(table["grid"]) if None in row}
            if gaps:
                issues.append({"layer": "jats_gap", "table": table["id"], "error": "Incomplete JATS row"})
                for cell in table["cells"]:
                    if cell["row"] in gaps:
                        cell["status"] = "unresolved"
                        cell.setdefault("review_flags", []).append("check_jats_gap")
            if any("check_jats_content" in c.get("review_flags", ()) for c in table["cells"]):
                issues.append({"layer": "jats_content", "table": table["id"], "error": "Unsupported JATS cell content"})
        else:
            issues.append({"layer": "jats_no_grid", "table": table["id"], "error": "No explicit table in wrapper"})
        report["tables"].append(table)
    if not total and first_overflow:
        raise ParseError(first_overflow)
    report["pages"] = [{"page": 1, "status": "partial" if issues else "extracted_pending_review",
                        "native": {"engine": "jats_table_wrap", "text": info["title"]}, "ocr": None,
                        "errors": issues}]
    if issues:
        report["errors"].append({"page": 1, "errors": issues})


def _compare_article(report, raw, opts, deadline):
    from .table_crosscheck import check_opening, compare_tables

    remaining = opts.max_input_bytes - len(raw)
    cells = sum(len(row) for table in report["tables"] for row in table["grid"])
    xml_opts = Options(max_input_bytes=min(12_000_000, remaining), max_span=opts.max_span,
                       max_cells=opts.max_cells - cells, max_pages=1)
    if xml_opts.max_cells <= 0:
        raise ParseError("Combined PDF/XML grids exceed max_cells")
    xml, _, source = _document_input(opts.compare_jats, xml_opts)
    article = {"pages": [], "tables": [], "errors": [], "limitations": []}
    _article_tables(article, xml, xml_opts, deadline)
    _check(deadline)
    try:
        doi, notes = check_opening(raw, article["jats"])
    except ValueError as exc:
        raise ParseError(str(exc)) from exc
    _check(deadline)
    compare_tables(report, article, doi, hashlib.sha256(xml).hexdigest(), notes)
    with source.open("rb") as stream:
        if stream.read(len(xml) + 1) != xml:
            raise ParseError("Source changed during XML comparison; output rejected")


def parse_document(path: Path | str | DocumentBytes, options: Options | None = None, *,
                   html_review: io.BytesIO | None = None) -> dict:
    """Extract a file or in-memory source. Use parse_bounded for untrusted input."""
    report, _ = _parse_measured(path, options or Options(), html_review)
    return report


def _parse_measured(path: Path | str | DocumentBytes, opts: Options,
                    html_review: io.BytesIO | None) -> tuple[dict, int]:
    """Keep the final UTF-8 count with the exact report used for export."""
    opts.validate()
    if opts.max_seconds < time.get_clock_info("monotonic").resolution:
        raise ParseError("max_seconds is below the platform monotonic clock resolution")
    deadline = time.monotonic() + opts.max_seconds
    raw, suffix, local_path = _document_input(path, opts)
    if opts.compare_jats and suffix != ".pdf":
        raise ParseError("PDF/XML comparison requires a PDF input")
    if opts.table_area and suffix != ".pdf" and suffix not in IMAGE_SUFFIXES:
        raise ParseError("--table-area requires a PDF or image")
    if opts.ocr_check_dpi is not None and suffix != ".pdf":
        raise ParseError("--ocr-check-dpi requires a PDF")
    if opts.ocr_check_side and suffix != ".pdf":
        raise ParseError("--ocr-check-side requires a PDF")
    if opts.ocr_check_layout and suffix != ".pdf" and suffix not in IMAGE_SUFFIXES:
        raise ParseError("--ocr-check-layout requires a PDF or image")
    if opts.ocr_check_deskew and suffix != ".pdf" and suffix not in IMAGE_SUFFIXES:
        raise ParseError("--ocr-check-deskew requires a PDF or image")
    source_hash = hashlib.sha256(raw).hexdigest()
    if opts.source_sha256 and opts.source_sha256.lower() != source_hash:
        raise ParseError("Source changed since selection or does not match --source-sha256")
    check_layout = opts.ocr_check_layout
    if opts.ocr_check_deskew and not (check_layout or opts.ocr_check_dpi or opts.ocr_check_side):
        # A flat page must not get the exact same OCR twice.
        check_layout = "column" if opts.ocr_layout == "auto" else "auto"
    report_options = asdict(opts)
    if report_options.pop("compare_jats") is not None:
        report_options["compare_jats"] = True
    report_options["ocr_check_layout"] = check_layout
    if not opts.ocr_check_deskew:
        report_options.pop("ocr_check_deskew")
    if report_options.pop("tessdata_dir") is not None:
        report_options["custom_tessdata"] = True
    report = {"schema_version": "document-parse/1", "source": {"path": str(local_path) if local_path else None,
              "sha256": source_hash, "bytes": len(raw)}, "options": report_options,
              "status": "extracted_pending_review", "ai_status": "pending",
              "science_approval": "none", "human_review": None,
              "pages": [], "tables": [], "errors": [], "limitations": [
                  "Extraction is not scientific validation; units and values are never normalized",
                  "Missing cells stay null; candidate captions/notes and continuation are not asserted",
                  "PDF reading order and OCR/table recognition require human review"]}
    if opts.table_area:
        report["selection"] = {"page": int(opts.pages), "coordinates": "display_percent_top_left",
                               "bbox": [v / 100 for v in area_edges(opts.table_area)]}
        report["limitations"].append(
            "Only the manually selected region was parsed. Verify the title, units, edges and omitted rows.")
    table_cells = 0
    page_bytes = 0

    def check_page_budget(page_report):
        # Every completed page remains in the report. Stop before decoding the
        # rest of a long document once these pages alone exceed the budget.
        nonlocal page_bytes
        page_bytes += _report_bytes(page_report, opts.max_output_bytes - page_bytes) - 1

    def reserve_cells(tables):
        nonlocal table_cells
        extra = sum(max(len(t["cells"]), sum(len(row) for row in t["grid"])) for t in tables)
        if table_cells + extra > opts.max_cells:
            raise ParseError("Document total cell/grid count exceeds max_cells")
        table_cells += extra

    def add_tables(tables):
        reserve_cells(tables)
        report["tables"].extend(tables)

    def add_ocr_tables(ocr):
        try:
            add_tables(ocr["table_candidates"])
        except ParseError:
            ocr["table_candidates"] = []
            raise

    def check_ocr(page_report, image=None) -> list[dict]:
        if not (opts.ocr_check_dpi or check_layout or opts.ocr_check_side):
            return []
        _check(deadline)
        check_options = replace(opts, dpi=opts.ocr_check_dpi or opts.dpi, ocr_check_dpi=None,
                                ocr_layout=check_layout or opts.ocr_layout,
                                ocr_check_layout=None, ocr_check_region=False, ocr_check_side=None,
                                ocr_check_deskew=False)
        extra = {"deskew": True} if opts.ocr_check_deskew else {}
        primary = page_report["ocr"]
        if image is not None:
            second = _read_raster(image, page_report["page"], check_options, deadline, **extra)
        else:
            hint = page_report.get("ocr_focus")
            if opts.ocr_check_side:
                hint = {"side": opts.ocr_check_side}
            elif not hint and opts.ocr_check_region and not primary["table_candidates"]:
                hint = primary.get("table_detection", {}).get("region_hint")
            if hint:
                extra["region"] = hint
            second = _ocr_pdf(raw, page_report["page"], check_options, deadline, **extra)
        _check(deadline)
        reserve_cells(second["table_candidates"])
        unmatched = []
        split = []
        stats = compare_ocr_grids(primary, second, unmatched_positions=unmatched, split_indices=split)
        if split:
            second["table_detection"]["crossed_grids"] = split
        elif matched := opposite_numeric_rows(primary, second):
            second["table_detection"]["opposite_numeric_rows"] = matched
        page_report["ocr_check"] = {
            **stats, "status": "pending_review",
            **{k: second[k] for k in ("engine", "language", "dpi", "image_size_pixels", "quality",
                                      "raw_tsv", "page_segmentation_mode", "table_detection", "region", "deskew")
               if k in second},
            "raw_matrices": [t["raw_matrix"] for t in second["table_candidates"]],
            "unmatched_positions": unmatched,
        }
        issues = []
        if (stats["different_cells"] or stats["unmatched_cells"] or stats["unmatched_check_cells"]
                or second["quality"] == "noisy_or_empty"):
            issues.append({"layer": "ocr_comparison",
                           "error": "Readings disagree, differ in coverage or have low confidence"})
        issues.extend(_ocr_issues(second, second=True))
        return issues

    if suffix in JATS_SUFFIXES:
        if opts.ocr == "always":
            raise ParseError("JATS XML cannot be used for OCR")
        _article_tables(report, raw, opts, deadline, isolate_overflow=True)
    elif suffix in {".html", ".htm"}:
        selected_pages(opts.pages, 1, opts.max_pages)
        try:
            html = raw.decode("utf-8-sig")
        except UnicodeDecodeError as exc:
            raise ParseError("HTML must be UTF-8; convert a copy explicitly before parsing") from exc
        parser = _TablesHTML(html, opts, deadline)
        parser.feed(html)
        parser.finish()
        text = "".join(parser.page_text)
        if not text.strip() and not parser.tables:
            raise ParseError("HTML contains no extractable text or tables")
        report["pages"] = [{"page": 1, "status": "extracted_pending_review", "native": {
            "engine": "stdlib_html", "text": text, "source_html": html,
            "text_reconstruction": "Decoded HTML text with explicit br/block/table boundaries as newlines; source_html retained"}, "ocr": None}]
        report["tables"] = parser.tables
        del parser  # Drop text fragments before source verification and rendering.
        if opts.ocr != "off":
            report["limitations"].append("OCR applies only to PDF/images; HTML linked images are not fetched")
    elif suffix == ".pdf":
        pdfplumber = _dependency("pdfplumber", "tables")
        keep_chars = not opts.omit_page_characters and (
            not isinstance(path, DocumentBytes) or path.keep_pdf_characters)
        try:
            with pdfplumber.open(io.BytesIO(raw)) as pdf:
                numbers = selected_pages(opts.pages, len(pdf.pages), opts.max_pages)
                report["total_pages"] = len(pdf.pages)
                for number in numbers:
                    _check(deadline)
                    page_report = {"page": number, "status": "extracted_pending_review", "native": None,
                                   "ocr": None, "errors": []}
                    report["pages"].append(page_report)
                    page = None
                    page_tables = []
                    try:
                        source_page = pdf.pages[number - 1]
                        page_report["size_pdf_points"] = [source_page.width, source_page.height]
                        page_report["rotation"] = source_page.rotation
                        visible, exclusions = visible_form_page(source_page)
                        selected = selected_pdf_page(visible, opts.table_area) if opts.table_area else visible
                        if selected is None:
                            raise ParseError("Rotated or cropped PDF. Use OCR to read the selected area.")
                        page = _TablePage(selected)
                        text = page.extract_text() or ""
                        native = {"engine": "pdfplumber", "text": text}
                        if keep_chars:
                            native["characters"] = page.chars
                        native["coordinates"] = "pdf_points_top_left"
                        native["text_reconstruction"] = ("extractor reading order; original characters retained"
                                                         if keep_chars else "extractor reading order; character metadata omitted")
                        if exclusions:
                            native["form_exclusions"] = exclusions
                            native["text_reconstruction"] += "; objects wholly outside PDF Form bounds excluded"
                        page_report["native"] = native
                        settings = {"vertical_strategy": opts.table_strategy,
                                    "horizontal_strategy": opts.table_strategy}
                        text_strategy = opts.table_strategy == "text"
                        joined_edges = ()
                        if text_strategy:
                            found_tables = _pdf_text_candidates(page, settings)
                        else:
                            if hasattr(type(selected), "debug_tablefinder"):
                                finder = page.debug_tablefinder(settings)
                                found_tables, joined_edges = finder.tables, finder.edges
                            else:
                                found_tables = page.find_tables(settings)
                            if not found_tables:
                                found_tables = _pdf_text_candidates(page, {
                                    "vertical_strategy": "text", "horizontal_strategy": "text"})
                                text_strategy = True
                        first_id = len(report["tables"]) + 1
                        page_tables = [_pdf_table(page, found, f"table-{i}", number, opts, text_strategy=text_strategy)
                                       for i, found in enumerate(found_tables, first_id)]
                        if text_strategy:
                            _refine_text_grids(page, page_tables, number, first_id, opts)
                        regions = _recover_captioned_tables(page, page_tables, number, first_id, opts, joined_edges)
                        for table in page_tables:
                            add_tables([table])
                            if table["status"] == "untrusted":
                                page_report["errors"].append({"layer": "table_detection",
                                    "error": "Candidate table geometry was not reliable; no cell values were extracted"})
                        if regions:
                            page_report["table_regions"] = regions
                            page_report["errors"].append({"layer": "table_region",
                                "error": "Captioned area located without a reliable cell grid; check the page"})
                    except AreaError as exc:
                        raise ParseError(str(exc)) from exc
                    except Exception as exc:
                        page_report["errors"].append({"layer": "native", "error": str(exc)})
                    native_chars = len((page_report["native"] or {}).get("text", "").strip())
                    needs_ocr = opts.ocr == "always" or (opts.ocr == "auto" and native_chars < opts.min_native_chars)
                    focus = None
                    if opts.table_area and opts.ocr == "auto":
                        needs_ocr = not any(t.get("cells") for t in page_tables)
                    elif opts.ocr == "auto" and opts.min_native_chars and not needs_ocr and page is not None:
                        try:
                            focus = _captioned_image(page)
                        except Exception as exc:
                            page_report["errors"].append({"layer": "ocr_focus", "error": str(exc)})
                        if focus:
                            page_report["ocr_focus"] = focus
                    if needs_ocr or focus:
                        try:
                            page_report["ocr"] = _ocr_pdf(raw, number, opts, deadline,
                                                          **({"region": focus} if focus else {}))
                            add_ocr_tables(page_report["ocr"])
                            if focus and not page_report["ocr"]["table_candidates"]:
                                page_report["errors"].append({"layer": "ocr_table",
                                    "error": "No grid located in the captioned image; inspect the original page"})
                            page_report["errors"].extend(_ocr_issues(page_report["ocr"]))
                        except Exception as exc:
                            page_report["errors"].append(_ocr_failure(exc))
                        else:
                            try:
                                page_report["errors"].extend(check_ocr(page_report))
                            except Exception as exc:
                                page_report["errors"].append(_ocr_failure(exc, "ocr_check"))
                        if _collect_scan_regions(page_report, page, page_tables) and not any(
                                e["layer"] == "table_region" for e in page_report["errors"]):
                            page_report["errors"].append({"layer": "table_region",
                                "error": "Scanned table located without a reliable grid; check the original"})
                    if native_chars == 0 and not page_report["ocr"]:
                        page_report["errors"].append({"layer": "content", "error": "No text extracted; enable OCR for scanned pages"})
                    if page_report["errors"]:
                        page_report["status"] = "partial"
                        report["errors"].append({"page": number, "errors": page_report["errors"]})
                    if page is not None:
                        page.close()
                        del page
                    if number != numbers[-1]:
                        check_page_budget(page_report)
        except ParseError:
            raise
        except Exception as exc:
            raise ParseError(f"Cannot parse PDF: {exc}") from exc
    elif suffix in IMAGE_SUFFIXES:
        if opts.ocr == "off":
            raise ParseError("Image inputs require --ocr auto or --ocr always")
        image_module = _dependency("PIL.Image", "ocr")
        with image_module.open(io.BytesIO(raw)) as image:
            total = getattr(image, "n_frames", 1)
            report["total_pages"] = total
            numbers = selected_pages(opts.pages, total, opts.max_pages)
            for number in numbers:
                _check(deadline)
                page_report = {"page": number, "native": None, "ocr": None, "status": "pending_review"}
                report["pages"].append(page_report)
                try:
                    image.seek(number - 1)
                    page_report["ocr"] = _read_raster(image, number, opts, deadline)
                    add_ocr_tables(page_report["ocr"])
                    issues = list(_ocr_issues(page_report["ocr"]))
                    try:
                        issues.extend(check_ocr(page_report, image))
                    except Exception as exc:
                        issues.append(_ocr_failure(exc, "ocr_check"))
                    if _collect_scan_regions(page_report):
                        page_report["status"] = "partial"
                        report["errors"].append({"page": number, "layer": "table_region",
                            "error": "Scanned table located without a reliable grid; check the original"})
                    for issue in issues:
                        page_report["status"] = "partial"
                        report["errors"].append({"page": number, **issue})
                except Exception as exc:
                    page_report["status"] = "partial"
                    report["errors"].append({"page": number, **_ocr_failure(exc)})
                if number != numbers[-1]:
                    check_page_budget(page_report)
    else:
        raise ParseError("Supported inputs: PDF, UTF-8 HTML, UTF-8 JATS XML, PNG/JPEG/TIFF/BMP/WebP")
    _check(deadline)
    if sum(len(table["cells"]) for table in report["tables"]) > opts.max_cells:
        raise ParseError("Document total cell count exceeds max_cells")
    if opts.compare_jats:
        _compare_article(report, raw, opts, deadline)
    if local_path is not None:
        with local_path.open("rb") as source:
            if source.read(len(raw) + 1) != raw:
                raise ParseError("Source changed during extraction; output rejected")
    if suffix not in JATS_SUFFIXES:
        _continuations(report["tables"])
    if opts.table_area:
        marked = {edge for page in report["pages"] for name in ("ocr", "ocr_check")
                  for edge in (page.get(name) or {}).get("table_detection", {}).get("selection_edges", ())}
        if marked:
            report["selection"]["possible_cuts"] = sorted(marked)
    for table in report["tables"]:
        table["source_sha256"] = source_hash
        if opts.table_area:
            mark_selected_area(table)
    if report["errors"]:
        report["status"] = "partial"
    json_size = _report_bytes(report, opts.max_output_bytes)
    if html_review is not None:
        from .table_viewer import review_html

        rendered = review_html(report, raw, suffix, opts.max_pixels, opts.max_output_bytes - json_size)
        _check(deadline)
        html_review.write(rendered)
    _check(deadline)
    return report, json_size


def _worker(connection, path: str | DocumentBytes, opts: Options, with_html: bool,
            for_selection: bool = False) -> None:
    global _IN_WORKER
    _IN_WORKER = True
    if os.name != "nt":
        os.setsid()
    try:
        if for_selection:
            raw, suffix, _ = _document_input(path, opts)
            if suffix != ".pdf" and suffix not in IMAGE_SUFFIXES:
                raise ParseError("Preview requires a PDF or image")
            result = render_preview(raw, suffix, int(opts.pages), opts.max_pixels)
        else:
            preview = io.BytesIO() if with_html else None
            report, json_size = _parse_measured(path, opts, preview)
            result = (report, preview.getvalue() if preview is not None else None, json_size)
    except Exception as exc:
        result = str(exc)
    try:
        connection.send((not isinstance(result, str), result))
    except (BrokenPipeError, EOFError, OSError):
        pass  # Parent has already enforced the hard timeout.
    finally:
        connection.close()


def _bounded_result(path, opts: Options, *, with_html: bool = False, for_selection: bool = False):
    """Hard wall-clock bound for native PDF/image adapters, in a spawned worker."""
    opts.validate()
    if isinstance(path, DocumentBytes) and len(path.raw) > opts.max_input_bytes:
        raise ParseError("Input exceeds max_input_bytes")
    context = multiprocessing.get_context("spawn")
    receiver, sender = context.Pipe(duplex=False)
    source = path if isinstance(path, DocumentBytes) else str(path)
    process = context.Process(target=_worker, args=(sender, source, opts, with_html, for_selection))
    process.start()
    sender.close()
    try:
        if not receiver.poll(opts.max_seconds):
            raise ParseError("Document worker exceeded max_seconds (including startup)")
        try:
            okay, result = receiver.recv()
        except EOFError as exc:
            raise ParseError("Document worker exited without a result") from exc
        if not okay:
            raise ParseError(result)
        return result
    finally:
        receiver.close()
        if os.name != "nt" or process.is_alive():
            # Native engines may have descendants. Terminate this worker's exact
            # process tree, not a broad image-name match or unrelated engines.
            _stop_tree(process.pid, process.terminate)
        process.join(timeout=5)
        if process.is_alive():
            process.kill()
            process.join(timeout=5)


def preview_page(path: Path | str | DocumentBytes, number: int) -> PagePreview:
    """Produce one reduced page in memory without running OCR or creating files."""
    if type(number) is not int or number <= 0:
        raise ParseError("Invalid or excessive page range")
    return _bounded_result(path, Options(pages=str(number), max_seconds=30), for_selection=True)


def parse_bounded(path: Path | str | DocumentBytes, options: Options | None = None, *,
                  html_review: io.BytesIO | None = None) -> dict:
    """Extract in a separate process with a hard wall-clock deadline."""
    report, rendered, _ = _bounded_result(path, options or Options(), with_html=html_review is not None)
    if html_review is not None:
        html_review.write(rendered)
    return report


def export_document(source: Path, opts: Options, out_dir: Path, *, review_html: bool = False,
                    review_xlsx: bool = False) -> tuple[dict, dict]:
    """Use the same bounded extraction, output budget and fresh directory for CLI and desktop."""
    out_dir = Path(os.path.abspath(out_dir))
    _fresh_output(out_dir)
    report, preview, json_size = _bounded_result(source, opts, with_html=review_html)
    workbook = None
    if review_xlsx:
        from .document_review import review_workbook

        # Review renderers must leave the measured report unchanged.
        workbook = review_workbook(report)
        visual_size = len(preview) if preview is not None else 0
        if json_size + workbook.getbuffer().nbytes + visual_size > opts.max_output_bytes:
            raise ParseError("Combined JSON and review workbook/HTML exceed max_output_bytes")
    _fresh_output(out_dir)
    out_dir.mkdir(parents=True, exist_ok=False)
    with (out_dir / "document.json").open("x", encoding="utf-8", newline="\n") as output:
        output.writelines(_report_json(report))
    with_cells = sum(bool(table.get("cells")) for table in report["tables"])
    summary = {"output": str(out_dir / "document.json"),
               "status": report["status"], "pages": len(report["pages"]), "tables": len(report["tables"]),
               "tables_with_cells": with_cells, "without_cells": len(report["tables"]) - with_cells}
    areas = sum(len(p.get("table_regions", ())) for p in report["pages"])
    if areas:
        summary["located_only_regions"] = areas
    if check := report.get("xml_comparison"):
        summary["xml_comparison"] = {key: check[key] for key in (
            "native_tables", "matched_tables", "compared_cells", "different", "spacing", "unresolved", "same_text")}
        summary["xml_comparison"]["reference_only_tables"] = len(check["region_references"])
    missing = {code for page in report["errors"] for issue in page.get("errors", [page])
               for code in issue.get("missing_languages", ())}
    if missing:
        summary["missing_ocr_languages"] = sorted(missing)
    if workbook is not None:
        path = out_dir / "table_review.xlsx"
        with workbook, path.open("xb") as output:
            shutil.copyfileobj(workbook, output)
        summary["review_workbook"] = str(path)
    if preview is not None:
        path = out_dir / "table_review.html"
        with path.open("xb") as output:
            output.write(preview)
        summary["review_html"] = str(path)
    return report, summary


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Offline PDF/HTML/JATS XML/image parsing; all evidence remains pending review")
    parser.add_argument("input", type=Path)
    parser.add_argument("--out-dir", required=True, type=Path, help="New output directory; existing paths are rejected")
    parser.add_argument("--compare-jats", metavar="ARTICLE.nxml",
                        help="Compare printed PDF grids with a local JATS article after checking first-page title and DOI")
    parser.add_argument("--review-xlsx", action="store_true",
                        help="Include a filterable table_review.xlsx with original values and review flags")
    parser.add_argument("--review-html", action="store_true",
                        help="Include an offline table_review.html with embedded local table excerpts")
    parser.add_argument("--omit-page-characters", action="store_true",
                        help="Omit PDF page-wide glyph metadata; retain native text and table cell characters")
    parser.add_argument("--ocr", choices=["off", "auto", "always"], default="off",
                        help="auto reads low-text pages and isolated captioned images in searchable PDFs")
    parser.add_argument("--ocr-layout", choices=["auto", "column"], default="auto",
                        help="Tesseract automatic layout (3) or a single column of variable text sizes (4)")
    parser.add_argument("--pages", default="", help="1-based pages/ranges, e.g. 1,3-5")
    parser.add_argument("--table-area", metavar="L,T,R,B",
                        help="Only parse this rectangle on one explicit PDF/image page. Use percentages "
                             "from the displayed top left, e.g. 4,12,48.5,80")
    parser.add_argument("--source-sha256", help="Reject a file whose bytes differ from the expected SHA-256")
    parser.add_argument("--dpi", type=int, default=200)
    parser.add_argument("--ocr-check-dpi", type=int,
                        help="Compare OCR table cells at a second PDF resolution without replacing values")
    parser.add_argument("--ocr-check-layout", choices=["auto", "column"],
                        help="Compare PDF or image cells using the other OCR layout. Only one extra pass.")
    parser.add_argument("--ocr-check-deskew", action="store_true",
                        help="Try a straightened copy on the second pass. Alone, also switch OCR layout.")
    parser.add_argument("--ocr-check-side", choices=["left", "right"],
                        help="Read just the left or right half of a PDF page on the second OCR pass")
    parser.add_argument("--ocr-check-region", action="store_true",
                        help="When OCR misses a single framed numeric table, limit the second reading to it")
    parser.add_argument("--language", default="eng",
                        help="Installed Tesseract models, e.g. chi_sim+eng. Each named model must load.")
    parser.add_argument("--tesseract", default="tesseract")
    parser.add_argument("--tessdata-dir", help="Local folder containing all requested .traineddata files for this run")
    parser.add_argument("--table-strategy", choices=["lines", "text"], default="lines")
    for name, kind in (("ocr_timeout", float), ("max_seconds", float), ("max_input_bytes", int),
                       ("max_output_bytes", int), ("max_pages", int), ("max_cells", int),
                       ("max_span", int), ("max_pixels", int), ("min_native_chars", int),
                       ("min_ocr_confidence", float)):
        parser.add_argument("--" + name.replace("_", "-"), type=kind, default=getattr(Options(), name))
    args = parser.parse_args(argv)
    try:
        opts = Options(**{name: getattr(args, name) for name in Options.__dataclass_fields__})
        report, summary = export_document(args.input, opts, args.out_dir,
                                          review_html=args.review_html, review_xlsx=args.review_xlsx)
        print(json.dumps(summary, ensure_ascii=False))
        return 3 if report["status"] == "partial" else 0
    except (OSError, ParseError) as exc:
        print(f"literature-parse: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
