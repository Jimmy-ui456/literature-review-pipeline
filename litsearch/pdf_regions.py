"""Locate captioned PDF regions and check printed columns, headings and row groups."""
from __future__ import annotations

import re
from bisect import bisect_right
from collections import Counter
from collections.abc import Iterator
from statistics import median


_WIDE_ASCII = {i: i - 0xFEE0 for i in range(0xFF01, 0xFF5F)}
_LABEL = re.compile(
    r"^\s*((?:supplementary\s+)?(?:table|tab\.|表)\s*"
    r"(?:(?:[a-z](?:\.\s*)?)?[0-9]{1,3}[a-z]?|[IVX]{1,6}))(?=$|\s|[.:：、–—-])", re.I)


def caption_label(line: str) -> str:
    # Width folding is one-to-one and confined to the caption test. Keep
    # printed labels, including bilingual titles, and all table values intact.
    folded = line.translate(_WIDE_ASCII)
    match = _LABEL.match(folded)
    if not match:
        return ""
    rest = folded[match.end():].strip()
    if re.match(r"[.\-–—]\s*\d", rest):
        return ""
    chinese = (match[1].startswith("表") and re.match(r"(?:\d+\s*)?[\u3400-\u9fff]", rest)
               and not rest.startswith(("中", "所示", "显示", "为", "列出", "给出", "可见", "表明", "说明"))
               and not rest.endswith(("。", ".", "?", "!")))
    if rest and rest[0] not in ".:：、–—-" and not (
            chinese or
            rest.startswith(("(continued)", "(Continued)", "(续)")) or
            (rest[0].isupper() and not rest.endswith((".", "?", "!")))):
        return ""
    return line[slice(*match.span(1))]


def _rules(page) -> Iterator[tuple[float, float, list[float]]]:
    """Only repeated horizontal edges with the same endpoints support a region."""
    bands = []
    for edge in page.edges:
        if edge.get("orientation") != "h" or edge["width"] < 64:
            continue
        a, y, b = (float(edge[k]) for k in ("x0", "top", "x1"))
        if 0 <= a < b <= page.width and 0 <= y <= page.height:
            bands.append((a, b, y))
        if len(bands) > 512:
            return
    stacks = []
    for a, b, y in sorted(bands):
        for left, right, ys in stacks:
            if abs(a - left) <= 1 and abs(b - right) <= 1:
                ys.append(y)
                break
        else:
            stacks.append((a, b, [y]))
    for left, right, ys in stacks:
        unique = []
        for y in sorted(ys):
            if not unique or y - unique[-1] > 1:
                unique.append(y)
        if len(unique) >= 3:
            yield left, right, unique


def _near_title(lines: list[dict], title: dict, top: float) -> bool:
    """A long caption must visibly continue down to the rule in one column."""
    if top - title["bottom"] <= 48:
        return True
    height = title["bottom"] - title["top"]
    if height <= 0 or top - title["bottom"] > 14 * height:
        return False
    last = title
    for line in lines:
        if not title["top"] < line["top"] < top or abs(line["x0"] - title["x0"]) > 3:
            continue
        if (line["top"] - last["bottom"] > height or line["bottom"] > top + 1
                or line["x1"] > title["x1"] + 2 * height
                or last["x1"] < title["x1"] - 2 * height):
            return False
        last = line
    return top - last["bottom"] <= 2 * height


def _has_rows(words: list[dict], box: list[float], *, numeric=False) -> bool:
    left, top, right, bottom = box
    local = sorted((w["top"], w["x0"], w["x1"], w["text"]) for w in words
                   if top <= w["top"] < bottom and left <= (w["x0"] + w["x1"]) / 2 < right)
    # Two separate baselines must contain visible inter-column whitespace.
    i = support = 0
    while i < len(local):
        j = i + 1
        while j < len(local) and local[j][0] - local[i][0] <= 2.5:
            j += 1
        run = sorted(local[i:j], key=lambda item: item[1])
        gaps = sum(b[1] - a[2] >= 5 for a, b in zip(run, run[1:]))
        if gaps and (not numeric or (gaps >= 2 and sum(any(c.isdigit() for c in w[3]) for w in run) >= 2)):
            support += 1
            if support >= (3 if numeric else 2):
                return True
        i = j
    return False


def same_table_area(box, other):
    """Require substantial coverage in both directions, in one coordinate system."""
    left, top, right, bottom = box
    a, b, c, d = other
    area = max(0, min(c, right) - max(a, left)) * max(0, min(d, bottom) - max(b, top))
    return (area > 0 and area >= .7 * (right - left) * (bottom - top)
            and area >= .85 * (c - a) * (d - b))


def region_covered(box, tables):
    return any(same_table_area(box, t["bbox"]) for t in tables if t.get("cells") and t.get("bbox"))


def _shaded_bands(page):
    """Several adjacent filled rectangles can be the header of an otherwise unruled table."""
    if len(page.edges) > 4096:
        return
    shapes = []
    for objects in (getattr(page, "rects", ()), getattr(page, "curves", ())):
        if len(objects) > 1024:
            return
        for obj in objects:
            if not obj.get("fill"):
                continue
            a, y, b, z = (obj[k] for k in ("x0", "top", "x1", "bottom"))
            if not (0 <= a < b <= page.width and 0 <= y < z <= page.height and b - a >= 8 and 6 <= z - y <= 60):
                continue
            if obj.get("object_type") == "curve" and set(obj["pts"]) != {(a, y), (b, y), (a, z), (b, z)}:
                continue
            shapes.append((y, z, a, b, obj.get("non_stroking_color")))
    groups = []
    for y, z, a, b, color in sorted(shapes, key=lambda shape: shape[:4]):
        if groups and abs(groups[-1][0] - y) <= .25 and abs(groups[-1][1] - z) <= .25 and groups[-1][3] == color:
            start, end = groups[-1][2][-1]
            if -.25 <= end - a <= .65 * min(end - start, b - a):
                groups[-1][2].append((a, b))
                continue
        groups.append((y, z, [(a, b)], color))
    if len(groups) > 64:
        return
    for y, z, patches, _ in groups:
        if 3 <= len(patches) <= 32 and patches[-1][1] - patches[0][0] >= 80:
            if any(abs(p[1] - q[0]) > .25 for p, q in zip(patches, patches[1:])):
                # Overlapping fill is decoration. Only the outside edges are meaningful.
                yield y, z, [patches[0][0], patches[-1][1]]
            else:
                yield y, z, [patches[0][0], *(b for _, b in patches)]


