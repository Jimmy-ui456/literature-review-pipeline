"""Conservative reconstruction of captioned tables from horizontal rules and words.

The OCR path uses the existing image and word boxes alone. The native PDF path
uses original vector lines and words instead, in page coordinates.
"""
from __future__ import annotations

import math
import re
from bisect import bisect_right
from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass
from statistics import median
from typing import Any

from .ocr_layout import (_CAPTION, _UNIT_SUFFIX, Span, _midpoint, _visual_lines, is_numeric_cell,
                         rotated_box, supported_caption)
from .ocr_skew import TiltedLayout, original_span, projected_words
from .pdf_regions import caption_label, same_table_area

_DARK = re.compile(rb"[\x00-\xae]+")
_MAX_COLUMNS = 32
_INK = [255] * 156 + [0] * 100


def _ink_extent(image, x, y, r, z, h):
    """Find separated marks, rejecting rules, crosses and solid shading."""
    dark = image.crop((x, y, r, z)).convert("L").point(_INK)
    xs, ys = dark.getprojection()
    occupied = sum(xs)
    if occupied < .85 * h or sum(ys) < .5 * h:
        return None
    left, _, right, _ = dark.getbbox()
    if occupied == right - left:
        return None
    density = dark.histogram()[255] / (occupied * (z - y))
    return (x + left, x + right) if .08 < density < .64 else None


def _aligned_edge(hits, bands, h):
    # The outer margins can also contain prose. Require repeated alignment
    # under a left, centre or right anchor across most of the data rows.
    data = [extent for i, extent in hits if i]
    needed = max(3, math.ceil(.75 * (len(bands) - 1)))
    if len(data) < needed:
        return False
    for anchors in ([a for a, b in data], [b for a, b in data], [(a + b) / 2 for a, b in data]):
        mid = median(anchors)
        if sum(abs(p - mid) <= .7 * h for p in anchors) >= needed:
            return True
    return False


def _unit_marks(image, rows, col, h):
    """Use the printed spacing of an explicit, one-letter unit in this column."""
    heading = rows[0][col]
    if not heading or not (unit := re.search(r"\(([A-Za-z%µμ])\)$", heading.text)):
        return
    offsets, widths = [], []
    for row in rows[1:]:
        cell = row[col]
        if (not cell or len(cell.words) < 2 or cell.words[-1]["raw_text"] != unit[1]
                or not is_numeric_cell(cell.text)):
            continue
        left, _, right, _ = cell.words[-1]["bbox_pixels"]
        space = left - cell.words[-2]["bbox_pixels"][2]
        if .25 * h <= space <= 1.5 * h and .3 * h <= right - left <= 1.5 * h:
            offsets.append(space)
            widths.append(right - left)
    if not offsets:
        return
    offset, width = median(offsets), median(widths)
    for i, row in enumerate(rows[1:], 1):
        cell = row[col]
        if not cell or not re.fullmatch(r"[−+-]?\d+[.,]\d+", cell.text):
            continue
        _, top, end, bottom = cell.bounds
        start = round(end + max(.1 * h, offset - .4 * h))
        stop = round(end + offset + width + .45 * h)
        neighbour = next((s for s in row[col + 1:] if s), None)
        if (not .6 * h <= bottom - top <= 1.5 * h or stop > image.width
                or (neighbour and neighbour.bounds[0] <= stop)):
            continue
        with image.crop((start, top, stop, bottom)) as cut, cut.convert("L") as gray, gray.point(_INK) as ink:
            if not (box := ink.getbbox()):
                continue
            a, b, c, d = box
            if (not 0 < a < c < ink.width or abs(start + a - end - offset) > .3 * h
                    or not .65 * width <= c - a <= 1.35 * width or d - b < .55 * h
                    or not .1 < ink.histogram()[255] / ((c - a) * (d - b)) < .64):
                continue
        yield i, start + a - end, [start + a, top + b, start + c, top + d]


def _reading_tails(image, rows, h, covered):
    """Look just after individual readings, including beneath long headings."""
    if any(len(row) != len(rows[0]) for row in rows):
        return
    for col in range(1, len(rows[0])):
        if col + 1 in covered:
            continue
        hits = list(_unit_marks(image, rows, col, h))
        unit_rows = {i for i, _, _ in hits}
        for i, row in enumerate(rows[1:], 1):
            if col + 1 == len(row) or i in unit_rows:
                continue
            cell, neighbour = row[col:col + 2]
            if not cell or not neighbour or not is_numeric_cell(cell.text):
                continue
            _, y, end, z = cell.bounds
            if not .6 * h <= z - y <= 1.5 * h:
                continue
            start = round(end + .25 * h)
            stop = round(min(end + 6.5 * h, neighbour.bounds[0] - .6 * h))
            if stop - start < 2.5 * h:
                continue
            extent = _ink_extent(image, start, round(y), stop, round(z), h)
            if not extent:
                continue
            left, right = extent
            if (left - end <= 2 * h and right - left >= 1.5 * h
                    and start < left and right < stop):
                hits.append((i, left - end, [left, round(y), right, round(z)]))
        if len(hits) < 3:
            continue
        offset = median(distance for _, distance, _ in hits)
        repeated = [(i, box) for i, distance, box in hits if abs(distance - offset) <= .5 * h]
        if len(repeated) >= 3:
            for i, box in repeated:
                yield {"before_column": col + 1, "support_rows": [i], "after_reading": True,
                       "bbox": box, "coordinates": "image_pixels_top_left"}


