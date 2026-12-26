"""Check the outer columns of native PDF grids against joined horizontal strokes."""
from __future__ import annotations

import re
from bisect import bisect_left, bisect_right
from collections import Counter

from .pdf_regions import caption_label, wide_glyph_gap


def _axis_values(table, axis):
    return sorted({v for cell in table["cells"] for v in cell["bbox"][axis::2]})


def _printed_rules(box, edges, axis):
    """Collect strokes spanning most of this table, ignoring remote page decorations."""
    low, high = box[1 - axis::2]
    spans = {}
    for e in edges:
        if e.get("orientation") != ("v" if not axis else "h"):
            continue
        x = e["top" if axis else "x0"]
        start, end = (e["x0"], e["x1"]) if axis else (e["top"], e["bottom"])
        if start < high and end > low:
            spans.setdefault(x, []).append((max(low, start), min(high, end)))
    rules = []
    for pos, intervals in spans.items():
        last, length = low, 0
        for start, end in sorted(intervals):
            length += max(0, end - max(last, start))
            last = max(last, end)
        if length >= .8 * (high - low):
            rules.append(pos)
    return sorted(rules)


def _displacements(table, edges):
    """A snapped rule should not be several points from its supporting ink."""
    result = {}
    for axis in (0, 1):
        marks = _axis_values(table, axis)
        lines = _printed_rules(table["bbox"], edges, axis)
        for x in marks:
            near = lines[bisect_left(lines, x - 8):bisect_right(lines, x + 8)]
            if near and not any(abs(p - x) <= 1.25 for p in near):
                free = [p for p in near if bisect_left(marks, p - 1) == bisect_right(marks, p + 1)]
                if free:
                    result[axis, x] = free
    return result


def _touches(cell, changes):
    return any(x in cell["bbox"][axis::2] for axis, x in changes)


def _corrected(before, after, changes):
    if (not after["cells"] or any(None in r for r in after["grid"])
            or len(before["cells"]) > len(after["cells"])):
        return None
    moves = []
    for axis in (0, 1):
        old, new = _axis_values(before, axis), _axis_values(after, axis)
        if len(old) != len(new):
            return None
        for a, b in zip(old, new):
            if not (printed := changes.get((axis, a))):
                if abs(a - b) > 1:
                    return None
                continue
            if abs(a - b) <= 1 or any(abs(b - p) > 1 for p in printed):
                return None
            moves.append({"axis": "xy"[axis], "from": a, "to": b})
    # A changed line can split merged cells, but may not lose print, bisect a
    # character or change a reading outside the two neighbouring rows/columns.
    def inventory(table):
        return Counter((g["x0"], g["top"], g["text"]) for c in table["cells"]
                       for g in c["raw_characters"] if g["text"].strip())

    if inventory(before) != inventory(after):
        return None
    for move in moves:
        low, high = ("x0", "x1") if move["axis"] == "x" else ("top", "bottom")
        if any(g[low] + .5 < move["to"] < g[high] - .5 and g["text"].strip()
               for c in after["cells"] for g in c["raw_characters"]):
            return None
    stable = {(c["row"], c["column"], c["rowspan"], c["colspan"], c["raw_text"]) for c in after["cells"]}
    if any((c["row"], c["column"], c["rowspan"], c["colspan"], c["raw_text"]) not in stable
           for c in before["cells"] if not _touches(c, changes)):
        return None
    return moves


def check_rule_positions(page, tables, extract):
    """Recheck only displaced lines. Never use page-wide tolerances to fix one local table."""
    if getattr(page, "rotation", 0):
        return
    alternatives = None
    for index, before in enumerate(tables):
        if (not before["cells"] or before["method"] != "pdfplumber_geometry"
                or not (changes := _displacements(before, page.edges))):
            continue
        if alternatives is None:
            alternatives = page.find_tables({"snap_x_tolerance": 1, "snap_y_tolerance": 1})
        matches = [t for t in alternatives if all(abs(x - y) <= 8 for x, y in zip(before["bbox"], t.bbox))]
        after = extract(matches[0], before["id"]) if len(matches) == 1 else None
        if after and (moves := _corrected(before, after, changes)):
            table = tables[index] = after
            table["rule_adjustments"] = moves
            changed = [("xy".index(m["axis"]), m["to"]) for m in moves]
            flag = "check_pdf_rule_shift"
        else:
            table, changed = before, changes
            flag = "check_pdf_rule_alignment"
        for cell in table["cells"]:
            if _touches(cell, changed):
                cell["status"] = "unresolved"
                cell.setdefault("review_flags", []).append(flag)