def _local_band_labels(page, bands, labels):
    """A paragraph in the opposite column can hide an otherwise isolated caption."""
    for y, _, edges in bands:
        left, right = edges[0], edges[-1]
        if len(edges) != 2 or any(abs(t["x0"] - left) <= 2 and 0 <= y - t["bottom"] <= 48 for t, _ in labels):
            continue
        above = [w for w in page.extract_words() if y - 48 <= w["bottom"] <= y]
        starts = [w for w in above if abs(w["x0"] - left) <= 2 and re.match(r"table|tab\.|表", w["text"], re.I)]
        if len(starts) != 1:
            continue
        first = starts[0]
        line = [w for w in above if abs(w["top"] - first["top"]) <= 2.5]
        if any(w["x0"] < left - 2 and w["x1"] > left - 10 for w in line):
            continue
        local = sorted((w for w in line if left - 2 <= w["x0"] < right), key=lambda w: w["x0"])
        text = " ".join(w["text"] for w in local)
        if local and local[-1]["x1"] <= right + 2 and (name := caption_label(text)):
            labels.append(({"x0": first["x0"], "x1": local[-1]["x1"], "top": first["top"],
                            "bottom": max(w["bottom"] for w in local), "text": text}, name))


def _shaded_frame(page, lines, labels, title, bands):
    """Require a nearby caption, an independent bottom rule and visible body rows."""
    for top, divider, xs in bands:
        left, right = xs[0], xs[-1]
        if (not left - 8 <= title["x0"] < right or title["x1"] > right + 8
                or title["bottom"] > top + 1 or not _near_title(lines, title, top)):
            continue
        stop = min((line["top"] for line, _ in labels if line["top"] > title["bottom"]
                    and line["x0"] < right and line["x1"] > left), default=page.height)
        ends = [e["top"] for e in page.edges if e.get("orientation") == "h"
                and abs(e["x0"] - left) <= 1 and abs(e["x1"] - right) <= 1 and divider + 1 < e["top"] < stop]
        if not ends or max(ends) - min(ends) > 1 or min(ends) - divider < 20:
            continue
        bottom = min(ends)
        if len(xs) == 2:
            starts = [e["top"] for e in page.edges if e.get("orientation") == "h"
                      and abs(e["x0"] - left) <= 1 and abs(e["x1"] - right) <= 1
                      and title["bottom"] <= e["top"] <= top and top - e["top"] <= 2]
            if starts and _has_rows(page.extract_words(), [left, divider, right, bottom], numeric=True):
                return {"bbox": [left, min(starts), right, bottom], "method": "caption_and_overlapping_shading"}
            continue
        if _has_rows(page.extract_words(), [left, divider, right, bottom]):
            return {"bbox": [left, top, right, bottom], "header_bottom": divider, "column_edges": xs,
                    "method": "caption_and_shaded_header"}
    return None


def _printed_label(page, line):
    """Allow sentence punctuation after a visibly separated number, never ordinary prose."""
    if label := caption_label(line["text"]):
        return label
    match = _LABEL.match(line["text"])
    if not match:
        return ""
    tail = line["text"][match.end():].strip()
    if not (tail and tail[0].isupper() and tail.endswith(".")):
        return ""
    words = sorted((w for w in page.extract_words() if abs(w["top"] - line["top"]) < 2.5
                    and line["x0"] <= w["x0"] and w["x1"] <= line["x1"]), key=lambda w: w["x0"])
    prefix = match[1].split()
    count = len(prefix)
    if len(words) <= count or [w["text"] for w in words[:count]] != prefix:
        return ""
    size = line["bottom"] - line["top"]
    gap = words[count]["x0"] - words[count - 1]["x1"]
    return match[1] if 0 < 1.25 * size <= gap <= 4 * size else ""


def _without_footer(page, bars, left, right):
    """Separate a remote running footer only with an explicit page count under its rule."""
    if len(bars) < 4 or bars[-1] < .9 * page.height or bars[-1] - bars[-2] < .25 * page.height:
        return bars
    lower = [w for w in page.extract_words() if bars[-1] < w["top"] <= bars[-1] + 16
             and left - 2 <= w["x0"] and w["x1"] <= right + 2]
    for side in (left, right):
        near = sorted((w for w in lower if min(abs(w["x0"] - side), abs(w["x1"] - side)) <= 52),
                      key=lambda w: w["x0"])
        folio = "".join(w["text"] for w in near)
        if re.fullmatch(r"\d{1,5}of\d{1,5}", folio, re.I):
            return bars[:-1]
    return bars


def captioned_regions(page) -> list[dict]:
    """Report local frames independently of prior cell extraction."""
    if getattr(page, "rotation", 0) or not hasattr(page, "edges"):
        return []
    lines = page.table_layout[0]
    if not lines or not page.edges:
        return []
    labels = [(line, name) for line in lines if (name := _printed_label(page, line))]
    bands = list(_shaded_bands(page))
    _local_band_labels(page, bands, labels)
    if not 1 <= len(labels) <= 64:
        return []
    groups = list(_rules(page))
    regions = []
    for title, name in sorted(labels, key=lambda item: item[0]["top"]):
        choices = []
        for left, right, ys in groups:
            if title["x0"] >= right or title["x1"] < left - 24:
                continue
            stop = min((line["top"] for line, _ in labels if line["top"] > title["bottom"]
                        and line["x0"] < right and line["x1"] > left), default=page.height)
            bars = [y for y in ys if title["bottom"] - 1 <= y < stop]
            bars = _without_footer(page, bars, left, right)
            if len(bars) < 3 or bars[1] - bars[0] < 5 or not _near_title(lines, title, bars[0]):
                continue
            if bars[-1] - bars[1] < 12:
                continue
            choices.append([left, bars[0], right, bars[-1]])
        if choices:
            box = min(choices, key=lambda b: b[1])
            if not _has_rows(page.extract_words(), box):
                continue
            frame = {"bbox": box, "method": "caption_and_horizontal_rules"}
        elif not (frame := _shaded_frame(page, lines, labels, title, bands)):
            continue
        region = {"label": name, "coordinates": "pdf_points_top_left", "status": "located_only",
                  "label_bbox": [title[k] for k in ("x0", "top", "x1", "bottom")], **frame}
        suffix = title["text"].strip()[len(name):]
        if re.fullmatch(r"[.:：]?\s*(?:continued|\(continued\)|（续）)[.。]?", suffix, re.I):
            region["continued"] = True
        regions.append(region)
    return regions


def bind_table_labels(tables, regions):
    """Attach a nearby printed label only after extraction and only for a one-to-one frame."""
    matches = []
    counts = Counter()
    for region in regions:
        indices = [i for i, t in enumerate(tables) if t.get("cells") and t.get("bbox")
                   and same_table_area(region["bbox"], t["bbox"])]
        counts.update(indices)
        if len(indices) == 1:
            matches.append((indices[0], region))
    for i, region in matches:
        table = tables[i]
        if counts[i] != 1 or not (label_box := region.get("label_bbox")):
            continue
        left, top, right, _ = region["bbox"]
        x, y, end, bottom = label_box
        if not (left - 12 <= x < end <= right + 12 and top - 56 <= y < bottom <= top + 1):
            continue
        existing = caption_label((table.get("caption") or {}).get("raw_text", ""))
        printed = region["label"]
        if existing and "".join(existing.split()).casefold() != "".join(printed.split()).casefold():
            continue
        table["source_label"] = printed
        table["label_bbox"] = label_box
        table["label_basis"] = region.get("method", "captioned_frame")