def _row_gaps(image, rows, centres, h):
    """Check for a line of print inside an unusually large gap between readings."""
    if len(rows) < 5 or len(rows[0]) < 3:
        return
    steps = [b - a for a, b in zip(centres[1:], centres[2:])]
    pitch = median(steps)
    if not 1.2 * h <= pitch <= 5 * h:
        return
    for index, step in enumerate(steps, 2):
        if not 1.65 * pitch <= step <= 2.4 * pitch:
            continue
        hits = []
        for col, (above, below) in enumerate(zip(rows[index - 1], rows[index])):
            if not above or not below:
                continue
            if col and not (is_numeric_cell(above.text) and is_numeric_cell(below.text)):
                continue
            # Use each column's own vertical midpoint so a slanted row
            # does not turn the neighboring readings into missing ink.
            a, b, c, d = above.bounds
            x, y, r, z = below.bounds
            if abs((y + z - b - d) / 2 - step) > .55 * h or y - d < 1.5 * h:
                continue
            left, right = max(0, round(min(a, x) - .3 * h)), min(image.width, round(max(c, r) + .3 * h))
            if right - left > 10 * h:
                continue
            mid = (y + d) / 2
            top, bottom = round(mid - .65 * h), round(mid + .65 * h)
            if _ink_extent(image, left, top, right, bottom, h):
                hits.append((col, left, top, right, bottom))
        if len(hits) >= 3 and 2 * len(hits) >= len(rows[0]):
            yield {"before_row": index, "support_columns": [item[0] for item in hits],
                   "bbox": [fn(item[i] for item in hits) for i, fn in enumerate((min, min, max, max), 1)],
                   "coordinates": "image_pixels_top_left"}


def unassigned_gaps(image: Any, rows: list[list[Span | None]], *, page_words=(), row_gaps=None) -> list[dict]:
    """Flag recurring print in column gaps or beyond the two outer columns."""
    if (image is None or image.mode not in ("1", "L", "RGB", "CMYK")
            or not 3 <= len(rows) <= 256 or not 2 <= len(rows[0]) <= _MAX_COLUMNS):
        return []
    boxes = [[s.bounds for s in row if s is not None] for row in rows]
    if (not all(boxes)
            or any(not (0 <= x < r <= image.width and 0 <= y < b <= image.height)
                   for row in boxes for x, y, r, b in row)):
        return []
    heights = [w["bbox_pixels"][3] - w["bbox_pixels"][1] for row in rows for s in row if s for w in s.words]
    h = median(heights)
    if not 6 <= h <= 256:
        return []
    centres = [median((b[1] + b[3]) / 2 for b in row) for row in boxes]
    bands = [(max(0, round(y - .5 * h)), min(image.height, round(y + .5 * h))) for y in centres]
    # Inspect disjoint strips only, bounding the total area by that of the image.
    if any(b > u for (_, b), (u, _) in zip(bands, bands[1:])):
        return []
    if row_gaps is not None:
        row_gaps.extend(_row_gaps(image, rows, centres, h))
    columns = [[s.bounds for s in col if s] for col in zip(*rows)]
    regions = []
    strips = [(index, round(max(t[2] for t in left) + .6 * h),
               round(min(t[0] for t in right) - .6 * h), None)
              for index, (left, right) in enumerate(zip(columns, columns[1:]), 1) if left and right]
    if len(rows) >= 4:
        first = min(t[0] for row in boxes for t in row)
        last = max(t[2] for row in boxes for t in row)
        strips.extend([(0, max(0, round(first - 26 * h)), round(first - .6 * h), "left"),
                       (len(columns), round(last + .6 * h), min(image.width, round(last + 26 * h)), "right")])
    for index, x, r, edge in strips:
        if r - x < 2.5 * h:
            continue
        hits = [(i, extent) for i, (y, z) in enumerate(bands)
                if (extent := _ink_extent(image, x, y, r, z, h))]
        if len(hits) < 3 or 2 * len(hits) < len(rows):
            continue
        start = min(a for _, (a, b) in hits)
        end = max(b for _, (a, b) in hits)
        if edge:
            if not _aligned_edge(hits, bands, h):
                continue
            # Ignore a neighbouring block that the OCR already accounted for.
            if any(a < end and b > start and y < bands[-1][1] and z > bands[0][0]
                   for a, y, b, z in (w["bbox_pixels"] for w in page_words)):
                continue
        pad = round(.6 * h)
        top = max(0, min(b[1] for b in boxes[0]) - pad)
        bottom = min(image.height, max(b[3] for b in boxes[-1]) + pad)
        region = {"before_column": index, "support_rows": [i for i, _ in hits],
                  "bbox": [max(x, start - pad), top, min(r, end + pad), bottom],
                  "coordinates": "image_pixels_top_left"}
        if edge:
            region["edge"] = edge
        regions.append(region)
    regions.extend(_reading_tails(image, rows, h, {r["before_column"] for r in regions}))
    return regions