def _open_frame(table, edges):
    """Find repeated endpoints beyond the closed cells, even with a spanning heading."""
    a, b, c, d = table["bbox"]
    bars = [e for e in edges if e.get("orientation") == "h" and b - 1 <= e["top"] <= d + 1
            and e["x0"] <= a + 1 and e["x1"] >= c - 1]
    if len(bars) < 3:
        return None
    bars.sort(key=lambda e: e["top"])
    top, bottom = bars[0], bars[-1]
    x, y = top["x0"], top["x1"]
    if (abs(top["top"] - b) > 1 or abs(bottom["top"] - d) > 1
            or abs(bottom["x0"] - x) > 1 or abs(bottom["x1"] - y) > 1):
        return None
    sides = []
    if x <= a - 8:
        sides.append(x)
    if y >= c + 8:
        sides.append(y)
    if not sides:
        return None
    full = [e for e in bars if abs(e["x0"] - x) <= 1 and abs(e["x1"] - y) <= 1]
    if len(full) < 3:
        return None
    # Extra bars wholly inside a spanning heading need not reach the left edge.
    complete = all(
        abs(e["x0"] - x) <= 1 and abs(e["x1"] - y) <= 1
        for e in bars if e["top"] >= full[1]["top"] - 1)
    return [min(a, x), b, max(c, y), d], sides, complete


def _above(page, box):
    left, top, right, _ = box
    lines = [line for line in page.table_layout[0]
             if top - 36 <= line["bottom"] <= top + 1 and line["x1"] > left and line["x0"] < right]
    labels = [(line, name) for line in lines if (name := caption_label(line["text"]))]
    if len(labels) != 1:
        return None
    head, label = labels[0]
    if (not left - 6 <= head["x0"] < right or head["x1"] > right + 6
            or any(abs(line["x0"] - head["x0"]) > 4 or line["x1"] > right + 6
                   for line in lines if line["top"] > head["top"])):
        return None
    return {"bbox": box, "method": "caption_and_open_sides", "label": label,
            "label_bbox": [head[k] for k in ("x0", "top", "x1", "bottom")],
            "coordinates": "pdf_points_top_left", "status": "located_only"}


def _extends(page, before, after, box, sides):
    if (not after["cells"] or any(abs(u - v) > 1 for u, v in zip(box, after["bbox"]))
            or any(None in row for row in after["grid"])
            or len(before["grid"]) != len(after["grid"])
            or len(before["grid"][0]) + len(sides) != len(after["grid"][0])):
        return False
    # New outer edges must leave every already closed cell, including spans, intact.
    old = {(tuple(c["bbox"]), c["raw_text"]) for c in before["cells"]}
    new = {(tuple(c["bbox"]), c["raw_text"]) for c in after["cells"]}
    if not old <= new:
        return False
    left, top, right, bottom = box
    for w in page.extract_words():
        if top <= (w["top"] + w["bottom"]) / 2 < bottom and any(
                w["x0"] + 1 < edge < w["x1"] - 1 for edge in sides):
            return False
    for edge in sides:
        index = 0 if edge == left else -1
        if not all(row[index] and row[index].strip() for row in after["raw_matrix"][-2:]):
            return False
    for c in after["cells"]:
        if (tuple(c["bbox"]), c["raw_text"]) in old:
            continue
        chars = c["raw_characters"]
        if (not chars or Counter("".join(c["raw_text"].split())) !=
                Counter("".join("".join(g["text"].split()) for g in chars))
                or (c["colspan"] == 1 and wide_glyph_gap(chars))):
            return False
    return True