_VALUE = re.compile(r"[+−-]?(?:\d+(?:[.,]\d+)?|[.,]\d+)(?:[%‰])?(?:\s*\[\d{1,3}\])?")


def _single_divider(page, box) -> float | None:
    """A three-rule table cannot have a second header band or internal subgroups."""
    left, top, right, bottom = box
    dividers = []
    for e in page.edges:
        if e["x1"] <= left or e["x0"] >= right or e["bottom"] <= top + 1 or e["top"] >= bottom - 1:
            continue
        if e.get("orientation") != "h" or abs(e["x0"] - left) > 1 or abs(e["x1"] - right) > 1:
            return None
        dividers.append(e["top"])
    return min(dividers) if dividers and max(dividers) - min(dividers) <= 1 else None


def _column_cuts(words: list[dict], height: float) -> list[float]:
    """A blank strip must survive every header and body row."""
    cuts = []
    edge = None
    for w in sorted(words, key=lambda w: w["x0"]):
        if edge is not None and w["x0"] - edge >= max(5, .75 * height):
            cuts.append((edge + w["x0"]) / 2)
        edge = max(w["x1"], edge) if edge is not None else w["x1"]
    return cuts


def overlapping_pairs(chars: list[dict]) -> int:
    """Distinguish a single suspect overprint from repeated overlaps."""
    printed = sorted((g for g in chars if g["text"].strip() and g["x1"] > g["x0"]
                      and g["bottom"] > g["top"]), key=lambda g: (g["x0"], g["top"]))

    def overlap(a, b, start, end):
        extent = min(a[end], b[end]) - max(a[start], b[start])
        return extent >= .55 * min(a[end] - a[start], b[end] - b[start])

    hits = 0
    for a, b in zip(printed, printed[1:]):
        if overlap(a, b, "x0", "x1") and overlap(a, b, "top", "bottom"):
            hits += 1
            if hits >= 2:
                break
    return hits


def wide_glyph_gap(glyphs: list[dict]) -> bool:
    """Check a single printed line for a gap wider than an ordinary word space."""
    letters = sorted((g for g in glyphs if g["text"].strip() and g["x1"] > g["x0"]
                      and g["bottom"] > g["top"]), key=lambda g: g["x0"])
    if len(letters) < 2:
        return False
    height = median(g["bottom"] - g["top"] for g in letters)
    centers = [(g["top"] + g["bottom"]) / 2 for g in letters]
    if max(centers) - min(centers) > .5 * height:
        return False
    # Use the same tolerance as _physical_lines, including monospaced spaces.
    return any(b["x0"] - a["x1"] > .65 * height for a, b in zip(letters, letters[1:]))


def _physical_lines(words: list[dict], cuts: list[float], height: float) -> list:
    rows = []
    for w in sorted(words, key=lambda w: w["top"] + w["bottom"]):
        center = (w["top"] + w["bottom"]) / 2
        if not rows or center - rows[-1][0] > .56 * height:
            rows.append((center, [[] for _ in range(len(cuts) + 1)]))
        rows[-1][1][bisect_right(cuts, w["x0"])].append(w)
    for _, row in rows:
        for cell in row:
            cell.sort(key=lambda w: w["x0"])
            # A fixed-width font can leave a full monospaced blank (0.6 em).
            if any(b["x0"] - a["x1"] > .65 * height for a, b in zip(cell, cell[1:])):
                return []
    return [row for _, row in rows]


def _stable_column(column: tuple, height: float) -> bool:
    extents = [(cell[0]["x0"], max(w["x1"] for w in cell)) for cell in column]
    anchors = [(a, b, (a + b) / 2) for a, b in extents]
    return any(max(p) - min(p) <= .4 * height for p in zip(*anchors))


def _consistent_body(rows: list[list[str]]) -> bool:
    if len({r[0] for r in rows}) != len(rows):
        return False
    if all(_VALUE.fullmatch(x) for r in rows for x in r[1:]):
        return True
    # Lists of named objects with an explicit, unbroken index.
    return all(r[0] == str(i) and all(len(x) <= 32 and len(x.split()) <= 3 and
               any(c.isalpha() for c in x) for x in r[1:]) for i, r in enumerate(rows, 1))


def _frame_words(page, box, bars, *, allow_rotated=False):
    left, top, right, bottom = box
    words = [w for w in page.extract_words(x_tolerance=1.2) if w["text"].strip()
             and left < (w["x0"] + w["x1"]) / 2 < right and top < (w["top"] + w["bottom"]) / 2 < bottom]
    if not 12 <= len(words) <= 8192:
        return [], 0
    height = median(w["bottom"] - w["top"] for w in words)
    if height <= 0 or any(
            (not allow_rotated and not w.get("upright", True)) or w["x0"] < left or w["x1"] > right or w["top"] < top
            or w["bottom"] > bottom or any(w["top"] < y < w["bottom"] for y in bars) for w in words):
        return [], 0
    return words, height


def _row_boundaries(rows: list, top: float, bottom: float, height: float) -> list:
    bands = [(min(w["top"] for c in row for w in c), max(w["bottom"] for c in row for w in c))
             for row in rows]
    if (bands[0][0] - top > 3 * height or bottom - bands[-1][1] > 3 * height or
            # Raised symbols can share a fraction of a point with the preceding row.
            any(not -min(.5, .08 * height) <= b[0] - a[1] <= 3 * height for a, b in zip(bands, bands[1:]))):
        return []
    return [top, *((a[1] + b[0]) / 2 for a, b in zip(bands, bands[1:])), bottom]


def _row_text(row: list) -> list[str]:
    return [" ".join(w["text"] for w in cell) for cell in row]


def three_rule_grid(page, box: list[float]) -> tuple[list, list] | None:
    """Propose only complete rows. Never infer missing values or spanning labels."""
    divider = _single_divider(page, box)
    if divider is None:
        return None
    left, top, right, bottom = box
    words, height = _frame_words(page, box, [divider])
    if not words:
        return None
    cuts = _column_cuts(words, height)
    if not 2 <= len(cuts) <= 23:
        return None
    head = _physical_lines([w for w in words if w["bottom"] <= divider], cuts, height)
    body = _physical_lines([w for w in words if w["top"] >= divider], cuts, height)
    if (not 1 <= len(head) <= 2 or not all(head[0]) or (len(head) == 2 and not all(head[1][1:]))
            or len(body) < 3 or not all(all(row) for row in body)):
        return None
    if not all(_stable_column(col, height) for col in zip(*body)):
        return None

    def join(cell):
        return " ".join(w["text"] for w in cell)

    header = ["\n".join(join(c) for c in col if c) for col in zip(*head)]
    rows = [_row_text(row) for row in body]
    if (len(set(header)) != len(header) or not all(any(c.isalpha() for c in x) for x in header)
            or not _consistent_body(rows)):
        return None

    body_edges = _row_boundaries(body, divider, bottom, height)
    if not body_edges:
        return None
    xs, ys = [left, *cuts, right], [top, *body_edges]
    boxes = [(a, y, b, z) for y, z in zip(ys, ys[1:]) for a, b in zip(xs, xs[1:])]
    return boxes, [header, *rows]