@dataclass
class RuledGrid:
    bounds: tuple[float, float, float, float]
    rows: list[list[Span]]
    divider: float
    cuts: list[float]
    unassigned_header: list[dict]
    caption: Span | None = None
    rotation_ccw: float | None = None
    uncertain_readings: tuple[tuple[int, int], ...] = ()


def _bands(image: Any, height: float, *,
           across: tuple[float, float] | None = None) -> list[tuple[int, list[tuple[int, int]]]]:
    """Group adjacent dark scanlines into thin strokes, excluding shaded panels."""
    minimum = max(8, int(1.7 * height))
    width = image.width
    pixels = memoryview(image.convert("L").tobytes())
    bands = []
    start = -1
    best = []
    for y in range(image.height + 1):
        runs = []
        for match in _DARK.finditer(pixels[y * width:(y + 1) * width]):
            if match.end() - match.start() >= minimum:
                runs.append(match.span())
                if len(runs) > 2 * _MAX_COLUMNS:
                    return []
        if runs:
            if start < 0:
                start = y
            # The first dark scanline may cover only one side of a slanted
            # rule. A full crossing on any scanline counts, but two separate
            # half-strokes must never be joined across a white gutter.
            if across is not None:
                if any(a < across[0] and b > across[1] for a, b in runs):
                    best = runs
            # Antialiasing can break the top and bottom edges into many
            # short pieces. Prefer the most ink on one complete scanline.
            elif sum(b - a for a, b in runs) > sum(b - a for a, b in best):
                best = runs
        elif start >= 0:
            if best and y - start <= max(2, height / 2):
                bands.append(((start + y - 1) // 2, best))
                if len(bands) > 256:
                    return []
            start = -1
            best = []
    return bands


def split_frames(image: Any, boxes, height: float) -> list[int]:
    """Find grids bracketed by rules across the cut in a half-page reading.

    A left/right crop keeps the page's vertical coordinates. Inspect just a
    narrow strip of the original raster on both sides of the cut.
    """
    mid = round(image.width / 2)
    radius = max(12, round(1.8 * height))
    if height <= 0 or radius > min(mid, image.width - mid):
        return []
    with image.crop((mid - radius, 0, mid + radius, image.height)) as strip:
        lines = [y for y, _ in _bands(strip, height, across=(radius - height, radius + height))]
    if len(lines) < 2:
        return []
    split = []
    for index, box in enumerate(boxes):
        if not box:
            continue
        _, top, _, bottom = box
        if (bottom - top > height
                and any(top - 4 * height <= y <= top + height / 2 for y in lines)
                and any(bottom - height / 2 <= y <= bottom + 4 * height for y in lines)):
            split.append(index)
    return split


def header_divider(bands, left, top, right, height):
    """Take the first matching horizontal divider, full-width or segmented."""
    tolerance = .55 * height
    for y, runs in bands:
        if not top + height <= y <= top + 9 * height:
            continue
        parts = [(a, b) for a, b in runs if left - tolerance <= a and b <= right + tolerance]
        if not parts:
            continue
        if len(parts) == 1:
            if abs(parts[0][0] - left) <= tolerance and abs(parts[0][1] - right) <= tolerance:
                return y, []
        elif (3 <= len(parts) <= _MAX_COLUMNS and parts[0][0] - left <= 3 * height
              and right - parts[-1][1] <= 3 * height
              and all(b[0] - a[1] >= .35 * height for a, b in zip(parts, parts[1:]))):
            return y, [(a[1] + b[0]) / 2 for a, b in zip(parts, parts[1:])]
    return None


def _assign(words: list[dict], cuts: list[float], height: float, *,
            unassigned: list[dict] | None = None) -> list[list[dict]] | None:
    cells = [[] for _ in range(len(cuts) + 1)]
    for w in words:
        left, _, right, _ = w["bbox_pixels"]
        index = bisect_right(cuts, (left + right) / 2)
        # Never split a word at an estimated boundary.
        first = bisect_right(cuts, left + .15 * height)
        last = bisect_right(cuts, right - .15 * height)
        if first < last:
            if unassigned is None or first + 1 != last:
                return None
            unassigned.append({"columns": [first, last], "word": w})
            continue
        cells[index].append(w)
    return cells


def _merge_lines(lines: list[list[dict]]) -> Span:
    span = Span.from_words([w for line in lines for w in line])
    span.text = "\n".join(" ".join(w["raw_text"] for w in line) for line in lines)
    return span


def _supported_readings(grid: list[list[Span]], titles: list[Span], height: float,
                        uncertain: list[tuple[int, int]], unassigned: list[dict]) -> bool:
    """Require independent numeric support in a complete, separately ruled grid."""
    multiple = len(uncertain) > 1
    if multiple:
        width = len(titles) - 1  # Exclude the row label.
        if (unassigned or len(grid) < 4 or width < 4 or 6 * len(uncertain) > len(grid) * width
                or any(width - n < 3 for n in Counter(r for r, _ in uncertain).values())):
            return False
    for index, column in uncertain:
        if multiple and not _UNIT_SUFFIX.search(titles[column].text):
            return False
        cell = grid[index - 1][column]
        # Unclear cells cannot support one another. Two intact readings in
        # a four-row column suffice only with unit and row evidence above.
        peers = [row[column] for i, row in enumerate(grid, 1) if (i, column) not in uncertain]
        required = 2 if multiple and len(grid) == 4 else 3
        if sum(any(abs(a - b) <= height for a, b in zip(cell.anchors, peer.anchors))
               for peer in peers) < required:
            return False
    return True


def group_ruled_words(words: list[dict], height: float, frame: tuple[float, float, float, float],
                      divider: float, cuts: list[float], *, native: bool = False) -> RuledGrid | None:
    """Group complete rows without altering the original word or character evidence."""
    left, top, right, bottom = frame
    local = [w for w in words if top < _midpoint(w) < bottom
             and left <= (w["bbox_pixels"][0] + w["bbox_pixels"][2]) / 2 < right]
    pad = .5 if native else .35 * height
    for w in local:
        a, y, b, z = w["bbox_pixels"]
        if (a < left - pad or b > right + pad or y < top - pad or z > bottom + pad
                or y + pad < divider < z - pad):
            return None
    head = [w for w in local if _midpoint(w) < divider]
    body = [w for w in local if _midpoint(w) >= divider]
    if not head or not body:
        return None
    segmented = bool(cuts)
    headers = list(_visual_lines(head, height, 1.5 * height))
    if not segmented:
        # A continuous divider cannot resolve a multiline header. Require
        # repeated column starts in the body as independent confirmation.
        if len(headers) != 1 or not 3 <= len(headers[0][1]) <= _MAX_COLUMNS:
            return None
        cuts = [s.bounds[0] - .7 * height for s in headers[0][1][1:]]
    header = [[] for _ in range(len(cuts) + 1)]
    unassigned = []
    for line, (_, spans) in enumerate(headers):
        # A second-line OCR fragment may span two units. Preserve it once,
        # separately, only if both primary column titles can still be read.
        row = _assign([w for s in spans for w in s.words], cuts, height,
                      unassigned=unassigned if line and segmented and not native else None)
        if not row:
            return None
        for col, records in zip(header, row):
            if not line and not records:
                return None
            if records:
                col.append(records)
    if not all(header):
        return None
    titles = [_merge_lines(cell) for cell in header]
    if any(is_numeric_cell(s.text) for s in titles):
        return None
    rows = []
    uncertain = []
    previous = divider
    for y, spans in _visual_lines(body, height, 1.5 * height):
        if y - previous > 4 * height:
            return None
        previous = y
        row = _assign([w for s in spans for w in s.words], cuts, height)
        if not row:
            return None
        if all(row):
            if segmented:
                for column, records in enumerate(row[1:], 1):
                    text = Span.from_words(records).text
                    if is_numeric_cell(text):
                        continue
                    # Keep the exact tokens only in occupied OCR slots.
                    # Check support against the complete body below.
                    if (native or len(uncertain) >= 3 or len(row) < 3 or len(records) > 2
                            or len(text) > 14 or len(text.split()) > 2):
                        return None
                    uncertain.append((len(rows) + 1, column))
            elif any(abs(c[0]["bbox_pixels"][0] - t.bounds[0]) > .65 * height
                     for c, t in zip(row, titles)):
                return None
            rows.append([[c] for c in row])
            continue
        if not rows:
            return None
        # Only unambiguous continuations. A sparse data row must not be
        # coalesced with the previous measurement to make it look complete.
        if segmented:
            if not row[0] or any(row[1:]):
                return None
            label = _merge_lines(rows[-1][0]).text
            if not row[0][0]["raw_text"].startswith("(") and label.count("(") <= label.count(")"):
                return None
        else:
            if row[0] and not .5 * height <= row[0][0]["bbox_pixels"][0] - titles[0].bounds[0] <= 2 * height:
                return None
            if any(is_numeric_cell(Span.from_words(c).text) for c in row if c):
                return None
        for col, records in zip(rows[-1], row):
            if records:
                if len(col) >= 5:
                    return None
                col.append(records)
    # Measure the empty margin from the final glyph edge, not its center.
    if len(rows) < 3 or bottom - max(w["bbox_pixels"][3] for w in body) > 4 * height:
        return None
    grid = [[_merge_lines(c) for c in row] for row in rows]
    if uncertain and not _supported_readings(grid, titles, height, uncertain, unassigned):
        return None
    if segmented and any(s.text.count("(") != s.text.count(")") for s, *_ in grid):
        return None
    if not segmented and len({r[0].text for r in grid}) < 2:
        return None
    return RuledGrid(frame, [titles, *grid], divider, cuts, unassigned, uncertain_readings=tuple(uncertain))


def _numeric_support(words: list[dict], frame, mid, h, cuts=()) -> bool:
    left, _, right, bottom = frame
    numbers = [w for w in words if left <= w["bbox_pixels"][0] < right and mid < _midpoint(w) < bottom
               and is_numeric_cell(w["raw_text"])]
    rows = _visual_lines(numbers, h, .8 * h)
    if not cuts:
        return sum(len(spans) >= 2 for _, spans in rows) >= 3
    # Exclude the label column. Two pieces of one reading must not count
    # as independent numeric columns, nor a row number and a page number.
    count = 0
    for _, spans in rows:
        columns = {bisect_right(cuts, (s.bounds[0] + s.bounds[2]) / 2) for s in spans}
        count += len(columns - {0}) >= 2
        if count >= 3:
            return True
    return False


def _stroke_samples(pixels, box, height, page_height):
    """Look for thin ink, not the angle of the OCR bounding box."""
    left, top, right, bottom = box
    points = []
    for i in range(40):
        x = left + int((i + .5) * (right - left) / 40)
        ys = [y for y in range(max(0, top - 2), min(page_height, bottom + 2)) if pixels[x, y] < 180]
        if ys and ys[-1] - ys[0] <= .55 * height:
            points.append((x, (ys[0] + ys[-1]) / 2))
    return points


def _common_slope(samples, height):
    fits = []
    for points in samples:
        if len(points) < 23:
            continue
        cx = sum(x for x, _ in points) / len(points)
        cy = sum(y for _, y in points) / len(points)
        xx = sum((x - cx) ** 2 for x, _ in points)
        if xx == 0:
            continue
        slope = sum((x - cx) * (y - cy) for x, y in points) / xx
        if abs(slope) <= .04 and all(abs(y - cy - (x - cx) * slope) <= max(1.1, .08 * height)
                                    for x, y in points):
            fits.append((slope, cx, cy))
    if len(fits) < 2:
        return None
    guess = median(s for s, _, _ in fits)
    agreed = [(s, y - guess * x) for s, x, y in fits if abs(s - guess) <= .0017]
    if len(agreed) < 2:
        return None
    # Duplicated OCR boxes on a single rule are not independent support.
    levels = [y for _, y in agreed]
    if max(levels) - min(levels) < height:
        return None
    return median(s for s, _ in agreed)


def _trace_stroke(pixels, image, box, points, height, slope):
    left, top, right, bottom = box
    cx = (left + right) / 2
    offsets = [y - (x - cx) * slope for x, y in points]
    cy = median(offsets) if offsets else (top + bottom) / 2
    if abs(cy - (top + bottom) / 2) > .45 * height:
        return None
    radius = min(5, max(1, round(.1 * height)))
    pad = round(1.25 * height)
    runs = []
    first = last = None
    for x in range(max(0, left - pad), min(image.width, right + pad)):
        mid = round(cy + (x - cx) * slope)
        if not any(pixels[x, y] < 180 for y in range(max(0, mid - radius), min(image.height, mid + radius + 1))):
            continue
        if last is None or x - last > max(2, .14 * height):
            if last is not None and last + 1 - first >= 1.55 * height:
                runs.append((first, last + 1))
            first = x
        last = x
    if last is not None and last + 1 - first >= 1.55 * height:
        runs.append((first, last + 1))
    if len(runs) > _MAX_COLUMNS or sum(b - a for a, b in runs) < .62 * (right - left):
        return None
    return cx, cy, runs


def _project_layout(image, words, boxes, height):
    """Rotate centers for layout only. Do not resample the scan or re-run OCR."""
    if not (3 <= len(boxes) <= 128 and height <= 128) or sum(b[2] - b[0] for b in boxes) > 100_000:
        return None
    gray = image if image.mode == "L" else image.convert("L")
    pixels = gray.load()
    samples = [_stroke_samples(pixels, box, height, image.height) for box in boxes]
    slope = _common_slope(samples, height)
    if slope is None:
        return None
    angle = math.atan(slope)
    sn, cs = math.sin(angle), math.cos(angle)
    ox, oy = image.width / 2, image.height / 2

    def project(x, y):
        return ox + (x - ox) * cs + (y - oy) * sn, oy + (y - oy) * cs - (x - ox) * sn

    bands = []
    for box, points in zip(boxes, samples):
        stroke = _trace_stroke(pixels, image, box, points, height, slope)
        if stroke:
            cx, cy, runs = stroke
            x, y = project(cx, cy)
            bands.append((y, [(x + (a - cx) / cs, x + (b - cx) / cs) for a, b in runs]))
    if len(bands) < 3:
        return None
    layout = list(projected_words(words, (ox, oy), sn, cs))
    return math.degrees(angle), sorted(bands), layout


def _caption_reaches(caption, words, top, h):
    """A distant rule needs a continuous caption in the same column."""
    x, _, end, last = caption.bounds
    if top - last <= 4 * h:
        return True
    nearby = [w for w in words if last < _midpoint(w) < top
              and x - h <= w["bbox_pixels"][0] < end + h]
    for _, parts in _visual_lines(nearby, h, 2 * h):
        a, b, _, d = parts[0].bounds
        if abs(a - x) > h or b - last > 2 * h:
            return False
        last = d
    return top - last <= 3 * h


def _has_scan_rows(local, h, top, mid, bottom):
    """Look for a header and a reading, or repeatedly aligned descriptive rows."""
    headers = []
    aligned = 0
    complete = False
    numeric = False
    last = top
    for baseline, cells in _visual_lines(local, h, 1.1 * h):
        # A distant page footer with matching endpoints is not a bottom rule.
        if min(c.bounds[1] for c in cells) - last > 6 * h:
            return False
        last = max(c.bounds[3] for c in cells)
        if not 2 <= len(cells) <= _MAX_COLUMNS:
            continue
        if baseline < mid:
            if len(cells) >= 3 and any(ch.isalpha() for s in cells for ch in s.text):
                headers.extend(cells)
        elif headers:
            if len(cells) >= 3 and any(is_numeric_cell(c.text) for c in cells[1:]):
                numeric = True
            if not any(ch.isdigit() for s in cells for ch in s.text):
                continue
            matches = sum(any(abs(c.bounds[0] - title.bounds[0]) <= h for title in headers)
                          for c in cells)
            if matches >= 2:
                aligned += 1
                complete |= len(cells) >= 3
    return bottom - last <= 5 * h and (numeric or (aligned >= 2 and complete))


def _scan_regions(words, rules, captions, h, page_height):
    """Find unresolved three-rule areas, never assign cells or infer readings."""
    seen = []
    for caption in captions:
        label = caption_label(caption.text)
        if not label:
            continue
        x, _, end, y = caption.bounds
        for top, left, right in rules:
            # The title can start at a page margin above a narrower, centred table.
            if not (0 < top - y <= 18 * h and x < right and end >= left - 4 * h):
                continue
            stop = min((s.bounds[1] for s in captions if top < s.bounds[1] and s.bounds[0] < right
                        and (s.bounds[2] >= left - 2 * h or abs(s.bounds[0] - x) <= h)),
                       default=page_height)
            bars = [t for t, a, b in rules if top + h <= t < stop
                    and max(abs(a - left), abs(b - right)) <= .55 * h]
            if len(bars) < 2 or bars[0] > top + 9 * h or bars[-1] - bars[0] < 2 * h:
                continue
            if not _caption_reaches(caption, words, top, h):
                continue
            mid, bottom = bars[0], bars[-1]
            box = [left, top, right, bottom]
            if any(same_table_area(box, prior) for prior in seen):
                break
            local = [w for w in words if top < _midpoint(w) < bottom
                     and left <= (w["bbox_pixels"][0] + w["bbox_pixels"][2]) / 2 < right]
            if _has_scan_rows(local, h, top, mid, bottom):
                seen.append(box)
                yield {"label": label, "bbox": box, "status": "located_only",
                       "coordinates": "image_pixels_top_left", "method": "ocr_caption_and_horizontal_rules"}
            break


def ruled_candidates(image: Any, words: list[dict], rejected: Counter, *,
                     hint: dict | None = None, regions: list | None = None,
                     tilt: TiltedLayout | None = None) -> Iterator[RuledGrid]:
    """Try only pages with an OCR caption. Match strokes locally in each column."""
    all_words = words
    words = [w for w in words if w["raw_text"].strip()]
    if (not words or len(words) > 12_000 or max(image.width, image.height) > 40_000
            or not any(w["raw_text"].casefold().startswith(("tab", "表")) for w in words)):
        return
    h = median(w["bbox_pixels"][3] - w["bbox_pixels"][1] for w in words)
    if h < 2 or image.width < 12 * h:
        return
    captions = _captions(words, h)
    if not 1 <= len(captions) <= 12:
        return
    found = False
    for grid in _frames(image, words, rejected, h, captions, _bands(image, h), hint, regions):
        found = True
        yield grid
    if found:
        return
    # Some TSV exports use whitespace words for long, slightly tilted rules.
    # They only bound a pixel search. The entire frame must still pass validation.
    boxes = set()
    for word in all_words:
        if not word["raw_text"].strip():
            x, y, r, b = word["bbox_pixels"]
            if (0 <= x < r <= image.width and 0 <= y < b <= image.height
                    and r - x >= 12 * h and b - y <= min(3 * h, (r - x) / 9)):
                boxes.add((x, y, r, b))
                if len(boxes) > 128:
                    return
    projection = _project_layout(image, words, sorted(boxes), h)
    if projection:
        for grid in _projected_frames(image, rejected, h, regions, *projection):
            found = True
            yield grid
    if (found or not tilt or not tilt.can_recover or tilt.rows or image.width * image.height > 6_000_000
            or (projection and abs(projection[0] - tilt.angle) > .2)):
        return
    # Tesseract may omit the whitespace boxes altogether or give a
    # separate box for each segment. Recover only the horizontal strokes
    # on a bounded copy. Text, positions and confidence stay on the scan.
    from PIL import Image

    gray = image if image.mode == "L" else image.convert("L")
    with gray.rotate(tilt.angle, resample=Image.Resampling.BILINEAR, fillcolor=255) as raster:
        bands = _bands(raster, h)
    if boxes and not projection and not _matching_levels(image, boxes, bands, tilt.angle, h):
        return
    yield from _projected_frames(image, rejected, h, regions, tilt.angle, bands, tilt.words)


def _matching_levels(image, boxes, bands, degrees, h):
    """Confirm sparse stroke samples on two distinct lines, ignoring repeated TSV boxes."""
    angle = math.radians(degrees)
    sn, cs = math.sin(angle), math.cos(angle)
    cx, cy = image.width / 2, image.height / 2
    strokes = [(y, a, b) for y, runs in bands for a, b in runs if b - a >= 12 * h]
    levels = []
    for left, top, right, bottom in boxes:
        u, v = (left + right) / 2 - cx, (top + bottom) / 2 - cy
        x, y = cx + u * cs + v * sn, cy + v * cs - u * sn
        if any(a <= x < end and abs(mid - y) <= .5 * h for mid, a, end in strokes):
            levels.append(y)
    return len(levels) >= 2 and max(levels) - min(levels) >= h


def _projected_frames(image, rejected, h, regions, angle, bands, layout):
    captions = _captions(layout, h)
    if not 1 <= len(captions) <= 12:
        return
    tilted = [] if regions is not None else None
    for grid in _frames(image, layout, rejected, h, captions, bands, None, tilted):
        grid.rotation_ccw = angle
        grid.rows = [[original_span(cell) for cell in row] for row in grid.rows]
        grid.caption = original_span(grid.caption)
        for entry in grid.unassigned_header:
            entry["word"] = entry["word"]["_original"]
        yield grid
    for area in tilted or ():
        box = rotated_box(area["bbox"], -angle, image.size, image.size)
        if not any(same_table_area(box, prior["bbox"]) for prior in regions):
            regions.append({**area, "bbox": box})


def unresolved_header(rows, regions) -> bool:
    """Do not publish guessed row numbers in an independently located frame."""
    if not regions or len(rows) < 5 or len(rows[0]) < 3:
        return False
    # Several unlabeled title continuations ahead of a numeric block.
    if any(row[0] or any(s and is_numeric_cell(s.text) for s in row) for row in rows[1:3]):
        return False
    if sum(bool(row[0]) and any(c and is_numeric_cell(c.text) for c in row[1:]) for row in rows[3:]) < 2:
        return False
    boxes = [s.bounds for row in rows for s in row if s]
    return any(all(left <= (x + r) / 2 < right and top < (y + b) / 2 < bottom for x, y, r, b in boxes)
               for left, top, right, bottom in (area["bbox"] for area in regions))


def _captions(words, h):
    # A line in the neighbouring column can split "Table" and its number
    # across two visual rows. Only recover a complete, isolated OCR label.
    captions = []
    split = {}
    for _, spans in _visual_lines(words, h, 2 * h):
        for span in spans:
            if supported_caption(span.text):
                captions.append(span)
            elif len(span.words) == 1 and span.text.casefold() in ("table", "tab.", "tab", "表"):
                word = span.words[0]
                if line := word.get("_original", word).get("line"):
                    split[tuple(line)] = []
    if not split:
        return captions
    for word in words:
        line = word.get("_original", word).get("line")
        if line and (parts := split.get(tuple(line))) is not None:
            parts.append(word)
    for parts in split.values():
        if len(parts) != 2:
            continue
        left, right = sorted(parts, key=lambda w: w["bbox_pixels"][0])
        gap = right["bbox_pixels"][0] - left["bbox_pixels"][2]
        if not -.1 * h <= gap <= 1.25 * h or abs(_midpoint(left) - _midpoint(right)) > .4 * h:
            continue
        label = Span.from_words([left, right])
        if _CAPTION.fullmatch(label.text):
            captions.append(label)
    return sorted(captions, key=lambda s: (s.bounds[1], s.bounds[0]))


def _frames(image, words, rejected, h, captions, bands, hint, regions=None) -> Iterator[RuledGrid]:
    rules = [(y, a, b) for y, runs in bands for a, b in runs if b - a >= 12 * h]
    if not 2 <= len(rules) <= 256:
        return
    if regions is not None and len(rules) >= 3:
        regions.extend(_scan_regions(words, rules, captions, h, image.height))
    for caption in captions:
        x, _, end, y = caption.bounds
        tops = [(a, t, b) for t, a, b in rules if 0 < t - y < 9 * h
                and a - .55 * h <= x < b and end < b + h and x - a <= (b - a) * .35]
        if not tops:
            continue
        left, top, right = tops[0]
        divider = header_divider(bands, left, top, right, h)
        if not divider:
            continue
        mid, cuts = divider
        # Prevent joining adjacent tables. Intermediate full-width row
        # separators are allowed, but require a complete consistent body.
        stop = min((c.bounds[1] for c in captions if left <= c.bounds[0] < right and c.bounds[1] > top),
                   default=image.height)
        bottoms = [t for t, a, b in rules if mid + 3 * h <= t < stop
                   and max(abs(a - left), abs(b - right)) < .55 * h]
        if not bottoms:
            continue
        # Do not retry with an internal separator if the final row is incomplete.
        frame = (left, top, right, bottoms[-1])
        grid = group_ruled_words(words, h, frame, mid, cuts)
        if grid:
            grid.caption = caption
            yield grid
        else:
            rejected["frame_unresolved"] += 1
            # A segmented divider has no full-width stroke for _scan_regions.
            # Keep the original area when there is enough evidence to locate
            # the table, even if missing or damaged readings prevent a grid.
            if (regions is not None and cuts and (label := caption_label(caption.text))
                    and not any(same_table_area(frame, prior["bbox"]) for prior in regions)
                    and _caption_reaches(caption, words, top, h)
                    and _numeric_support(words, frame, mid, h, cuts)):
                local = [w for w in words if top < _midpoint(w) < frame[3]
                         and left <= (w["bbox_pixels"][0] + w["bbox_pixels"][2]) / 2 < right]
                if _has_scan_rows(local, h, top, mid, frame[3]):
                    regions.append({"label": label, "bbox": list(frame), "status": "located_only",
                                    "coordinates": "image_pixels_top_left",
                                    "method": "ocr_caption_and_horizontal_rules"})
            if (hint is not None and len(captions) == 1 and cuts and right - left < .8 * image.width
                    and _numeric_support(words, frame, mid, h)):
                # Pass a location, never interpreted values, to an optional second render.
                hint.update({
                    "image_size_pixels": [image.width, image.height],
                    "bbox_pixels": [max(0, round(left - .14 * h)), max(0, round(caption.bounds[1] - .3 * h)),
                                    min(image.width, round(right + .14 * h)),
                                    min(image.height, round(frame[3] + .22 * h))],
                    "padding_pixels": round(2 * h),
                })


def reconcile_grids(aligned: list[list[list[Span | None]]],
                    frames: Iterator[RuledGrid]) -> list[tuple[list, RuledGrid | None]]:
    """Prefer a complete ruled region only when it preserves every overlapping word."""
    def members(rows):
        return {id(word) for row in rows for span in row if span for word in span.words}

    candidates = [(rows, None) for rows in aligned]
    covered = []
    for frame in frames:
        if not covered:
            covered = [members(rows) for rows in aligned]
        found = members(frame.rows)
        found.update(id(entry["word"]) for entry in frame.unassigned_header)
        overlaps = [i for i, ids in enumerate(covered) if found.intersection(ids)]
        if any(candidates[i][1] or not covered[i].issubset(found) for i in overlaps):
            continue
        for i in reversed(overlaps):
            del candidates[i]
            del covered[i]
        candidates.append((frame.rows, frame))
        covered.append(found)
    if any(frame for _, frame in candidates):
        candidates.sort(key=lambda item: min(span.bounds[1] for span in item[0][0] if span))
    return candidates