def check_open_sides(page, tables, edges, extract):
    """Only try a new grid for one captioned table, never bridge neighbouring panels."""
    if not edges or getattr(page, "rotation", 0):
        return []
    frames = []
    possible = {}
    guides = []
    for i, table in enumerate(tables):
        if (table["method"] != "pdfplumber_geometry" or not table["cells"]
                or not (item := _open_frame(table, edges))):
            continue
        box, sides, complete = item
        left, top, right, bottom = box
        if not (0 <= left < right <= page.width and 0 <= top < bottom <= page.height):
            continue
        if any(j != i and other["cells"] and min(other["bbox"][2], right) > max(other["bbox"][0], left)
               and min(other["bbox"][3], bottom) > max(other["bbox"][1], top)
               for j, other in enumerate(tables)):
            continue
        for cell in table["cells"]:
            cell["status"] = "unresolved"
            cell.setdefault("review_flags", []).append("check_pdf_frame_coverage")
        if not (region := _above(page, box)):
            continue
        frames.append(region)
        table["partial_region"] = region["label"]
        if complete and not table.get("rule_adjustments") and not any(
                "check_pdf_rule_alignment" in cell.get("review_flags", ()) for cell in table["cells"]):
            possible[i] = box, sides
            guides.extend(dict(object_type="line", x0=x, x1=x, top=top, bottom=bottom,
                               width=0, height=bottom - top, doctop=top) for x in sides)
    if not guides:
        return frames
    # One bounded second pass per page. The guides cover only the supported rows.
    candidates = page.find_tables({"explicit_vertical_lines": guides})
    for i, (box, sides) in possible.items():
        matches = [t for t in candidates if all(abs(a - b) <= 1 for a, b in zip(t.bbox, box))]
        if len(matches) != 1:
            continue
        before = tables[i]
        after = extract(matches[0], before["id"])
        if not _extends(page, before, after, box, sides):
            continue
        after.update({"layout_evidence": "horizontal_rule_endpoints", "inferred_sides": sides,
                      "original_bbox": before["bbox"]})
        for cell in after["cells"]:
            cell["status"] = "unresolved"
            cell.setdefault("review_flags", []).append("check_pdf_open_side")
            if any(x in sides for x in cell["bbox"][::2]):
                cell["span_evidence"] = "inferred_side"
        tables[i] = after
    return frames


def _separated(page, line, box):
    """A wide panel separator after a caption places the following grid in another panel."""
    left, top, right, _ = box
    return any(edge["orientation"] == "h" and line["bottom"] + 2 < edge["top"] < top - 3
               and edge["x0"] <= left + 5 and edge["x1"] >= right + 5
               for edge in page.edges)


def bind_below_labels(page, tables, frames):
    """A title below a closed grid must be adjacent, unique and outside other tables."""
    ruled = [t for t in tables if t["cells"] and t["method"] == "pdfplumber_geometry"]
    if not ruled or getattr(page, "rotation", 0):
        return
    lines = page.table_layout[0]
    labels = [(line, name) for line in lines if (name := caption_label(line["text"]))]
    if not 1 <= len(labels) <= 64:
        return
    boxes = [t["bbox"] for t in tables if t["cells"]] + [f["bbox"] for f in frames]
    assigned = []
    for table in sorted(ruled, key=lambda t: t["bbox"][1]):
        left, top, right, bottom = box = table["bbox"]
        for previous, prior in assigned:
            if _separated(page, previous, box):
                # The previous panel's caption may have landed within the
                # ordinary "above" search distance. Never attach it twice.
                if table.get("source_label") == prior and table.get("label_bbox", [None, None])[1] == previous["top"]:
                    for field in ("source_label", "label_bbox", "label_basis"):
                        table.pop(field, None)
                caption = (table.get("caption") or {}).get("raw_text", "")
                if caption and caption.splitlines()[0] == previous["text"]:
                    table["caption"] = None
        if table.get("source_label") or table.get("partial_region") or table.get("caption"):
            continue
        close = [(line, name) for line, name in labels if abs(line["x0"] - left) <= 5
                 and top - 36 < line["bottom"] and line["top"] <= bottom + 32
                 and not ((line, name) in assigned and _separated(page, line, box))]
        if len(close) != 1:
            continue
        line, name = close[0]
        if (not bottom <= line["top"] <= bottom + 18
                or not re.match(r"[.:：、–—-]", line["text"].strip()[len(name):])):
            continue
        if any(bottom <= other["top"] < line["top"] and other["x1"] > left and other["x0"] < right
               for other in lines):
            continue
        if any(b[0] < line["x1"] and b[2] > line["x0"] and b[3] > line["top"] and b[1] <= line["bottom"] + 48
               and not _separated(page, line, b) for b in boxes):
            continue
        table["source_label"] = name
        table["label_bbox"] = [line[k] for k in ("x0", "top", "x1", "bottom")]
        table["label_basis"] = "caption_below_ruled_table"
        assigned.append((line, name))