def _group_header(page, box, divider, words, h):
    left, top, right, _ = box
    partial = [e for e in page.edges if e.get("orientation") == "h"
               and e["x1"] > left and e["x0"] < right and top + 1 < e["top"] < divider - 1]
    if len(partial) != 1 or abs(partial[0]["x1"] - right) > 1:
        return None
    start, mid = partial[0]["x0"], partial[0]["top"]
    head = [w for w in words if w["bottom"] <= divider]
    title = [w for w in head if w["x0"] > start and w["bottom"] <= mid]
    if not 1 <= len(title) <= 20 or abs(min(w["x0"] for w in title) + max(w["x1"] for w in title) - start - right) > h:
        return None
    cuts = _column_cuts([w for w in words if w not in title], h)
    if (not 3 <= len(cuts) <= 23 or not cuts[0] < start < cuts[2]
            or any(w["x0"] - .25 * h < start < w["x1"] + .25 * h for w in words)):
        return None
    cuts[1] = start
    sides = _physical_lines([w for w in head if w["x1"] < start], cuts[:1], h)
    lower = _physical_lines([w for w in head if w["x0"] > start and w["top"] >= mid], cuts[2:], h)
    if (len(sides) != 1 or len(lower) != 1 or not all(sides[0]) or not all(lower[0]) or
            len(title) + sum(map(len, sides[0])) + sum(map(len, lower[0])) != len(head)):
        return None
    columns = _row_text(sides[0] + lower[0])
    name = _row_text([sorted(title, key=lambda w: w["x0"])])[0]
    if len(set(columns)) != len(columns) or not all(any(c.isalpha() for c in x) for x in [name, *columns]):
        return None
    return cuts, mid, name, columns


def _continuing_readings(page, xs, bottom, height, *, first_column=2):
    """A missing bottom rule can leave the last separator above more data."""
    tail = sorted((w["top"], w["x0"]) for w in page.extract_words(x_tolerance=1.2)
                  if bottom <= w["top"] < bottom + 4 * height and xs[first_column] < w["x0"] < xs[-1]
                  and _VALUE.fullmatch(w["text"]))
    first = None
    for y, x in tail:
        column = bisect_right(xs, x)
        if first is None or y - first[0] > .45 * height:
            first = y, column
        elif first[1] != column:
            return True
    return False


def frame_gaps(page, box, table: dict) -> tuple[set, bool]:
    """Flag ink missing from a single flat grid and data continuing under its last rule.

    Never assign the extra text to a cell. Highlight the closest grid position
    and keep the printed region available separately for comparison.
    """
    left, top, right, bottom = box
    a, b, c, d = table["bbox"]
    if a < left - 1 or b < top - 1 or c > right + 1 or d > bottom + 1:
        return set(), False
    grid = table["grid"]
    cells = table["cells"]
    if len(grid) < 2 or len(grid[0]) < 2 or len(cells) != len(grid) * len(grid[0]):
        return set(), False
    xs = sorted({cell["bbox"][0] for cell in cells})
    ys = sorted({cell["bbox"][1] for cell in cells})
    if len(xs) != len(grid[0]) or len(ys) != len(grid):
        return set(), False
    glyphs = [g for cell in cells for g in cell["raw_characters"] if g["text"].strip()]
    if not glyphs:
        return set(), False
    # The table retains the original character objects from this page.
    # Counting letters alone cannot distinguish repeated readings.
    assigned = {id(g) for g in glyphs}
    missing = set()
    for g in page.chars:
        if id(g) in assigned or not g["text"].strip():
            continue
        x, y = (g["x0"] + g["x1"]) / 2, (g["top"] + g["bottom"]) / 2
        if left < x < right and top < y < bottom:
            r = max(0, bisect_right(ys, y) - 1)
            col = max(0, bisect_right(xs, x) - 1)
            missing.add(grid[r][col])
    h = median(g["bottom"] - g["top"] for g in glyphs)
    if h <= 0 or d < bottom - 2 * h or len(xs) < 3:
        return missing, False
    if _continuing_readings(page, [*xs, c], bottom, h, first_column=1):
        return missing, True
    # A comparison can finish with text-only settings. Require at least
    # two of the data columns to start where the printed headings started.
    tail = [w for w in page.extract_words(x_tolerance=1.2)
            if bottom <= w["top"] < bottom + 1.5 * h and left <= w["x0"] < right]
    if tail:
        heads = {cell["column"]: min(g["x0"] for g in cell["raw_characters"] if g["text"].strip())
                 for cell in cells if not cell["row"] and cell["column"]
                 and any(g["text"].strip() for g in cell["raw_characters"])}
        for row in _physical_lines(tail, xs[1:], h):
            if sum(bool(row[i]) and abs(row[i][0]["x0"] - start) <= .4 * h
                   for i, start in heads.items()) >= 2:
                return missing, True
    return missing, False


# Word extraction expands these presentation forms. Broad Unicode compatibility
# normalization could also turn an exponent into a baseline digit.
_LIGATURES = str.maketrans({"ﬀ": "ff", "ﬃ": "ffi", "ﬄ": "ffl", "ﬁ": "fi",
                            "ﬂ": "fl", "ﬅ": "st", "ﬆ": "st"})


def matches_printed_text(value: str, glyphs: list[dict], *, single_line: bool) -> bool:
    if single_line:
        glyphs = sorted(glyphs, key=lambda g: g["x0"])
    ink = "".join(g["text"] for g in glyphs)
    actual = "".join(ink.split()).translate(_LIGATURES)
    expected = "".join(value.split()).translate(_LIGATURES)
    return actual == expected if single_line else Counter(actual) == Counter(expected)


def matches_printed_lines(value: str, glyphs: list[dict]) -> bool:
    """Validate the actual print order, including line breaks and raised unit symbols."""
    if "\n" not in value:
        return matches_printed_text(value, glyphs, single_line=True)
    ink = [g for g in glyphs if g["text"].strip()]
    if not ink:
        return False
    lines = _physical_lines(ink, [], median(g["bottom"] - g["top"] for g in ink))
    return len(lines) == len(value.splitlines()) and all(
        matches_printed_text(part, row[0], single_line=True) for part, row in zip(value.splitlines(), lines))


def _side_label(glyphs: list[dict], a: float, b: float, height: float) -> str | None:
    """Read a single quarter-turned label along its printed baseline."""
    if not glyphs:
        return ""
    upward = None
    for char in glyphs:
        matrix = char.get("matrix")
        if (not matrix or len(matrix) < 4 or matrix[0] != 0 or matrix[3] != 0
                or matrix[1] * matrix[2] >= 0 or char["top"] < a or char["bottom"] > b):
            return None
        direction = matrix[1] > 0
        if upward is not None and upward != direction:
            return None
        upward = direction
    if max(c["x0"] for c in glyphs) - min(c["x0"] for c in glyphs) > .25 * height:
        return None
    ordered = sorted(glyphs, key=lambda c: c["top"])
    if abs(ordered[0]["top"] + ordered[-1]["bottom"] - a - b) > height:
        return None
    parts = []
    for i, char in enumerate(ordered):
        if i:
            gap = char["top"] - ordered[i - 1]["bottom"]
            if not -.15 * height <= gap <= .7 * height:
                return None
            if gap > .17 * height:
                parts.append(" ")
        parts.append(char["text"])
    if upward:
        parts.reverse()
    text = " ".join("".join(parts).split())
    return text if any(c.isalpha() for c in text) else None


def _paired_headings(page, box, divider, words, h):
    """Require separate underlines over the same sequence of subheadings."""
    left, top, right, _ = box
    rules = sorted((e["x0"], e["x1"], e["top"]) for e in page.edges
                   if e.get("orientation") == "h" and e["x1"] > left and e["x0"] < right
                   and top + 1 < e["top"] < divider - 1)
    if not 2 <= len(rules) <= 6:
        return None
    mid = rules[0][2]
    if (any(not left < x < y <= right + 1 or abs(t - mid) > .5 for x, y, t in rules)
            or any(a[1] >= b[0] for a, b in zip(rules, rules[1:]))):
        return None
    head = [w for w in words if w["bottom"] <= divider]
    upper = [w for w in head if w["bottom"] <= mid]
    lower = [w for w in head if w["top"] >= mid]
    fixed = [w for w in upper if w["x1"] < rules[0][0]]
    if not fixed or not lower or len(upper) + len(lower) != len(head):
        return None
    body = [w for w in words if w["top"] >= divider]
    cuts = _column_cuts(fixed + lower + body, h)
    if not 4 <= len(cuts) <= 31:
        return None
    first, second = _physical_lines(fixed, cuts, h), _physical_lines(lower, cuts, h)
    if len(first) != 1 or len(second) != 1:
        return None
    n = sum(bool(cell) for cell in first[0])
    count, rem = divmod(len(cuts) + 1 - n, len(rules))
    if (rem or count < 2 or not all(first[0][:n]) or any(second[0][:n]) or not all(second[0][n:])):
        return None
    names = _row_text(first[0])
    sub = _row_text(second[0])
    labels = names[:n] + sub[n:n + count]
    if len(set(labels)) != len(labels) or not all(any(c.isalpha() for c in v) for v in labels):
        return None
    assigned = len(fixed)
    for j, (x, y, _) in enumerate(rules):
        start = n + j * count
        title = [w for w in upper if x <= w["x0"] and w["x1"] <= y]
        line = _physical_lines(title, [], h)
        if (len(line) != 1 or sub[start:start + count] != sub[n:n + count]
                or abs(min(w["x0"] for w in title) + max(w["x1"] for w in title) - x - y) > h):
            return None
        names[start] = _row_text(line[0])[0]
        assigned += len(title)
        for w in lower + body:
            c = bisect_right(cuts, w["x0"])
            if start <= c < start + count and not (x <= w["x0"] and w["x1"] <= y):
                return None
    parents = names[n::count]
    if (assigned != len(upper) or len(set(parents)) != len(parents) or
            not all(any(c.isalpha() for c in v) for v in parents)):
        return None
    return mid, cuts, n, count, names, sub


def _group_bars(page, box, *, minimum=5) -> list[float]:
    """Return full rules through the bottom of the last body group."""
    left, top, right, bottom = box
    for a, b, ys in _rules(page):
        if a == left and b == right and top in ys and bottom in ys:
            bars = [y for y in ys if top <= y <= bottom]
            return bars if minimum <= len(bars) <= 34 else []
    return []


def paired_column_grid(page, region: dict) -> tuple[list, list] | None:
    """Vertical side labels between rules, with paired groups of columns."""
    box = region["bbox"]
    left, top, right, bottom = box
    bars = _group_bars(page, box)
    if not bars:
        return None
    divider = bars[1]
    words, h = _frame_words(page, box, bars, allow_rotated=True)
    side = [w for w in words if not w.get("upright", True)]
    normal = [w for w in words if w.get("upright", True)]
    if not side or not normal or any(w["top"] < divider for w in side):
        return None
    edge, start = max(w["x1"] for w in side), min(w["x0"] for w in normal)
    if start - edge < max(5, .75 * h):
        return None
    header = _paired_headings(page, box, divider, normal, h)
    if not header:
        return None
    mid, cuts, n, count, names, sub = header
    xs = [left, (edge + start) / 2, *cuts, right]
    if _continuing_readings(page, xs, bottom, h):
        return None
    matrix = [["", *names], ["", *sub]]
    boxes = [(xs[i], top, xs[i + 1], divider) for i in range(n + 1)]
    boxes.extend((xs[i], top, xs[i + count], mid) for i in range(n + 1, len(xs) - 1, count))
    boxes.extend((a, mid, b, divider) for a, b in zip(xs[n + 1:], xs[n + 2:]))
    vertical = [c for c in page.chars if not c.get("upright", True)
                and left <= (c["x0"] + c["x1"]) / 2 < xs[1] and divider <= (c["top"] + c["bottom"]) / 2 < bottom]
    groups = set()
    records = []
    for a, b in zip(bars[1:], bars[2:]):
        glyphs = [c for c in vertical if a <= (c["top"] + c["bottom"]) / 2 < b]
        label = _side_label(glyphs, a, b, h)
        if label is None or label in groups or (not label and (groups or not region.get("continued"))):
            return None
        groups.add(label)
        rows = _physical_lines([w for w in normal if a <= w["top"] < b], cuts, h)
        if len(rows) < 2 or not all(all(row) for row in rows):
            return None
        boundaries = _row_boundaries(rows, a, b, h)
        lines = [_row_text(row) for row in rows]
        if not boundaries or len({line[0] for line in lines}) != len(lines):
            return None
        records.extend(rows)
        matrix.extend([label if i == 0 else "", *line] for i, line in enumerate(lines))
        boxes.append((left, a, xs[1], b))
        boxes.extend((x, y, z, t) for y, t in zip(boundaries, boundaries[1:]) for x, z in zip(xs[1:], xs[2:]))
    if not all(_stable_column(col, h) for col in zip(*records)):
        return None
    numeric = 0
    for col in list(zip(*matrix[2:]))[2:]:
        if all(_VALUE.fullmatch(value) for value in col):
            numeric += 1
        elif len(set(col)) > 5 or not all(value.isalpha() and len(value) <= 20 for value in col):
            return None
    return (boxes, matrix) if numeric >= 2 else None


_MEASURE = r"[+−-]?(?:\d+(?:[.,]\d+)?|[.,]\d+)"
_PAIRED_MEASURE = re.compile(rf"{_MEASURE} \({_MEASURE}\)")
_OPEN_PAIR = re.compile(rf"{_MEASURE} (?:\({_MEASURE}|{_MEASURE}\))")


def _section_readings(values: list[str]) -> bool:
    """Preserve paired readings verbatim. A lone unmatched bracket needs peer support."""
    if all(_VALUE.fullmatch(x) for x in values):
        return True
    other = [x for x in values if not _PAIRED_MEASURE.fullmatch(x)]
    return not other or (len(values) >= 3 and len(other) == 1 and bool(_OPEN_PAIR.fullmatch(other[0])))


def _section_pattern(lines: list[list[str]]) -> list[tuple[str, bool]]:
    # Only a repeated leading reference row may leave the remaining columns blank.
    # Never propagate a baseline reading horizontally or infer a zero.
    sparse = not any(lines[0][2:])
    if len(lines) - int(sparse) < 3 or len({line[0] for line in lines}) != len(lines):
        return []
    pattern = []
    for i, line in enumerate(lines):
        leading = i == 0 and sparse
        if not any(c.isalpha() for c in line[0]) or not _section_readings(line[1:2] if leading else line[1:]):
            return []
        pattern.append((line[0], leading))
    return pattern


def _full_rules_only(page, box) -> bool:
    left, top, right, bottom = box
    for e in page.edges:
        if e["x1"] <= left or e["x0"] >= right or e["bottom"] <= top + 1 or e["top"] >= bottom - 1:
            continue
        if e.get("orientation") != "h" or abs(e["x0"] - left) > 1 or abs(e["x1"] - right) > 1:
            return False
    return True


def comparison_column_gap(gutter: tuple, boxes: list, matrix: list[list[str]]) -> bool:
    """Distinguish a stable interior column break from a prose gutter."""
    width = len(matrix[0])
    # The complete matrix and matching full-width rules were checked by
    # comparison_grid. Both sides still need multiple anchored columns.
    if not any(gutter[0] < box[0] < gutter[1] for box in boxes[2:width - 1]):
        return False
    if any(len(s.split()) > 2 or len(s) > 32 for row in matrix for s in row):
        return False
    numeric = sum(all(_VALUE.fullmatch(s) for s in row[1:]) for row in matrix[1:])
    return 2 * numeric >= len(matrix) - 1


def comparison_grid(page, region: dict) -> tuple[list, list] | None:
    """A single line per item, with both readings and short labels in the value columns."""
    box = region["bbox"]
    left, top, right, bottom = box
    bars = _group_bars(page, box, minimum=4)
    if not bars or region.get("continued") or not _full_rules_only(page, box):
        return None
    words, h = _frame_words(page, box, bars)
    if not words or bars[1] - top > 3 * h:
        return None
    cuts = _column_cuts(words, h)
    if not 2 <= len(cuts) <= 23:
        return None
    xs = [left, *cuts, right]
    rows, boxes = [], []
    for a, b in zip(bars, bars[1:]):
        lines = _physical_lines([w for w in words if a <= w["top"] < b], cuts, h)
        if not lines or (a == top and len(lines) != 1) or not all(all(row) for row in lines):
            return None
        edges = _row_boundaries(lines, a, b, h)
        if not edges:
            return None
        rows.extend(lines)
        boxes.extend((x, y, z, t) for y, t in zip(edges, edges[1:]) for x, z in zip(xs, xs[1:]))
    if len(rows) < 5 or not all(_stable_column(col, h) for col in zip(*rows)):
        return None
    matrix = [_row_text(row) for row in rows]
    for labels in (matrix[0], [r[0] for r in matrix[1:]]):
        if len(set(labels)) != len(labels) or not all(any(c.isalpha() for c in s) for s in labels):
            return None
    # An aligned list of captions or contents is not sufficient. Require
    # complete numeric rows, and reject ambiguous pairs in one value cell.
    if sum(all(_VALUE.fullmatch(x) for x in row[1:]) for row in matrix[1:]) < 2:
        return None
    for row in matrix[1:]:
        for value in row[1:]:
            if not _VALUE.fullmatch(value) and (len(value) > 64 or not any(c.isalpha() for c in value)
                                               or re.search(r"\d\s+[+−-]?\d", value)):
                return None
    if _continuing_readings(page, xs, bottom, h, first_column=1):
        return None
    # A missing bottom edge can leave even a text-only row below the last rule.
    tail = [w for w in page.extract_words(x_tolerance=1.2)
            if bottom <= w["top"] < bottom + 2 * h and left < w["x0"] < right]
    for line in _physical_lines(tail, cuts, h):
        if sum(bool(c) and _stable_column((c, ref), h) for c, ref in zip(line, rows[0])) >= 2:
            return None
    return boxes, matrix


def section_grid(page, region: dict) -> tuple[list, list] | None:
    """A shared header, then alternating full-width labels and repeated measurements."""
    box = region["bbox"]
    left, top, right, bottom = box
    bars = _group_bars(page, box)
    if region.get("continued") or len(bars) < 6 or len(bars) % 2 or not _full_rules_only(page, box):
        return None
    words, h = _frame_words(page, box, bars)
    if not words:
        return None
    bands = [[w for w in words if a <= w["top"] < b] for a, b in zip(bars, bars[1:])]
    cuts = _column_cuts([w for band in bands[::2] for w in band], h)
    if not 2 <= len(cuts) <= 23:
        return None
    head = _physical_lines(bands[0], cuts, h)
    if len(head) != 1 or not all(head[0][1:]):
        return None
    header = _row_text(head[0])
    if (len(set(header)) != len(header) or any(x and not any(c.isalpha() for c in x) for x in header)
            or bars[1] - top > 3 * h):
        return None
    xs = [left, *cuts, right]
    if _continuing_readings(page, xs, bottom, h, first_column=1):
        return None
    boxes = [(x, top, z, bars[1]) for x, z in zip(xs, xs[1:])]
    matrix = [header]
    records = [head[0]]
    labels = set()
    pattern = []
    for i in range(1, len(bands), 2):
        a, mid, b = bars[i:i + 3]
        section = _physical_lines(bands[i], [], h)
        if len(section) != 1 or mid - a > 3 * h:
            return None
        label = _row_text(section[0])[0]
        if (label in labels or not any(c.isalpha() for c in label)
                or abs(bands[i][0]["x0"] - left) > 2 * h):
            return None
        labels.add(label)
        rows = _physical_lines(bands[i + 1], cuts, h)
        if len(rows) < 3:
            return None
        boundaries = _row_boundaries(rows, mid, b, h)
        lines = [_row_text(row) for row in rows]
        keys = _section_pattern(lines)
        if not boundaries or not keys or (pattern and keys != pattern):
            return None
        pattern = keys
        records.extend(rows)
        matrix.append([label, *([""] * len(cuts))])
        matrix.extend(lines)
        boxes.append((left, a, right, mid))
        boxes.extend((x, y, z, t) for y, t in zip(boundaries, boundaries[1:]) for x, z in zip(xs, xs[1:]))
    if labels.intersection(key for key, _ in pattern):
        return None
    if not all(_stable_column([cell for cell in col if cell], h) for col in zip(*records)):
        return None
    return boxes, matrix


def _shaded_grid(page, region):
    """Use printed header partitions only for complete, independently aligned numeric rows."""
    box, xs, divider = region["bbox"], region["column_edges"], region["header_bottom"]
    _, top, _, bottom = box
    words, h = _frame_words(page, box, [divider])
    if not words or region.get("continued") or any(
            w["x0"] < cut < w["x1"] for w in words for cut in xs[1:-1]):
        return None
    headings = _physical_lines([w for w in words if w["bottom"] <= divider], xs[1:-1], h)
    body = _physical_lines([w for w in words if w["top"] >= divider], xs[1:-1], h)
    if len(headings) != 1 or len(body) < 3 or not all(all(row) for row in body):
        return None
    names = _row_text(headings[0])
    if (len(set(names)) != len(names) or not all(any(c.isalpha() for c in name) for name in names[1:])
            or not all(_stable_column(col, h) for col in zip(*body))):
        return None
    rows = [_row_text(row) for row in body]
    dashes = {"-", "–", "—"}
    # A short, consistently textual second field can describe the row label.
    # Require two independently populated measurement columns after it.
    start = 1
    if len(names) >= 4 and all(1 <= len(r[1].split()) <= 4 and len(r[1]) <= 40
                               and all(c.isalpha() or c in " -" for c in r[1]) and any(c.isalpha() for c in r[1])
                               for r in rows):
        start = 2
        if any(sum(v not in dashes for v in col) < 2 for col in list(zip(*rows))[start:]):
            return None
    if (len({row[0] for row in rows}) != len(rows) or any(not any(c.isalpha() for c in row[0]) for row in rows)
            or any(value not in dashes and not _VALUE.fullmatch(value) for row in rows for value in row[start:])
            or any(all(v in dashes for v in row[start:]) for row in rows)
            or _continuing_readings(page, xs, bottom, h, first_column=start)):
        return None
    ys = _row_boundaries(body, divider, bottom, h)
    if not ys:
        return None
    boxes = [(a, y, b, z) for y, z in zip([top, *ys], ys) for a, b in zip(xs, xs[1:])]
    return boxes, [names, *rows]


def framed_grid(page, region: dict, prior_method: str | None):
    """Try the most constrained layouts first, without replacing an existing flat table by default."""
    box = region["bbox"]
    if region.get("method") == "caption_and_overlapping_shading":
        return "shaded", None
    if region.get("method") == "caption_and_shaded_header":
        return "shaded", None if prior_method else _shaded_grid(page, region)
    if result := grouped_grid(page, box):
        return "groups", result
    if not prior_method and (result := paired_column_grid(page, region)):
        return "pairs", result
    if prior_method in (None, "pdfplumber_text_geometry") and (result := section_grid(page, region)):
        return "sections", result
    if result := three_rule_grid(page, box):
        return "three_rules", result
    if not prior_method and (result := comparison_grid(page, region)):
        return "comparison", result
    if not prior_method and (result := triangular_grid(page, region)):
        return "triangle", result
    if prior_method in (None, "pdfplumber_text_geometry") and (result := measurement_grid(page, region)):
        return "measurements", result
    return "", None


def _underlined_heading(page, box, bars, words, h):
    """One centered parent extending from a printed column break to the right rule."""
    left, top, right, bottom = box
    divider = bars[1]
    interior = [e for e in page.edges if e["x1"] > left and e["x0"] < right
                and e["bottom"] > top + 1 and e["top"] < bottom - 1]
    if any(e.get("orientation") != "h" or abs(e["x1"] - right) > 1 for e in interior):
        return None
    partial = [e for e in interior if abs(e["x0"] - left) > 1]
    if len(partial) != 1:
        return None
    start, mid = partial[0]["x0"], partial[0]["top"]
    if (not h <= mid - top <= 3 * h or not h <= divider - mid <= 3 * h
            or any(w["x0"] - .25 * h < start < w["x1"] + .25 * h for w in words)):
        return None
    title = [w for w in words if w["bottom"] <= mid and w["x0"] > start]
    if (not 1 <= len(title) <= 16 or
            abs(min(w["x0"] for w in title) + max(w["x1"] for w in title) - start - right) > h):
        return None
    name = _physical_lines(title, [], h)
    if len(name) != 1 or not any(c.isalpha() for w in title for c in w["text"]):
        return None
    rest = [w for w in words if w not in title]
    cuts = _column_cuts(rest, h)
    if not 2 <= len(cuts) <= 23:
        return None
    split = min(range(len(cuts)), key=lambda i: abs(cuts[i] - start))
    if (split == len(cuts) - 1 or
            any((w["x0"] < start) != (w["x0"] < cuts[split]) for w in rest)):
        return None
    cuts[split] = start
    head = [w for w in rest if w["bottom"] <= divider]
    if any(w["top"] < mid and w["x0"] > start for w in head):
        return None
    return [left, *cuts, right], split + 1, mid, _row_text(name[0])[0], _physical_lines(head, cuts, h)


def _measurement_rows(lines, split, h):
    """Require complete numeric rows, allowing one wrapped description column."""
    full = [line for line in lines if all(line)]
    if len(full) < 3 or not all(_stable_column(col, h) for col in zip(*full)):
        return None
    values = [_row_text(row) for row in full]
    if len(set(v[0] for v in values)) != len(full):
        return None
    text = [i for i, col in enumerate(zip(*values)) if i and not all(_VALUE.fullmatch(x) for x in col)]
    if len(text) > 1 or (text and text[0] >= split):
        return None
    if text and any(not any(c.isalpha() for c in row[text[0]]) for row in values):
        return None
    rows, records = [], []
    for line in lines:
        if all(line):
            rows.append([list(cell) for cell in line])
            records.append(_row_text(line))
            continue
        if not rows or not text or [i for i, cell in enumerate(line) if cell] != text:
            return None
        i = text[0]
        part, previous = line[i], rows[-1][i]
        extra = _row_text([part])[0]
        if ("\n" in records[-1][i] or abs(part[0]["x0"] - previous[0]["x0"]) > .4 * h
                or not any(c.isalpha() for c in extra) or any(c.isdigit() for c in extra)
                or not 0 <= min(w["top"] for w in part) - max(w["bottom"] for w in previous) <= .8 * h):
            return None
        previous.extend(part)
        records[-1][i] += "\n" + extra
    return rows, records


def measurement_grid(page, region: dict) -> tuple[list, list] | None:
    """Shared numeric heading, individual labels/units and measured items below."""
    box = region["bbox"]
    left, top, right, bottom = box
    bars = _group_bars(page, box, minimum=3)
    if len(bars) != 3 or region.get("continued"):
        return None
    words, h = _frame_words(page, box, bars)
    header = _underlined_heading(page, box, bars, words, h) if words else None
    if not header:
        return None
    xs, split, mid, title, bands = header
    if len(bands) != 2 or not all(bands[0][:split]) or any(bands[0][split:]) or not all(bands[1][split:]):
        return None
    primary, secondary = bands
    labels = _row_text(primary[:split] + secondary[split:])
    if len(set(labels)) != len(labels) or not all(any(c.isalpha() for c in x) for x in labels):
        return None
    units = _row_text(secondary[:split])
    if any(unit and (not re.fullmatch(r"(?:\[[^\[\]]+\]|\([^()]+\))", unit)
                     or not any(ch.isalpha() or ch in "%‰°" for ch in unit)) for unit in units):
        return None
    divider = bars[1]
    lines = _physical_lines([w for w in words if w["top"] >= divider], xs[1:-1], h)
    readings = _measurement_rows(lines, split, h)
    if not readings or _continuing_readings(page, xs, bottom, h, first_column=1):
        return None
    rows, records = readings
    for i, col in enumerate(zip(*(line for line in lines if all(line)))):
        if any(cell and not _stable_column((cell, *col), h) for cell in (primary[i], secondary[i])):
            return None
    edges = _row_boundaries(rows, divider, bottom, h)
    if not edges:
        return None
    names = [x + ("\n" + u if u else "") for x, u in zip(labels, units)]
    matrix = [[*names, title, *([""] * (len(labels) - split - 1))], [*([""] * split), *labels[split:]], *records]
    boxes = [(a, top, b, divider) for a, b in zip(xs[:split], xs[1:])]
    boxes.append((xs[split], top, right, mid))
    boxes.extend((a, mid, b, divider) for a, b in zip(xs[split:], xs[split + 1:]))
    boxes.extend((a, y, b, z) for y, z in zip(edges, edges[1:]) for a, b in zip(xs, xs[1:]))
    return boxes, matrix


def triangular_grid(page, region: dict) -> tuple[list, list] | None:
    """A pairwise comparison with two measures per item and printed dashes below the diagonal."""
    box = region["bbox"]
    left, top, right, bottom = box
    bars = _group_bars(page, box)
    if not bars or region.get("continued"):
        return None
    words, h = _frame_words(page, box, bars)
    header = _underlined_heading(page, box, bars, words, h) if words else None
    if not header:
        return None
    xs, split, mid, title, bands = header
    if split != 2 or len(bands) != 1 or not bands[0][0] or bands[0][1]:
        return None
    stub, _, *names = _row_text(bands[0])
    if (len(names) not in (len(bars) - 2, len(bars) - 1) or len(set(names)) != len(names)
            or not all(any(ch.isalpha() for ch in s) for s in [stub, *names])):
        return None
    divider = bars[1]
    matrix = [[stub, "", title, *([""] * (len(names) - 1))], ["", "", *names]]
    boxes = [(left, top, xs[1], divider), (xs[1], top, xs[2], divider), (xs[2], top, right, mid)]
    boxes.extend((a, mid, b, divider) for a, b in zip(xs[2:], xs[3:]))
    records, labels = [], []
    measures = None
    for i, (a, b) in enumerate(zip(bars[1:], bars[2:])):
        band = [w for w in words if a < w["top"] < b]
        item = _physical_lines([w for w in band if w["x0"] < xs[1]], [], h)
        lines = _physical_lines([w for w in band if w["x0"] > xs[1]], xs[2:-1], h)
        if (len(item) != 1 or len(lines) != 2 or not all(all(row) for row in lines)
                or any(abs(w["top"] + w["bottom"] - a - b) > h for w in item[0][0])):
            return None
        name = _row_text(item[0])[0]
        if name != names[i]:
            return None
        labels.append(item[0][0])
        first, second = map(_row_text, lines)
        pair = (first[0], second[0])
        if (pair[0] == pair[1] or not all(any(c.isalpha() for c in s) for s in pair)
                or (measures and pair != measures)):
            return None
        measures = pair
        for j, (x, y) in enumerate(zip(first[1:], second[1:])):
            if j < i:
                if x != y or x not in ("–", "—", "-"):
                    return None
            elif j == i:
                if not _VALUE.fullmatch(x) or not _VALUE.fullmatch(y):
                    return None
            else:
                parts = x.split("±")
                if len(parts) != 2 or not all(_VALUE.fullmatch(v.strip()) for v in [*parts, y]):
                    return None
        edges = _row_boundaries(lines, a, b, h)
        if not edges:
            return None
        matrix.extend([[name, *first], ["", *second]])
        records.extend(lines)
        boxes.append((left, a, xs[1], b))
        boxes.extend((x, y, z, t) for y, t in zip(edges, edges[1:]) for x, z in zip(xs[1:], xs[2:]))
    if (_continuing_readings(page, xs, bottom, h) or not _stable_column(labels, h)
            or not all(_stable_column(col, h) for col in zip(*records))):
        return None
    return boxes, matrix


def grouped_grid(page, box: list[float]) -> tuple[list, list] | None:
    """Repeated blocks with one centered row label and a ruled, shared column heading."""
    left, top, right, bottom = box
    bars = _group_bars(page, box)
    if not bars:
        return None
    divider = bars[1]
    words, h = _frame_words(page, box, bars)
    if not words or not 2.5 * h <= divider - top <= 6 * h:
        return None
    header = _group_header(page, box, divider, words, h)
    if not header:
        return None
    cuts, mid, name, columns = header
    start = cuts[1]
    xs = [left, *cuts, right]
    matrix = [[*columns[:2], name, *([""] * (len(columns) - 3))], ["", "", *columns[2:]]]
    boxes = [(left, top, cuts[0], divider), (cuts[0], top, start, divider), (start, top, right, mid)]
    boxes.extend((a, mid, b, divider) for a, b in zip(xs[2:], xs[3:]))
    sequence = []
    labels = set()
    records = []
    for a, b in zip(bars[1:], bars[2:]):
        band = [w for w in words if a <= w["top"] < b]
        items = [w for w in band if w["x0"] < cuts[0]]
        group = _physical_lines(items, [], h)
        rows = _physical_lines([w for w in band if w["x0"] >= cuts[0]], cuts[1:], h)
        if (len(group) != 1 or len(rows) < 3 or not all(all(row) for row in rows)
                or any(abs(w["top"] + w["bottom"] - a - b) > h for w in items)):
            return None
        label = _row_text(group[0])[0]
        if label in labels or not any(c.isalpha() for c in label):
            return None
        labels.add(label)
        lines = [_row_text(row) for row in rows]
        keys = [line[0] for line in lines]
        boundaries = _row_boundaries(rows, a, b, h)
        if (not boundaries or len(set(keys)) != len(keys) or (sequence and sequence != keys)
                or not all(_VALUE.fullmatch(x) for line in lines for x in line[1:])):
            return None
        sequence = keys
        records.extend(rows)
        matrix.extend([label if i == 0 else "", *line] for i, line in enumerate(lines))
        boxes.append((left, a, cuts[0], b))
        boxes.extend((x, y, z, t) for y, t in zip(boundaries, boundaries[1:]) for x, z in zip(xs[1:], xs[2:]))
    if _continuing_readings(page, xs, bottom, h) or not all(_stable_column(col, h) for col in zip(*records)):
        return None
    return boxes, matrix
