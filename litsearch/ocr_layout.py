"""Geometry-only OCR grouping. Original tokens stay attached to every candidate."""
from __future__ import annotations

import math
import re
from bisect import bisect_left
from collections import Counter, defaultdict
from collections.abc import Iterator
from dataclasses import dataclass, replace
from itertools import pairwise
from statistics import median

from .ocr_symbols import SIMPLE_NUMBER as _SIMPLE_NUMBER, check_column_symbols, check_digit_shapes, check_symbols
from .pdf_regions import caption_label


@dataclass
class Span:
    words: list[dict]
    text: str
    bounds: tuple[int, int, int, int]
    dividers: tuple[dict, ...] = ()
    split_header: bool = False
    missing_unit: bool = False
    joined_row: bool = False
    preceding_words: tuple[dict, ...] = ()
    offset_header: bool = False
    possible_page_number: bool = False
    note_column: bool = False
    adjacent_prose: bool = False

    @classmethod
    def from_words(cls, words: list[dict]) -> Span:
        boxes = [word["bbox_pixels"] for word in words]
        return cls(words, " ".join(w["raw_text"] for w in words),
                   (min(b[0] for b in boxes), min(b[1] for b in boxes),
                    max(b[2] for b in boxes), max(b[3] for b in boxes)))

    @property
    def anchors(self) -> tuple[float, float, float]:
        x0, _, x1, _ = self.bounds
        return x0, (x0 + x1) / 2, x1


_CAPTION = re.compile(r"^(?:(?:table|tab\.?)\s+[a-z]?|表\s*)\d+\b", re.I)
_CONTENTS = re.compile(r"(?:(?:supplement(?:ary|al)\s+)?table\s+of\s+)?contents|(?:补充材料\s*)?目\s*录", re.I)
_CLIPPED_CONTENTS = re.compile(r"ontents|of\s+contents", re.I)
_OTHER_HEADING = re.compile(
    r"(?P<refs>references|bibliography|literature cited|参考文献)[:：]?|(?P<index>index|索引)|"
    r"(?P<plot>(?:figure|fig\.?|图)\s*(?:[a-z]?[0-9]{1,3}[a-z]?|[IVX]{1,6})(?:[.:\s、：].*)?)", re.I)
_HAN = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff]+")


def _adjacent_han(left: dict, right: dict) -> bool:
    if (not left.get("line") or left["line"] != right.get("line")
            or not _HAN.fullmatch(left["raw_text"]) or not _HAN.fullmatch(right["raw_text"])):
        return False
    a, b = left["bbox_pixels"], right["bbox_pixels"]
    height = min(a[3] - a[1], b[3] - b[1])
    overlap = min(a[3], b[3]) - max(a[1], b[1])
    # Engine boxes can overlap slightly. Keep a visible gap, nested boxes,
    # tokens on different baselines and all non-Han boundaries unchanged.
    return (height > 0 and overlap >= .75 * height and a[0] < b[0] and a[2] < b[2]
            and -.5 * height <= b[0] - a[2] <= .3 * height)


def ocr_cell_text(span: Span) -> str:
    """Omit only our own inserted spaces, after layout and numeric grouping."""
    words = span.words
    if (len(words) < 2 or not _HAN.search(span.text)
            or span.text != " ".join(w["raw_text"] for w in words)):
        return span.text
    parts = [words[0]["raw_text"]]
    for a, b in zip(words, words[1:]):
        if not _adjacent_han(a, b):
            parts.append(" ")
        parts.append(b["raw_text"])
    return "".join(parts)


def _midpoint(word: dict) -> float:
    box = word["bbox_pixels"]
    return (box[1] + box[3]) / 2


def _heading_fragment(row: list[dict], fragment: dict, height: float) -> bool:
    """Only recover a nearby unit or leading label on the same engine line."""
    token = fragment["raw_text"]
    unit = bool(_UNIT_LINE.fullmatch(token))
    if not fragment.get("line") or not (unit or token.isalpha()):
        return False
    if int(unit) + sum(bool(_UNIT_LINE.fullmatch(w["raw_text"])) for w in row) < 2:
        return False
    peers = [w for w in row if w.get("line") == fragment["line"]]
    if not peers or any(is_numeric_cell(w["raw_text"]) for w in peers):
        return False
    x, y, right, bottom = fragment["bbox_pixels"]
    if unit:
        neighbor = max((w["bbox_pixels"] for w in peers if w["bbox_pixels"][2] <= x),
                       key=lambda b: b[2], default=None)
        if not neighbor or x - neighbor[2] > height:
            return False
    else:
        neighbor = min(w["bbox_pixels"] for w in peers)
        if right >= neighbor[0] or not any(_UNIT_LINE.fullmatch(w["raw_text"]) for w in peers):
            return False
    overlap = min(bottom, neighbor[3]) - max(y, neighbor[1])
    return overlap >= .65 * min(bottom - y, neighbor[3] - neighbor[1])


def _visual_lines(words: list[dict], height: float, gap: float, *,
                  join_heading: bool = False) -> Iterator[tuple[float, list[Span]]]:
    # A single visual row can be distributed across Tesseract blocks. Group by
    # vertical position before looking for gaps. Use a fixed reference per line
    # so a diagonal trail of noise cannot join two adjacent rows.
    ordered = sorted(words, key=_midpoint)
    start = 0
    while start < len(ordered):
        y = _midpoint(ordered[start])
        end = start + 1
        while end < len(ordered) and _midpoint(ordered[end]) - y <= height * .65:
            end += 1
        # Permit one isolated header word just beyond the fixed cutoff. Never
        # extend the reference line or chain the exception across data rows.
        if (join_heading and end < len(ordered) and _midpoint(ordered[end]) - y <= height
                and (end + 1 == len(ordered) or _midpoint(ordered[end + 1]) - y > 1.3 * height)
                and _heading_fragment(ordered[start:end], ordered[end], height)):
            end += 1
        parts: list[list[dict]] = []
        for word in sorted(ordered[start:end], key=lambda w: w["bbox_pixels"][0]):
            if not parts or word["bbox_pixels"][0] - parts[-1][-1]["bbox_pixels"][2] > gap:
                parts.append([])
            parts[-1].append(word)
        yield y, [Span.from_words(part) for part in parts]
        start = end


def is_numeric_cell(text: str) -> bool:
    """A compact number, possibly with a short unit. Never rewrite the value."""
    return bool(len(text) < 80 and re.fullmatch(
        r"[\s(<>≈=≤≥~±+−-]*[.,]?\d[\d\s.,:%/×±+−–()\-]*[a-zA-Zµμ°%/]{0,5}[*†]?", text))


def _split_grid_strokes(lines: Iterator[tuple[float, list[Span]]], height: float) -> Iterator[tuple[float, list[Span]]]:
    """Split inline pipes only with repeated spatial and numerical support.

    A vertical line in a ruled scan sometimes becomes an OCR word between
    two values. An isolated pipe or a probability expression is not a rule.
    """
    materialized = list(lines)
    strokes = []
    for y, row in materialized:
        for span in row:
            for i, word in enumerate(span.words[1:-1], 1):
                if word["raw_text"] != "|":
                    continue
                x0, y0, x1, y1 = word["bbox_pixels"]
                left, right = span.words[i - 1], span.words[i + 1]
                if (y1 - y0 < 1.2 * height or x1 - x0 > .9 * height
                        or left["bbox_pixels"][2] > x0 or right["bbox_pixels"][0] < x1):
                    continue
                numeric = is_numeric_cell(left["raw_text"]) and is_numeric_cell(right["raw_text"])
                strokes.append(((x0 + x1) / 2, y, id(word), numeric))
    strokes.sort()
    allowed = set()
    start = 0
    while start < len(strokes):
        end = start + 1
        while end < len(strokes) and strokes[end][0] - strokes[start][0] <= .45 * height:
            end += 1
        column = sorted(strokes[start:end], key=lambda stroke: stroke[1])
        start = end
        first = 0
        for last in range(1, len(column) + 1):
            if last < len(column) and column[last][1] - column[last - 1][1] <= 5 * height:
                continue
            block = column[first:last]
            if len({s[1] for s in block}) >= 3 and sum(s[3] for s in block) >= 2:
                allowed.update(s[2] for s in block)
            first = last
    for y, row in materialized:
        result = []
        for span in row:
            cuts = [i for i, word in enumerate(span.words) if id(word) in allowed]
            if not cuts or any(b == a + 1 for a, b in zip(cuts, cuts[1:])):
                result.append(span)
                continue
            for a, b in zip([-1, *cuts], [*cuts, len(span.words)]):
                part = Span.from_words(span.words[a + 1:b])
                part.dividers = tuple(span.words[i] for i in (a, b) if 0 <= i < len(span.words))
                result.append(part)
        yield y, result


_UNIT_TOKEN = r"[a-zA-Z%µμ°][a-zA-Z%µμ°0-9./·⁻²³\-]{0,12}"
_UNIT_LINE = re.compile(rf"(?:\({_UNIT_TOKEN}\)|\[{_UNIT_TOKEN}\])")
_EMPTY_UNIT = re.compile(r"(?:\(\s*\)|\[\s*\])")
_UNIT_SUFFIX = re.compile(_UNIT_LINE.pattern + r"\s*$")
_UNIT_NOISE = re.compile(_UNIT_LINE.pattern + r"[ \t]*[-_~—–=]{1,4}|\((?:@[a-zA-Z]|[a-zA-Z]@)\)")


def join_header_units(rows: list[list[Span | None]]) -> list[list[Span | None]]:
    """Keep an unambiguous second header line out of the numbered data rows."""
    if len(rows) < 4 or len(rows[0]) < 3 or rows[1][0] is not None:
        return rows
    titles, units = rows[:2]
    if any(not s or is_numeric_cell(s.text) for s in titles):
        return rows
    readable = sum(1 for s in units[1:] if s and _UNIT_LINE.fullmatch(s.text))
    # One blank or empty pair of brackets can survive only if at least two
    # other units anchor the line. Never infer a unit from its neighbors.
    if (readable < max(2, len(units) - 2)
            or any(s and not (_UNIT_LINE.fullmatch(s.text) or _EMPTY_UNIT.fullmatch(s.text))
                   for s in units[1:])):
        return rows
    height = median(w["bbox_pixels"][3] - w["bbox_pixels"][1] for s in titles for w in s.words)
    merged = [titles[0]]
    for col, (title, unit) in enumerate(zip(titles[1:], units[1:]), 1):
        numbers = sum(1 for row in rows[2:] if row[col] and is_numeric_cell(row[col].text))
        if numbers < 2 or 2 * numbers < len(rows) - 2:
            return rows
        if unit is None:
            merged.append(replace(title, missing_unit=True))
            continue
        if (not -.35 * height <= unit.bounds[1] - title.bounds[3] <= 2 * height
                or not any(abs(x - y) <= height for x, y in zip(title.anchors, unit.anchors))):
            return rows
        cell = Span.from_words(title.words + unit.words)
        cell.text = title.text + "\n" + unit.text
        cell.dividers = title.dividers + unit.dividers
        cell.split_header = title.split_header or unit.split_header
        merged.append(cell)
    return [merged, *rows[2:]]


def _coincident_readings(grid: list[list[Span | None]], height: float) -> list[list[Span | None]]:
    """Reunite a row split by a slightly higher baseline in the other text column."""
    if len(grid) < 4 or len(grid[0]) < 3 or not any(None in row for row in grid):
        return grid

    def readings(row):
        return (row[0] and not _prose(row[0])
                and all(s and is_numeric_cell(s.text) for s in row[1:]))

    if sum(1 for row in grid if readings(row)) < 2:
        return grid
    result = []
    for row in grid:
        if (result and None in row and None in result[-1]
                and all((a is None) != (b is None) for a, b in zip(result[-1], row))):
            together = [a or b for a, b in zip(result[-1], row)]
            # Every cell must overlap in the same narrow horizontal band.
            # Disjoint columns alone are also typical of unrelated sparse rows.
            common = min(s.bounds[3] for s in together) - max(s.bounds[1] for s in together)
            centers = [(s.bounds[3] + s.bounds[1]) / 2 for s in together]
            if (common >= .6 * height and max(centers) - min(centers) <= .5 * height
                    and readings(together)):
                result[-1] = [replace(s, joined_row=True) for s in together]
                continue
        result.append(row)
    return result


def supported_caption(text: str) -> bool:
    """Extended label styles require separate line or measurement evidence."""
    if _CAPTION.match(text):
        return True
    label = caption_label(text)
    if not label:
        return False
    if any(ch.isdigit() for ch in label):
        return True
    numeral = label.split()[-1].upper()
    return bool(re.fullmatch(r"X{0,3}(?:IX|IV|V?I{0,3})", numeral))


def _separate_measurement_title(grid):
    """Keep a split title out of the row count of an independently detected table."""
    if len(grid) < 5 or not grid[0][0] or None not in grid[0] or None in grid[1]:
        return grid
    title = [s for s in grid[0] if s]
    if (len(title) != 2 or not supported_caption(" ".join(s.text for s in title))
            or any(is_numeric_cell(s.text) for s in title + grid[1])
            or sum(bool(_UNIT_SUFFIX.search(s.text)) for s in grid[1][1:]) < 2
            or sum(sum(bool(s and is_numeric_cell(s.text)) for s in row[1:]) >= 2
                   for row in grid[2:]) < 3):
        return grid
    words = tuple(w for s in title for w in s.words)
    grid[1][0] = replace(grid[1][0], preceding_words=words)
    return grid[1:]


def _separate_caption(grid: list[list[Span | None]]) -> list[list[Span | None]]:
    """Separate one broken caption sentence above a full two-line header."""
    if len(grid) < 5 or None not in grid[0] or not grid[0][0]:
        return grid
    fragments = [s for s in grid[0] if s]
    if (len(fragments) < 2 or not fragments[-1].text.endswith((".", "?", "!", "。"))
            or sum(len(s.words) for s in fragments) < 5 or any(is_numeric_cell(s.text) for s in fragments)):
        return grid
    body = grid[1:]
    if join_header_units(body) is body:
        return grid
    words = tuple(w for s in fragments for w in s.words)
    body[0][0] = replace(body[0][0], preceding_words=words)
    return body


def _damaged_decimal(span: Span) -> bool:
    """An isolated reading can lose punctuation or turn into a short token."""
    if len(span.words) != 1:
        return False
    return bool(re.fullmatch(r"\d{1,5}[:;]\d{1,4}|\d{3,8}", span.text)
                or (span.words[0].get("confidence", 100) < 60 and re.fullmatch(r"[a-zA-Z]{2,6}", span.text)))


def _ends_in_unit(words, count: int) -> bool:
    """The OCR may return a title and its parenthesized unit as one token."""
    last = words[count - 1]["raw_text"]
    return bool((count > 1 and _UNIT_LINE.fullmatch(last) and words[count - 2]["raw_text"][:1].isalpha())
                or re.fullmatch(r"[^\W\d_]{2,32}" + _UNIT_LINE.pattern, last))


def _close_columns(rows: list[list[Span]], height: float) -> list[list[Span]] | None:
    """Recover one narrow gutter only when a unit label and decimal columns agree."""
    if len(rows) < 4:
        return None
    guides = []
    for span in rows[0]:
        for index in range(1, len(span.words)):
            left, right = span.words[index - 1:index + 1]
            x0, x1 = left["bbox_pixels"][2], right["bbox_pixels"][0]
            if x1 - x0 >= height and _ends_in_unit(span.words, index) and right["raw_text"][:1].isalpha():
                guides.append((x0, x1))
    # Gaps very near the grouping threshold can separate the two headings
    # while the same columns of right/left-aligned readings are joined below.
    if not guides:
        for left, right in zip(rows[0], rows[0][1:]):
            x0, x1 = left.bounds[2], right.bounds[0]
            if (_ends_in_unit(left.words, len(left.words)) and right.text[:1].isalpha()
                    and not left.dividers and not right.dividers and height <= x1 - x0 <= 2.3 * height):
                guides.append((x0, x1))
    if len(guides) != 1:
        return None

    x0, x1 = guides[0]
    center = (x0 + x1) / 2
    proposed = []
    paired = 0
    damaged = 0
    changed = False
    for i, row in enumerate(rows):
        result = []
        for span in row:
            if not span.bounds[0] < center < span.bounds[2]:
                result.append(span)
                continue
            if span.dividers:
                return None
            cut = next((j for j, w in enumerate(span.words) if w["bbox_pixels"][0] >= center), None)
            if not cut:
                return None
            a, b = Span.from_words(span.words[:cut]), Span.from_words(span.words[cut:])
            if (b.bounds[0] - a.bounds[2] < height or abs(a.bounds[2] - x0) > .5 * height
                    or abs(b.bounds[0] - x1) > .5 * height):
                return None
            changed = True
            result.extend((a, b))
        if i:
            # Some rows were already separate. Require the same two inner
            # edges on at least three rows. Never split a range or ± term.
            for a, b in zip(result, result[1:]):
                if (abs(a.bounds[2] - x0) <= .5 * height and abs(b.bounds[0] - x1) <= .5 * height):
                    unclear = [v for v in (a, b) if not re.fullmatch(
                        r"[−-]?\d+[.,]\d+(?:\s*" + _UNIT_TOKEN + ")?", v.text)]
                    if not unclear:
                        paired += 1
                    elif len(unclear) == 1 and _damaged_decimal(unclear[0]):
                        damaged += 1
                    else:
                        return None
                    break
        proposed.append(result)
    if not changed or paired < 3 or paired * 4 < 3 * (len(rows) - 1):
        return None
    if damaged:
        # An OCR error should not collapse two columns and shift the
        # readings to their right. Require separately printed units at both
        # edges and many intact pairs. Never invent a digit or a separator.
        headings = [s for s in proposed[0] if s.bounds[2] == x0 or s.bounds[0] == x1]
        if (len(headings) != 2 or not all(_UNIT_SUFFIX.search(s.text) for s in headings)
                or damaged > 2 or paired < max(5, 4 * damaged)):
            return None
    proposed[0] = [replace(s, split_header=True) if s.bounds[2] == x0 or s.bounds[0] == x1 else s
                   for s in proposed[0]]
    return proposed


def _split_decimal(tokens: list[dict]) -> bool:
    """Avoid inserting a space *inside* tightly adjacent decimal fragments."""
    if len(tokens) != 2 and not (len(tokens) == 3 and re.fullmatch(_UNIT_TOKEN, tokens[2]["raw_text"])):
        return False
    left, right = tokens[:2]
    if not (re.fullmatch(r"[+−-]?\d{1,12}[.,]", left["raw_text"])
            and re.fullmatch(r"\d{1,8}", right["raw_text"])):
        return False
    a, b = left["bbox_pixels"], right["bbox_pixels"]
    height = min(a[3] - a[1], b[3] - b[1])
    overlap = min(a[3], b[3]) - max(a[1], b[1])
    return height > 0 and overlap >= .7 * height and 0 <= b[0] - a[2] <= .7 * height


def _starts_with_readings(row) -> bool:
    complete = damaged = 0
    decimal = r"\d+[.,] *\d+"
    for value in row:
        if not value or len(value) >= 80:
            continue
        if re.fullmatch(rf"[+−-]?{decimal}[^\d\r\n]{{1,8}}{decimal}", value):
            complete += 1
        elif re.fullmatch(rf"[+−-]?(?:{decimal}\s*[+±=−-]\s*\d{{2,6}}|\d{{2,6}}\s*[+±=−-]\s*{decimal})", value):
            damaged += 1
    return complete >= 2 or (complete == 1 and damaged > 0)


def _warn_about_split_rows(table: dict) -> None:
    """Flag two incomplete lines in the same band, without joining competing readings."""
    rows = table["raw_matrix"]
    if len(rows) < 4 or len(rows[0]) < 3 or table.get("rule_evidence"):
        return
    pairs = [i for i in range(1, len(rows) - 1)
             if None in rows[i] and None in rows[i + 1]
             and bool(rows[i][0]) != bool(rows[i + 1][0])]
    if not pairs:
        return
    centers = defaultdict(list)
    heights = []
    for cell in table["cells"]:
        _, top, _, bottom = cell["bbox"]
        centers[cell["row"]].append((top + bottom) / 2)
        heights.append(bottom - top)
    height = median(heights)
    for i in pairs:
        if (centers[i] and centers[i + 1]
                and abs(median(centers[i]) - median(centers[i + 1])) <= .75 * height):
            for cell in table["cells"]:
                if cell["row"] >= i:
                    cell["review_flags"].append("check_row_boundary")
            return

def _uncertain_unit_row(row: list[str | None]) -> bool:
    """Recognise a possible unit band without interpreting any damaged text."""
    if row[0] and not _UNIT_LINE.fullmatch(row[0]):
        return False
    readable = sum(bool(s and _UNIT_LINE.fullmatch(s)) for s in row)
    if readable >= 2:
        return True
    # A narrow three-column table can have just one intact unit and
    # one short bracket fragment. Never use a bare number as the anchor.
    return (len(row) == 3 and not row[0] and readable == 1 and all(row[1:])
            and all(_UNIT_LINE.fullmatch(s) or (len(s) <= 6 and re.search(r"[\[\]()]", s))
                    for s in row[1:]))


def _warn_about_header(table: dict) -> None:
    rows = table["raw_matrix"]
    # A page break or an unreadable title can leave only measurements at the
    # top of a fragment. Keep their positions, but question its row numbering.
    if rows and _starts_with_readings(rows[0]):
        for cell in table["cells"]:
            cell["review_flags"].append("check_row_origin")
        return
    if len(rows) < 3:
        return
    if table.get("rule_evidence", {}).get("column_cuts"):
        # Readings in the unit row can be missing or damaged even when
        # independent column rules establish the rest of the grid.
        titles = rows[0][1:]
        if len(titles) >= 3 and all(titles):
            absent = [i for i, text in enumerate(titles, 1)
                      if "\n" not in text or not _UNIT_LINE.fullmatch(text.rsplit("\n", 1)[1])]
            if len(titles) - len(absent) < 2:
                return
            for cell in table["cells"]:
                if cell["row"] or cell["column"] not in absent or "check_header_overlap" in cell["review_flags"]:
                    continue
                text = cell["raw_text"]
                if len(absent) == 1 and not re.search(r"[\[\]()]", text):
                    cell["review_flags"].append("check_missing_unit")
                elif re.search(r"\n(?:\(\d[A-Za-z]?\)|\[\d[A-Za-z]?\])$", text):
                    cell["review_flags"].append("check_unit_shape")
                elif "\n" in text and _UNIT_NOISE.fullmatch(text.rsplit("\n", 1)[1]):
                    cell["review_flags"].append("check_unit_noise")
        return
    # A damaged unit or a missing heading can prevent a safe merge. The
    # ambiguous line stays literal and all subsequent row numbers need review.
    # A tilted scan can also lose the entire label column, leaving
    # a unit in the first slot. In either case preserve the raw grid.
    if len(rows) >= 4 and _uncertain_unit_row(rows[1]):
        for cell in table["cells"]:
            cell["review_flags"].append("check_row_origin")
        return
    # Two fragmentary, almost illegible header lines make every displayed
    # row number uncertain even when the readings themselves look reliable.
    if (len(rows) >= 4 and all(None in row for row in rows[:2])
            and all(not s or not is_numeric_cell(s) for row in rows[:2] for s in row)):
        initial = [c for c in table["cells"] if c["row"] < 2]
        if sum(c["minimum_word_confidence"] < 60 for c in initial) >= .75 * len(initial):
            for cell in table["cells"]:
                cell["review_flags"].append("check_row_origin")


# Advisory threshold only. This does not change the configured low-confidence cutoff.
WEAK_NUMBER_CONFIDENCE = 80


def _column_outliers(numeric: list[tuple[dict, re.Match]]) -> None:
    """Triage a weak digit or lost decimal place without inferring a value."""
    if len(numeric) < 4:
        return
    clear = sum(c["minimum_word_confidence"] >= 90 for c, _ in numeric)
    if clear >= 3 and 2 * clear >= len(numeric):
        for cell, _ in numeric:
            if not cell["review_flags"] and cell["minimum_word_confidence"] < WEAK_NUMBER_CONFIDENCE:
                cell["review_flags"].append("check_column_confidence")
    # Only compare decimals printed in the same unit and convention. A single
    # shorter fraction may be legitimate rounding. Never pad it with zeros.
    if len({m["unit"] for _, m in numeric}) != 1:
        return
    marks = {ch for _, m in numeric for ch in ".," if ch in m["number"]}
    if len(marks) != 1:
        return
    mark = marks.pop()
    places = [len(m["number"].partition(mark)[2]) for _, m in numeric]
    common, count = Counter(places).most_common(1)[0]
    if count == len(places) - 1 and 0 < min(places) < common:
        numeric[places.index(min(places))][0]["review_flags"].append("check_decimal_places")


def _decimal_places(cells: list[dict]) -> int | None:
    if cells[0]["row"] or not _UNIT_SUFFIX.search(cells[0]["raw_text"]):
        return None
    places = [len(m[1]) for c in cells[1:] if
              (m := re.fullmatch(r"[+−-]?\d+[.,](\d+)", c["raw_text"].strip()))]
    if len(places) >= 2 and len(set(places)) == 1 and 2 * len(places) >= len(cells) - 1:
        return places[0]
    return None


def _measurement_precision(columns: dict[int, list[dict]]) -> set[int]:
    """Require agreement from multiple independently labelled measurements."""
    precision = Counter(n for cells in columns.values() if (n := _decimal_places(cells)))
    return {n for n, support in precision.items() if support >= 2}


def _warn_about_isolated_separator(cells: list[dict], precision: set[int]) -> None:
    """A scan can turn the decimal point into a colon in a short column."""
    places = _decimal_places(cells)
    if places not in precision:
        return
    if re.search(r"\b(?:time|clock|duration|ratio|hh[: ]mm)\b|时间|时刻|时长|比例|比值",
                 cells[0]["raw_text"], re.IGNORECASE):
        return
    suspects = [(cell, len(match[1])) for cell in cells[1:] if
                (match := re.fullmatch(r"[+−-]?\d+[:;：；](\d+)", cell["raw_text"].strip()))]
    if len(suspects) == 1:
        cell, width = suspects[0]
        if width == places:
            cell["review_flags"].append("check_number_format")


def _digit_box(image, cell):
    """Bound pixel work to a single, short unsigned number."""
    text = cell["raw_text"]
    if image is None or len(cell["word_records"]) != 1 or not re.fullmatch(r"\d{3,6}", text):
        return None
    left, top, right, bottom = cell["bbox"]
    width, height = right - left, bottom - top
    if (not (7 <= height <= 96 and 3 * len(text) <= width <= 6 * height)
            or min(left, top) < 0 or right > image.width or bottom > image.height):
        return None
    return width, height


def _compact_integer(image, cell: dict, decimals: list[dict]) -> bool:
    """A narrow, evenly spaced integer can contradict a weak cross-column hint."""
    if not decimals or cell["minimum_word_confidence"] < 90:
        return False
    size = _digit_box(image, cell)
    if not size:
        return False
    width, height = size
    text = cell["raw_text"]
    # Compare only unsigned readings of the same size and digit count.
    pitch = width / len(text)
    for peer in decimals:
        x0, y0, x1, y1 = peer["bbox"]
        ref = peer["raw_text"]
        if (len(ref) != len(text) + 1 or not re.fullmatch(r"\d+[.,]\d+", ref)
                or not .8 * height <= y1 - y0 <= 1.25 * height
                or x1 - x0 - width < max(2, .25 * pitch)):
            return False
    # A missing dot can leave a space between two digits. Keep the hint
    # unless the scan shows exactly one evenly spaced band per digit.
    with image.crop(cell["bbox"]) as region, region.convert("L") as gray:
        dark, light = gray.getextrema()
        if light - dark < 72:
            return False
        with gray.point(lambda p: 255 if p < dark + .55 * (light - dark) else 0) as mask:
            columns, _ = mask.getprojection()
    bands = list(re.finditer(b"\x01+", bytes(columns)))
    return (len(bands) == len(text)
            and all(b.start() - a.end() <= .45 * pitch for a, b in zip(bands, bands[1:])))


def _separator_trace(image, cell, places) -> str | None:
    """Look for an isolated low mark or a faint mark in a wider digit gap."""
    size = _digit_box(image, cell)
    if not size:
        return None
    width, height = size
    count = len(cell["raw_text"])
    offset = count - places
    if offset <= 0:
        return None
    with image.crop(cell["bbox"]) as region, region.convert("L") as gray:
        dark, light = gray.getextrema()
        if light - dark < 72:
            return None
        with gray.point(lambda p: 255 if p < dark + .55 * (light - dark) else 0) as mask:
            columns, _ = mask.getprojection()
            bands = [m.span() for m in re.finditer(b"\x01+", bytes(columns))]
            if len(bands) == count + 1:
                a, b = bands[offset]
                with mask.crop((a, 0, b, height)) as mark:
                    if b - a <= .35 * height and mark.getbbox()[1] >= .6 * height:
                        return "low_mark_between_digits"
        if len(bands) != count:
            return None
        start, end = bands[offset - 1][1], bands[offset][0]
        gap = end - start
        gaps = [b[0] - a[1] for a, b in pairwise(bands)]
        other = median(v for i, v in enumerate(gaps, 1) if i != offset)
        if gap < max(.4 * width / count, 1.5 * other):
            return None
        wide = gap >= other + .25 * height
        # A whole digit could fit in this space. Even if no punctuation
        # survives, the token may span two separate printed values.
        if wide and gap >= width / count:
            return "wide_gap_between_digits"
        # Two narrow glyphs (e.g. 11) can leave a wide gap despite normal
        # spacing. A larger centre-to-centre distance at the expected place
        # also supports checking a faint mark on a compressed scan.
        contrast = .12 if wide else None
        if gap == max(gaps):
            pitch = [(sum(b) - sum(a)) / 2 for a, b in pairwise(bands)]
            usual = median(v for i, v in enumerate(pitch, 1) if i != offset)
            if pitch[offset - 1] >= 1.3 * usual:
                contrast = .08
            elif not wide and pitch[offset - 1] >= 1.2 * usual:
                contrast = .2
        if contrast is None:
            return None
        # Exclude the dark edges of the neighbouring digits. Compare the
        # lower part of the gap with the paper directly above it.
        pixels = gray.load()
        pad = max(1, round(.18 * gap))
        for x in range(start + pad, end - pad):
            paper = median(pixels[x, y] for y in range(height // 2))
            ink = min(pixels[x, y] for y in range(round(.58 * height), height))
            if paper - ink >= contrast * (light - dark):
                return "faint_mark_in_digit_gap"
    return None


def _token_gap_trace(image, cell, places) -> str | None:
    """A space can be intentional digit grouping. Require a low mark in the scan."""
    words = cell["word_records"]
    if len(words) != 2 or not re.fullmatch(r"[+−-]?\d{1,6}", words[0]["raw_text"]):
        return None
    if len(words[1]["raw_text"]) != places or not words[1]["raw_text"].isdecimal():
        return None
    left, top, start, bottom = words[0]["bbox_pixels"]
    end, y, right, last = words[1]["bbox_pixels"]
    gap = end - start
    height = max(bottom - top, last - y)
    # A comma can descend below both digit boxes. Stay close to the baseline
    # and exclude the edges of the digits on either side of the gap.
    base = max(bottom, last)
    low = base + 1 + round(.27 * height)
    if (not (7 <= height <= 96 and 2 <= gap <= height and 0 < right - left <= 10 * height)
            or abs(bottom - last) > .35 * height or abs(top - y) > .35 * height
            or not (0 <= left < start < end < right <= image.width)
            or min(top, y) < 0 or low > image.height):
        return None
    with image.crop((left, base - height, right, low)) as region, region.convert("L") as gray:
        dark, light = gray.getextrema()
        if light - dark < 72:
            return None
        pixels = gray.load()
        # Compare a two-by-two patch to the paper above it. An isolated
        # light speck in a genuine grouping space is often compression noise.
        pad = min(round(.2 * gap), (gap - 2) // 2)
        split = round(.62 * height)
        previous = None
        for x in range(start + pad - left, end - pad - left):
            paper = median(pixels[x, yy] for yy in range(round(.2 * height), split))
            column = [paper - pixels[x, yy] for yy in range(split, gray.height)]
            if previous is not None:
                sums = [a + b for a, b in zip(previous, column)]
                if any(a + b >= 4 * .05 * (light - dark) for a, b in pairwise(sums)):
                    return "low_mark_between_tokens"
            previous = column
    return None


def _warn_about_separator_traces(cells, image):
    if image is None or len(cells) < 3:
        return
    if len(cells) == 3 and (cells[0]["row"] or not _UNIT_SUFFIX.search(cells[0]["raw_text"])):
        return
    places = {len(m[1]) for c in cells if c["row"] and len(c["raw_text"]) < 40
              and (m := re.fullmatch(r"\d+[.,]\s*(\d{1,3})", c["raw_text"]))}
    if len(places) != 1:
        return
    precision = places.pop()
    for cell in cells:
        if not cell["row"] or "check_decimal_separator" in cell["review_flags"]:
            continue
        if observation := (_separator_trace(image, cell, precision) or _token_gap_trace(image, cell, precision)):
            cell["review_flags"].append("check_decimal_separator")
            cell["separator_evidence"] = {"observation": observation, "peer_decimal_places": precision}


def mark_review_items(table: dict, min_confidence: float, *, gaps: list[dict] | None = None,
                      image=None, row_gaps=()) -> None:
    """Spot potential transcription errors, without modifying or inferring values."""
    columns: dict[int, list[dict]] = defaultdict(list)
    evidence = table.get("rule_evidence", {})
    unresolved = {col for item in evidence.get("unassigned_header", ()) for col in item["columns"]}
    uncertain = {(item["row"], item["column"]) for item in evidence.get("uncertain_readings", ())}
    if single := evidence.get("uncertain_reading"):
        uncertain.add((single["row"], single["column"]))
    near_gap = {gap["before_column"] - offset for gap in gaps or ()
                if not gap.get("edge") and not gap.get("after_reading") for offset in (0, 1)}
    tails = {(row, gap["before_column"] - 1) for gap in gaps or ()
             if gap.get("after_reading") for row in gap["support_rows"]}
    left_edge = any(gap.get("edge") == "left" for gap in gaps or ())
    right_edge = {gap["before_column"] - 1 for gap in gaps or () if gap.get("edge") == "right"}
    first_gap = min((gap["before_row"] for gap in row_gaps), default=None)
    for cell in table["cells"]:
        minimum = min(w["confidence"] for w in cell["word_records"])
        cell["minimum_word_confidence"] = minimum
        cell["review_flags"] = ["low_confidence"] if minimum < min_confidence else []
        if (cell["row"], cell["column"]) in uncertain:
            cell["review_flags"].append("check_numeric_reading")
        if cell.get("divider_records"):
            cell["review_flags"].append("check_column_divider")
        if cell.get("split_header"):
            cell["review_flags"].append("check_column_split")
        if cell.get("possible_page_number"):
            cell["review_flags"].append("check_ocr_page_number")
        if cell.get("note_column"):
            cell["review_flags"].append("check_note_column")
        if cell.get("adjacent_prose"):
            cell["review_flags"].append("check_adjacent_prose")
        if cell.get("offset_header"):
            cell["review_flags"].append("check_header_alignment")
        if cell.get("missing_unit"):
            cell["review_flags"].append("check_missing_unit")
        if cell.get("joined_row"):
            cell["review_flags"].append("check_row_join")
        if first_gap is not None and cell["row"] >= first_gap:
            cell["review_flags"].append("check_row_gap")
        if table.get("preceding_words") and cell["row"] == 0 and cell["column"] == 0:
            cell["review_flags"].append("check_caption_boundary")
        if cell["row"] == 0 and cell["column"] in unresolved:
            cell["review_flags"].append("check_header_overlap")
        if cell["column"] in near_gap:
            cell["review_flags"].append("check_unassigned_ink")
        if (cell["row"], cell["column"]) in tails:
            cell["review_flags"].append("check_reading_tail")
        if left_edge:
            # An omitted leading column can change every column index.
            cell["review_flags"].append("check_left_edge")
        if cell["column"] in right_edge:
            cell["review_flags"].append("check_right_edge")
        text = cell["raw_text"]
        if cell["row"] == 0 and _EMPTY_UNIT.fullmatch(text.rsplit("\n", 1)[-1]):
            cell["review_flags"].append("check_empty_unit")
        if cell["row"] == 0 and any(text.count(a) != text.count(b) for a, b in ("()", "[]", "（）", "【】")):
            cell["review_flags"].append("check_header_brackets")
        if "\n" in text:
            cell["review_flags"].append("check_wrapped_label" if cell["row"] and not cell["column"]
                                        else "check_wrapped_cell")
        check_symbols(cell, image)
        if _split_decimal(cell["word_records"]):
            cell["review_flags"].append("check_split_decimal")
            if text.startswith("".join(w["raw_text"] for w in cell["word_records"][:2])):
                cell["text_reconstruction"] = "Adjacent decimal fragments joined without a space; inspect word_records"
        elif (re.fullmatch(r"[+−-]?\d+[.,](?:\s+\d+)?(?:\s*[A-Za-z]{1,8})?", text)
              or re.fullmatch(r"[+−-]?\d+[:;]\d+[:;]", text)
              or (cell["row"] and cell["column"] and len(text) < 80
                  and re.fullmatch(r"[+−-]?\d+(?:\s+[.,]\s+|[:;)][.,]\s*|%\s+|[.,]\s+\d+\s+)\d+", text))):
            cell["review_flags"].append("check_number_format")
        columns[cell["column"]].append(cell)
    precision = _measurement_precision(columns)
    for cells in columns.values():
        check_column_symbols(cells)
        numeric = []
        for cell in cells:
            value = cell["raw_text"].strip()
            match = _SIMPLE_NUMBER.fullmatch(value) if len(value) < 80 else None
            if match:
                numeric.append((cell, match))
        if len(numeric) == 2 and precision:
            _warn_about_isolated_separator(cells, precision)
        if len(numeric) < 3 or 2 * len(numeric) < len(cells):
            continue
        decimals = sum(not m["number"].isdecimal() for _, m in numeric)
        separators = Counter(ch for _, m in numeric for ch in m["number"] if ch in ".,")
        signs = sum(bool(m["sign"]) for _, m in numeric)
        pluses = sum(m["sign"] == "+" for _, m in numeric)
        # Faint scans can lose punctuation in several rows at once. Require
        # multiple examples and a minimum share to avoid a one-off exception
        # flagging an entire column. These hints never alter the OCR tokens.
        repeated_decimals = decimals >= 3 and 3 * decimals >= len(numeric)
        repeated_pluses = pluses >= 2 and 4 * pluses >= len(numeric)
        unit_spellings: dict[str, set[str]] = defaultdict(set)
        for _, m in numeric:
            if m["unit"]:
                unit_spellings[m["unit"].casefold()].add(m["unit"])
        heading = cells[0]["raw_text"] if cells[0]["row"] == 0 else ""
        for unit in re.findall(r"[(\[]([a-zA-Z%µμ°][a-zA-Z%µμ°0-9./\-]{0,12})[)\]]", heading):
            unit_spellings[unit.casefold()].add(unit)
        # When most separators have disappeared, require the surviving readings
        # to match the precision of two independently labelled columns.
        widths = set()
        peers = []
        if 1 <= decimals <= 2 and len(numeric) >= 4 and precision and _UNIT_SUFFIX.search(heading):
            peers = [c for c, m in numeric if not m["number"].isdecimal()]
            parts = [re.split(r"[.,]", m["number"]) for _, m in numeric if not m["number"].isdecimal()]
            places = {len(fraction) for _, fraction in parts}
            if len(places) == 1 and places <= precision:
                widths = {len(whole) + len(fraction) for whole, fraction in parts}
        for cell, m in numeric:
            if m["number"].isdecimal() and (2 * decimals >= len(numeric)
                                             or (repeated_decimals and len(m["number"]) >= 2)
                                             or (len(m["number"]) >= 3 and len(m["number"]) in widths
                                                 and not _compact_integer(image, cell, peers))):
                cell["review_flags"].append("check_decimal_separator")
            # A repeated convention in a mixed-locale column is weak evidence.
            # Only highlight an isolated exception to at least three peers.
            if decimals >= 4 and any(n == 1 and ch in m["number"] for ch, n in separators.items()):
                cell["review_flags"].append("check_mixed_separator")
            if (2 * signs >= len(numeric) or repeated_pluses) and not m["sign"]:
                cell["review_flags"].append("check_sign")
            if m["unit"] and len(unit_spellings[m["unit"].casefold()]) > 1:
                cell["review_flags"].append("check_unit_case")
        _column_outliers(numeric)
        numeric_positions = {cell["row"] for cell, _ in numeric}
        for cell in cells:
            # A lost decimal and badly read digits can leave only letters.
            # Keep even an apparent status code verbatim, never guess digits.
            if (cell["row"] > 0 and heading and decimals >= 3
                    and (len(numeric) == len(cells) - 2 or (cells[0].get("split_header")
                                                           and cell["minimum_word_confidence"] < 60))
                    and cell["row"] not in numeric_positions
                    and re.fullmatch(r"[A-Za-z]{2,6}[.?]?", cell["raw_text"].strip())
                    and "check_numeric_reading" not in cell["review_flags"]):
                cell["review_flags"].append("check_numeric_reading")
            if (cell["row"] > 0 and cell["row"] not in numeric_positions
                    and "check_number_format" not in cell["review_flags"]
                    and "check_numeric_reading" not in cell["review_flags"]
                    and (re.search(r"\d", cell["raw_text"]) or re.fullmatch(r"[BOIoSl]", cell["raw_text"]))):
                cell["review_flags"].append("check_number_format")
    for cells in columns.values():
        _warn_about_separator_traces(cells, image)
    check_digit_shapes(table["cells"], image)
    _warn_about_header(table)
    _warn_about_split_rows(table)
    if table.get("partial_region"):
        for cell in table["cells"]:
            cell["review_flags"].append("check_table_fragment")
    _review_summary(table)


def _review_summary(table: dict) -> None:
    counts = Counter(flag for cell in table["cells"] for flag in cell["review_flags"])
    table["review_summary"] = {
        "flagged_cells": sum(bool(c["review_flags"]) for c in table["cells"]),
        "by_reason": dict(counts),
        "unassigned_slots": sum(v is None for row in table["grid"] for v in row),
    }


def mark_selected_area(table: dict) -> None:
    """Keep the selection warning on the first cell and in OCR flag counts."""
    if table.get("cells"):
        first_cell = table["cells"][0]
        first_cell.setdefault("review_flags", []).append("check_selected_area")
        first_cell["status"] = "unresolved"
        if "review_summary" in table:
            _review_summary(table)


def rotated_box(box, degrees, source, target):
    """Enclose all four corners after a centered counterclockwise PIL rotation."""
    radians = math.radians(degrees)
    sn, cs = math.sin(radians), math.cos(radians)
    a, b, c, d = box
    corners = [(x - source[0] / 2, y - source[1] / 2) for x in (a, c) for y in (b, d)]
    xs = [target[0] / 2 + x * cs + y * sn for x, y in corners]
    ys = [target[1] / 2 + y * cs - x * sn for x, y in corners]
    values = (math.floor(min(xs)), math.floor(min(ys)), math.ceil(max(xs)), math.ceil(max(ys)))
    return [min(target[i % 2], max(0, v)) for i, v in enumerate(values)]


def page_box(box, reading: dict):
    """Undo the check rotation before applying a crop offset in original page pixels."""
    if not box:
        return box
    turn = reading.get("deskew", {})
    if turn.get("status") == "applied":
        box = rotated_box(box, -turn["degrees_ccw"], reading["image_size_pixels"], turn["source_size_pixels"])
    if not reading.get("region"):
        return box
    dx, dy = reading["region"]["origin_pixels"]
    return [x + delta for x, delta in zip(box, (dx, dy, dx, dy))]


def page_size(reading: dict):
    return (reading.get("region", {}).get("page_size_pixels")
            or reading.get("deskew", {}).get("source_size_pixels") or reading["image_size_pixels"])


def _same_region(a, b, size_a, size_b) -> bool:
    """Require overlap along both axes, even for cells with the same index."""
    for i in (0, 1):
        # Cross-multiply to avoid rounding pixel coordinates at a new DPI.
        left, right = a[i] * size_b[i], a[i + 2] * size_b[i]
        start, end = b[i] * size_a[i], b[i + 2] * size_a[i]
        overlap = min(right, end) - max(left, start)
        if overlap <= 0 or 5 * overlap < 3 * max(right - left, end - start):
            return False
    return True


def _other_reading_shows_contents(reading: dict, other: dict) -> bool:
    """An isolated heading may survive only at the DPI that missed the grid."""
    tables = reading["table_candidates"]
    if len(tables) != 1 or other["table_candidates"] or not other.get("words"):
        return False
    table = tables[0]
    if table.get("method") != "ocr_aligned_rows_heuristic" or len(table["grid"]) < 4:
        return False
    if any(len(row) != 3 or not all(row) for row in table["grid"]):
        return False
    spans = {c["id"]: Span.from_words(c["word_records"]) for c in table["cells"]}
    grid = [[spans[key] for key in row] for row in table["grid"]]
    height = median(s.bounds[3] - s.bounds[1] for s in spans.values())
    left, top = grid[0][0].bounds[:2]
    right = max(r[-1].bounds[2] for r in grid)
    # Both OCR passes can use a crop. Compare in page coordinates before
    # projecting the heading back to the grid's coordinate system.
    width, depth = page_size(reading)
    w, h = page_size(other)
    x0, y0 = reading.get("region", {}).get("origin_pixels", (0, 0))
    turn = reading.get("deskew", {})
    above = []
    for word in other["words"]:
        if not word["raw_text"].strip():
            continue
        a, b, c, d = page_box(word["bbox_pixels"], other)
        box = (a * width / w - x0, b * depth / h - y0, c * width / w - x0, d * depth / h - y0)
        if turn.get("status") == "applied":
            box = rotated_box(box, turn["degrees_ccw"], turn["source_size_pixels"], reading["image_size_pixels"])
        if left - height <= box[0] <= right and 0 <= top - box[3] <= 7 * height:
            above.append({**word, "bbox_pixels": box})
    if not above:
        return False
    # Do not treat an isolated word from a multi-column header as a title.
    _, line = list(_visual_lines(above, height, 1.8 * height))[-1]
    if len(line) != 1 or not _CONTENTS.fullmatch(line[0].text.strip()):
        return False
    if _possible_folios(grid, line[0], height):
        return True
    # Two garbled margins can make the first entry look like a header.
    # Require a separate layout rejection and a full series below it.
    rejected = other.get("table_detection", {}).get("rejected_groups", {})
    return (bool(rejected.get("possible_table_of_contents"))
            and all(len(edge.words) == 1 and edge.text.isalpha()
                    and edge.words[0].get("confidence", 100) < 60
                    for edge in (grid[0][0], grid[0][-1]))
            and _possible_folios(grid[1:], line[0], height))


def _trailing_unit(text: str) -> str | None:
    match = _UNIT_SUFFIX.search(text)
    return match[0].strip()[1:-1] if match else None


def opposite_numeric_rows(first: dict, second: dict) -> int:
    """A half-page-only candidate may line up with numbers outside the crop.

    This is context for a human, not evidence of one grid. Two separate
    tables can have the same row spacing.
    """
    region = second.get("region") or {}
    side = region.get("side")
    if (not side or first.get("region") or first["table_candidates"] or not first.get("words")
            or len(second["table_candidates"]) != 1):
        return 0
    rows = defaultdict(list)
    for cell in second["table_candidates"][0]["cells"]:
        if cell["row"] and cell.get("bbox") and is_numeric_cell(cell["raw_text"]):
            rows[cell["row"]].append(page_box(cell["bbox"], second))
    if len(rows) < 3:
        return 0
    width, height = page_size(first)
    w, h = page_size(second)
    cut = region["bbox_pixels"][2 if side == "left" else 0] * width / w
    outside = []
    for word in first["words"]:
        a, b, c, d = word["bbox_pixels"]
        if (a >= cut if side == "left" else c <= cut) and is_numeric_cell(word["raw_text"]):
            outside.append((b + d) * h / (2 * height))
    outside.sort()
    # Match each row and word at most once, allowing small differences in
    # the baselines across the two DPI settings.
    bands = [(median((b + d) / 2 for _, b, _, d in boxes), median(d - b for _, b, _, d in boxes))
             for boxes in rows.values()]
    index = matched = 0
    for y, size in sorted(bands):
        while index < len(outside) and outside[index] < y - .75 * size:
            index += 1
        if index < len(outside) and outside[index] <= y + .75 * size:
            matched += 1
            index += 1
    return matched if matched >= 3 and matched * 2 > len(rows) else 0


def _rows_span_cut(table: dict, check: dict, first: dict, second: dict) -> bool:
    """Detect an unruled table cut in half even when the surviving cells line up."""
    crop = second.get("region") or {}
    if not crop.get("side"):
        return False
    boxes = [page_box(c["bbox"], second) for c in check["cells"] if c.get("bbox")]
    if not boxes:
        return False
    width, height = page_size(first)
    check_width, check_height = page_size(second)
    cut = crop["bbox_pixels"][2 if crop["side"] == "left" else 0] * width / check_width
    top = min(b[1] for b in boxes) * height / check_height
    bottom = max(b[3] for b in boxes) * height / check_height
    left, right = set(), set()
    for cell in table["cells"]:
        if not cell.get("row") or not cell.get("bbox") or not cell.get("raw_text"):
            continue
        x0, y0, x1, y1 = page_box(cell["bbox"], first)
        if top <= (y0 + y1) / 2 <= bottom:
            if x1 <= cut:
                left.add(cell["row"])
            elif x0 >= cut:
                right.add(cell["row"])
    # A long title, isolated footnote or another table below the crop
    # is not enough. Require repeated rows within the check's vertical span.
    return len(left & right) >= 2


def _crop_target(first: dict, second: dict) -> int | None:
    """A half-page with one grid may correspond to the second full-page grid."""
    region = second.get("region") or {}
    tables, checks = first["table_candidates"], second["table_candidates"]
    if not region.get("side") or first.get("region") or len(tables) != 2 or len(checks) != 1:
        return None

    def bounds(table, reading):
        boxes = [page_box(c["bbox"], reading) for c in table["cells"] if c.get("bbox")]
        if not boxes or len(boxes) != len(table["cells"]):
            return None
        return (min(b[0] for b in boxes), min(b[1] for b in boxes),
                max(b[2] for b in boxes), max(b[3] for b in boxes))

    size, other_size = page_size(first), page_size(second)
    cut = region["bbox_pixels"][2 if region["side"] == "left" else 0] * size[0] / other_size[0]
    a, b = (bounds(table, first) for table in tables)
    check = bounds(checks[0], second)
    if not a or not b or not check:
        return None
    if a[2] <= cut <= b[0]:
        left, right = 0, 1
    elif b[2] <= cut <= a[0]:
        left, right = 1, 0
    else:
        return None
    target = left if region["side"] == "left" else right
    # Do not reuse a fragment with the right position but a missing header or column.
    if ([len(row) for row in tables[target]["raw_matrix"]] != [len(row) for row in checks[0]["raw_matrix"]]
            or not _same_region((a, b)[target], check, size, other_size)):
        return None
    return target


def compare_ocr_grids(first: dict, second: dict, *, unmatched_positions: list[dict] | None = None,
                      split_indices: list[int] | None = None) -> dict:
    """Annotate the first reading only. Never shift labels, fill gaps or vote on a value."""
    checks = second["table_candidates"]
    # A cropped row can retain its index and position while losing the
    # neighbouring labels or columns. Keep the whole fragment separate.
    crossed = set(second.get("table_detection", {}).get("crossed_grids", ()))
    for index, (table, check) in enumerate(zip(first["table_candidates"], checks)):
        if index not in crossed and _rows_span_cut(table, check, first, second):
            crossed.add(index)
    if split_indices is not None:
        split_indices.extend(sorted(crossed))
    possible_pages = _other_reading_shows_contents(first, second)
    target = None if crossed else _crop_target(first, second)
    aligned = set()
    compared = different = unmatched = 0
    for index, table in enumerate(first["table_candidates"]):
        check_index = index if target is None else (0 if index == target else None)
        check_cells = (checks[check_index]["cells"]
                       if check_index is not None and check_index < len(checks) and check_index not in crossed else ())
        by_position = {(cell["row"], cell["column"]): cell for cell in check_cells}
        for cell in table["cells"]:
            if possible_pages and cell["column"] == 2 and "check_ocr_page_number" not in cell["review_flags"]:
                cell["review_flags"].append("check_ocr_page_number")
            other = by_position.get((cell["row"], cell["column"]))
            if other is None or not _same_region(page_box(cell["bbox"], first), page_box(other["bbox"], second),
                                                page_size(first), page_size(second)):
                unmatched += 1
                cell["review_flags"].append("check_ocr_alignment")
                continue
            compared += 1
            if unmatched_positions is not None:
                aligned.add((check_index, other["row"], other["column"]))
            cell["check_reading"] = {"raw_text": other["raw_text"], "bbox": list(other["bbox"]),
                                     "dpi": second["dpi"]}
            if check_index != index:
                cell["check_reading"]["matrix"] = check_index
            # An identical string can still carry a second-pass warning,
            # for example unrecognised print in the neighbouring gap.
            if flags := other.get("review_flags"):
                cell["check_reading"]["review_flags"] = list(flags)
                if set(flags).difference(cell["review_flags"]):
                    cell["review_flags"].append("check_ocr_warning")
            if cell["raw_text"] != other["raw_text"]:
                different += 1
                cell["review_flags"].append("check_ocr_difference")
                if (cell["row"] == 0 and cell["column"] > 0
                        and _trailing_unit(cell["raw_text"]) != _trailing_unit(other["raw_text"])):
                    cell["review_flags"].append("check_unit_disagreement")
        _review_summary(table)
    if unmatched_positions is not None:
        # Point back to the separate second-pass matrix. Never insert its
        # readings into the primary table, including when the first pass is empty.
        possible_pages = _other_reading_shows_contents(second, first)
        for index, check in enumerate(checks):
            for cell in check["cells"]:
                row, col = cell["row"], cell["column"]
                if (index, row, col) not in aligned:
                    flags = list(cell.get("review_flags", ()))
                    if index in crossed and "check_table_fragment" not in flags:
                        flags.append("check_table_fragment")
                    if possible_pages and col == 2 and "check_ocr_page_number" not in flags:
                        flags.append("check_ocr_page_number")
                    unmatched_positions.append({
                        "matrix": index, "row": row, "column": col, "bbox": list(cell["bbox"]),
                        "minimum_word_confidence": cell.get("minimum_word_confidence"),
                        "review_flags": flags,
                    })
    return {"compared_cells": compared, "different_cells": different, "unmatched_cells": unmatched,
            "unmatched_check_cells": sum(len(t["cells"]) for t in checks) - compared}


def _prose(span: Span) -> bool:
    return len(span.words) > 5 or (len(span.words) >= 3 and span.text.endswith((".", "?", "!", "。")))


def _numbered_paragraphs(grid: list[list[Span | None]]) -> bool:
    """Manuscript line numbers can align two independent columns of running text."""
    if len(grid) < 2 or len(grid[0]) not in (3, 4, 5):
        return False

    def long_line(cell: Span | None) -> bool:
        if not cell or len(cell.text) < 10:
            return False
        text = cell.text[:100]
        return ((len(cell.words) >= 5 and sum(c.isalpha() for c in text) >= 18)
                or sum(len(m[0]) for m in _HAN.finditer(text)) >= 10)

    def minimum_support(size: int) -> int:
        # Require both lines of a two-line fragment, otherwise at least
        # three observations and two thirds of the available lines.
        return min(size, max(3, (2 * size + 2) // 3))

    # Keep an explicit row of labels over a descriptive comparison table.
    if all(c and not long_line(c) and not is_numeric_cell(c.text) for c in grid[0]):
        return False
    required = minimum_support(len(grid))

    def continuous_margins(first: int, *, allow_damage: bool = False) -> bool:
        # Count intact labels only. Offsets must agree both within a column
        # and across the jump from the last line on the left to the right.
        positions = (first, first + 2)
        if allow_damage and any(row[j] and not re.fullmatch(r"(?:[0-9]{1,6}|[A-Za-z]{1,2}\d{0,5})", row[j].text)
                                for row in grid for j in positions):
            return False
        need = len(grid) // 2 + 1 if allow_damage else required
        for step in (1, 5, 10):
            counts = [Counter(int(row[j].text) - step * i for i, row in enumerate(grid)
                              if row[j] and re.fullmatch(r"[0-9]{1,6}", row[j].text))
                      for j in positions]
            for start, left in counts[0].items():
                right = counts[1][start + step * len(grid)]
                if min(left, right) >= need and max(left, right) >= required:
                    return True
        return False

    if len(grid[0]) == 5:
        # OCR may detach a few words at the ends of lines. Only disregard that
        # fragment when two margins independently trace one continuous sequence.
        tail = [row[-1] for row in grid if row[-1]]
        if (len(grid) < 5 or not 0 < len(tail) < len(grid)
                or any(len(c.words) > 4 or any(ch.isdigit() for ch in c.text)
                       or not any(ch.isalpha() for ch in c.text) for c in tail)
                or any(sum(long_line(row[j]) for row in grid) < required for j in (1, 3))):
            return False
        return continuous_margins(0)
    if len(grid[0]) == 4 and len(grid) >= 6:
        for margin, paragraph in ((0, 1), (1, 0)):
            if (all(long_line(row[j]) for row in grid for j in (paragraph, paragraph + 2))
                    and continuous_margins(margin, allow_damage=True)):
                return True
    prose = 0
    steps = {1, 5, 10}
    strong_margin = False
    for column in zip(*grid):
        if sum(map(long_line, column)) >= required:
            prose += 1
            continue
        # Every other column must look like a line-number margin. One OCR
        # error need not break a sequence. Arbitrary readings must not count.
        labels = [(i, int(c.text)) for i, c in enumerate(column)
                  if c and re.fullmatch(r"[0-9]{1,6}", c.text)]
        # One margin may be incomplete, but both must follow the same step.
        present = sum(c is not None for c in column)
        support = minimum_support(present)
        if (len(grid) == 3 and len(grid[0]) == 3 and present == 3 and len(labels) == 2
                and labels[1][1] - labels[0][1] == labels[1][0] - labels[0][0]):
            # With only three lines demand an intact suffix in the one weak
            # token and a single misread leading digit. Do not repair the text.
            i = 3 - sum(pos for pos, _ in labels)
            weak = column[i]
            expected = str(labels[0][1] + i - labels[0][0])
            if (len(weak.words) == 1 and weak.words[0].get("confidence", 100) < 50
                    and re.fullmatch(r"[A-Za-z][0-9]{1,5}", weak.text) and weak.text[1:] == expected[1:]):
                strong_margin = True
                continue
        if len(labels) < max(2, support):
            return False
        steps = {step for step in steps if max(Counter(v - step * i for i, v in labels).values()) >= support}
        if not steps:
            return False
        strong_margin |= len(labels) >= required
    return prose == 2 and strong_margin


def _sequence_support(labels: list[str]) -> int:
    """Count consistent list numbers, requiring at least two punctuated labels."""
    markers = [re.fullmatch(r"(?:[（(]([0-9]{1,6})[）)]|([0-9]{1,6})[.:;)）]?)", t)
               for t in labels]
    if sum(bool(m and not m[0].isdecimal()) for m in markers) < 2:
        return 0
    offsets = Counter(int(m[1] or m[2]) - i for i, m in enumerate(markers) if m)
    return max(offsets.values(), default=0)


_LIST_TITLE = re.compile(r"(?:algorithm|procedure|protocol)\s+[0-9]{1,5}[.:]\s+\S", re.I)


def _sentence(cell: Span | None) -> bool:
    return bool(cell and len(cell.words) >= 4 and cell.text.endswith((".", "!", "?", "。", "！", "？")))


def _facing_notes(grid: list[list[Span | None]]) -> bool:
    """Consecutive parenthesized notes in two full columns of running text.

    OCR can lose one outer margin or leave a column of closing parentheses.
    Do not discard comparison headings, measurements or short fragments.
    """
    width = len(grid[0])
    if width not in (3, 4) or len(grid) < 6:
        return False
    if width == 4:
        first = grid[0]
        if (first[0] and not first[1] and not first[2] and first[3]
                and re.search(r"\b(?:vol\.?|pp\.)\s*[0-9]", first[3].text, re.I)):
            grid = grid[1:]
        a, b, c, d = grid[0]
        if a and not b and c and not d and a.text == c.text and not is_numeric_cell(a.text):
            grid = grid[1:]
    if len(grid) < 6 or any(not _sentence(row[j]) for row in grid for j in (-3, -1)):
        return False
    support = []
    for j in range(width - 2, -1, -2):
        markers = []
        for row in grid:
            label = row[j].text if row[j] else ""
            if (not label.endswith((")", "）")) or len(label) > 10
                    or re.search(r"[.,%+−-]", label)):
                return False
            markers.append(label[:-1].rstrip() + label[-1])
        support.append(_sequence_support(markers))
    return min(support) >= 2 and 2 * max(support) > len(grid)


def _list_beside_paragraph(grid: list[list[Span | None]]) -> bool:
    """A numbered list can line up with some lines of an adjacent paragraph."""
    if len(grid) < 4 or len(grid[0]) != 3:
        return False

    def fragment(cell: Span | None) -> bool:
        return bool(cell and len(cell.words) >= 3 and not any(c.isdigit() for c in cell.text))

    for margin, other in ((0, 2), (1, 0)):
        # A list title may share its line with text in the opposite column.
        # Ignore it only when it occupies the number and step columns alone.
        title = grid[0][margin]
        heading = title and not grid[0][margin + 1]
        listed = heading and _LIST_TITLE.match(title.text)
        # A short, unnumbered heading can span the marker and instruction.
        # Require a full run of sentences opposite it, including the title line.
        plain = (heading and len(grid) >= 6 and fragment(title) and not _sentence(title)
                 and grid[1][margin + 1] and title.bounds[2] > grid[1][margin + 1].bounds[0]
                 and all(_sentence(row[other]) for row in grid)
                 and all(_sentence(row[margin + 1]) for row in grid[1:]))
        rows = grid[1:] if listed or plain else grid
        n = len(rows)
        if n < 4 or (listed and grid[0][other] and not fragment(grid[0][other])):
            continue
        # Keep explicit headers, measurements, and complete comment columns.
        items = [row[margin + 1] for row in rows]
        if (not _sentence(items[0]) or any(s and is_numeric_cell(s.text) for s in items)
                or 3 * sum(map(_sentence, items)) < 2 * n):
            continue
        # If one step is absent, require an opposing line fragment there,
        # at least five intact sentences and gaps elsewhere in that column.
        missing = [row[other] for row in rows if not row[margin + 1]]
        if missing and (len(missing) > 1 or n < 6 or not fragment(missing[0])
                        or not all(_sentence(item) for item in items if item)):
            continue
        notes = [row[other] for row in rows if row[other] and row[margin + 1]]
        if not plain and (not 2 <= len(notes) < n - len(missing) or not all(map(_sentence, notes))):
            continue
        labels = [r[margin].text if r[margin] else "" for r in rows]
        if not all(0 < len(t) <= 7 and not re.search(r"\d[.,]\d|[+%−-]", t) for t in labels):
            continue
        if 3 * _sequence_support(labels) >= 2 * n:
            return True
    return False


def _parallel_lists(grid: list[list[Span | None]]) -> bool:
    """Two independently numbered lists, both containing full sentences."""
    if (len(grid[0]) == 4 and not grid[0][1] and not grid[0][3]
            and any(grid[0][a] and _LIST_TITLE.match(grid[0][a].text) and _sentence(grid[0][b])
                    for a, b in ((0, 2), (2, 0)))):
        grid = grid[1:]
    n = len(grid)
    if (n < 4 or len(grid[0]) != 4
            or any(not grid[0][j] or not _prose(grid[0][j]) for j in (1, 3))):
        return False
    strong = False
    for col in (0, 2):
        sentences = sum(_sentence(row[col + 1]) for row in grid)
        if 3 * sentences < 2 * n:
            return False
        labels = [r[col].text if r[col] else "" for r in grid]
        intact = _sequence_support(labels)
        if intact < max(3, (n + 2) // 3):
            return False
        strong |= 3 * intact >= 2 * n
    return strong


def _numbered_prose(rows: list[list[Span]]) -> bool:
    """Consecutive indices alone cannot anchor a grid of garbled sentences."""
    if len(rows) < 3 or any(not re.fullmatch(r"\d{1,6}[.:;]?", row[0].text) for row in rows):
        return False
    labels = [row[0].text for row in rows]
    if (any(s.endswith((":", ";")) for s in labels)
            and sum(s.endswith(".") for s in labels) != len(rows) - 1):
        return False
    start = int(labels[0].rstrip(".:;"))
    if any(int(s.rstrip(".:;")) != start + i for i, s in enumerate(labels)):
        return False
    if any(is_numeric_cell(s.text) for row in rows for s in row[1:]):
        return False
    # A numbered list can align with a few words of the adjacent column.
    # Preserve complete categorical columns (e.g. an outcome for each item).
    if (all(row[0].text.endswith((".", ":", ";")) and len(row) >= 2 and _prose(row[1]) for row in rows)
            and sum(row[1].text.endswith((".", "?", "!", "。", "？", "！")) for row in rows) * 2 > len(rows)
            and sum(len(row) == 2 or any(_prose(s) for s in row[2:]) for row in rows) * 2 >= len(rows)):
        return True
    endings = sum(row[-1].text.endswith((".", "?", "!", "。", "？", "！")) for row in rows)
    words = [w for row in rows for s in row[1:] for w in s.words]
    noisy = sum(w.get("confidence", 100) < 50 for w in words)
    return (2 * endings > len(rows) and 2 * noisy > len(words)
            or len(words) >= 3 * len(rows) and 4 * noisy >= 3 * len(words))


def _reference_row(row: list[Span]) -> bool:
    # A split locator can follow the year. Demand the reference index,
    # author and journal punctuation as well as the volume/page pattern.
    if (len(row) == 5 and re.fullmatch(r"[\[(]\d{1,5}[\])]", row[0].text)
            and "," in row[1].text and row[2].text.endswith(".")
            and re.fullmatch(r"(?:18|19|20)\d{2}[.,]?", row[3].text)
            and re.fullmatch(r"\d{1,4}:\s*\d{1,6}(?:[–-]\d{1,6})?\.?", row[4].text)):
        return True
    # A neighbouring paragraph can align with a split journal title followed
    # by a year, volume and page range. A bare year or range is insufficient.
    if (len(row) == 3 and _prose(row[0]) and any(c.isalpha() for c in row[1].text)
            and not is_numeric_cell(row[1].text)
            and re.fullmatch(r"(?:18|19|20)\d{2},\s*\d{1,4},\s*\d{1,6}[-–]\d{1,6}\.?", row[2].text)):
        return True
    if len(row) < 3 or len(row[0].text) > 6 or not re.fullmatch(r"(?:18|19|20)\d\d[.,]?", row[-1].text):
        return False
    middle = row[1:-1]
    if any(is_numeric_cell(span.text) for span in middle):
        return False
    if any(_prose(span) for span in middle):
        return True
    # A missing OCR word can split the author/title across an apparent gutter.
    # Only combine this signal for bracketed references, including mixed brackets.
    return (bool(re.fullmatch(r"[\[(][\w]{1,4}[\])]", row[0].text))
            and sum(len(span.words) for span in middle) >= 5
            and middle[-1].text.endswith((".", "?", "!", "。")))


def _shifted_references(grid: list[list[Span | None]]) -> bool:
    """A skewed bibliography can put the first year on the second line."""
    if len(grid) < 4 or len(grid[0]) != 3:
        return False
    index, title, year = grid[0]
    if (not index or not re.fullmatch(r"\[\d{1,5}\]", index.text) or not title
            or not _prose(title) or year):
        return False
    matches = sum(1 for label, text, date in grid[1:]
                  if label and re.fullmatch(r"\[\d{1,5}\]", label.text)
                  and text and any(ch.isalpha() for ch in text.text) and not is_numeric_cell(text.text)
                  and date and re.fullmatch(r"(?:18|19|20)\d{2}[.,]?", date.text))
    return matches >= 3 and 3 * matches >= 2 * (len(grid) - 1)


def _fragmented_citations(grid, fragments: list[Span], height: float) -> bool:
    """A damaged year can look like a header. Require independent citation evidence."""
    n = len(grid)
    if n < 5 or len(grid[0]) != 3:
        return False
    offsets, years = Counter(), []
    labels, split, punctuated = [], 0, 0
    for i, (index, text, year) in enumerate(grid):
        if not index or (text and (is_numeric_cell(text.text) or not any(c.isalpha() for c in text.text))):
            return False
        if year and re.fullmatch(r"(?:18|19|20)[0-9]{2}[.,]?", year.text):
            years.append(year.bounds[0])
        elif year:
            if not re.fullmatch(r"(?:[1lLI][89]|[2Z][0O])[0-9][0-9lI\]]", year.text):
                return False
        elif i not in (0, n - 1):
            return False
        if match := re.fullmatch(r"[\[(]?([0-9]{1,5})[\])]", index.text):
            offsets[int(match[1]) - i] += 1
        if not text:
            continue
        labels.append(text)
        if len(text.words) >= 5 and text.text.endswith(".") and ". " in text.text:
            punctuated += 1
        # The reference numbers can disappear completely, leaving two
        # fragments of the author/title and a distant year in every row.
        if (len(index.words) >= 3 and ". " in index.text and len(text.words) >= 2
                and text.text.endswith(".") and not any(c.isdecimal() for c in index.text)):
            split += 1
    if (len(labels) < n - 1 or len(years) < max(4, n - 2)
            or min(years) - max(s.bounds[2] for s in labels) < 6 * height):
        return False
    if split == n:
        return True
    if (max(offsets.values(), default=0) * 3 < 2 * n
            or not re.fullmatch(r"[\[(]?[0-9]{1,5}[\])]", grid[0][0].text)):
        return False
    # On slanted pages the rest of a title falls between two visual
    # rows. Require a run of sentence endings inside the apparent gutter.
    left = min(s.bounds[0] for s in labels)
    right = min(years)
    tails = sum(len(s.text) >= 4 and s.text.endswith((".", "。", "?", "!"))
                and left < s.bounds[0] and s.bounds[2] < right - height for s in fragments)
    return max(punctuated, tails) * 3 >= 2 * n


def _unlabelled_series(grid, title: Span | None, rules: tuple, height: float) -> bool:
    """An unreadable banner between rules next to prose needs two independent margins."""
    if (not title or len(rules) < 2 or len(grid) < 5 or not _near_contents_heading(grid, title, height)
            or any(not all(row) for row in grid)):
        return False
    i = bisect_left(rules, title.bounds[1], key=lambda box: box[1])
    if i == 0 or i == len(rules):
        return False
    top, bottom = rules[i-1:i+1]
    if (not 0 <= title.bounds[1] - top[3] <= 3 * height or not title.bounds[3] <= bottom[1]
            or bottom[3] > grid[0][0].bounds[1]
            or any(s[0] > grid[0][0].bounds[0] or s[2] < grid[0][-1].bounds[2] for s in (top, bottom))):
        return False
    labels = {label.text for _, label, _ in grid}
    if (len(labels) != 1 or len(grid[0][1].words) < 2 or not next(iter(labels)).replace(" ", "").isalpha()
            or any(page.bounds[0] - label.bounds[2] < 8 * height for _, label, page in grid)):
        return False
    first = grid[0][-1]
    if (len(first.words) != 1 or first.words[0].get("confidence", 100) >= 40
            or not re.fullmatch(r"[a-z]{1,2}", first.text)):
        return False
    if not all(re.fullmatch(r"[0-9]{1,5}", index.text) and (not i or re.fullmatch(r"[0-9]{1,6}", page.text))
               for i, (index, _, page) in enumerate(grid)):
        return False
    pages = [int(row[-1].text) for row in grid[1:]]
    offsets = {int(row[0].text) - i for i, row in enumerate(grid)}
    return (len(offsets) == 1 and min(offsets) > 0 and all(a < b for a, b in pairwise(pages))
            and first.bounds[2] - first.bounds[0] < median(row[-1].bounds[2] - row[-1].bounds[0]
                                                          for row in grid[1:]))


def _numbered_contents(rows: list[list[Span | None]]) -> bool:
    """Check the three columns under an explicit contents heading."""
    if len(rows) < 2:
        return False
    titles = [title for _, title, _ in rows if title]
    if len(titles) < .7 * len(rows) or any(is_numeric_cell(title.text) for title in titles):
        return False
    # Do not reinterpret measurements (signs, units or decimals) as pages.
    series = []
    faint_folio = False
    for col in (0, 2):
        values = []
        # A trailing punctuation mark, a subsection (12b) or a folio
        # (12A) is ambiguous. Never count it as a supporting integer.
        ambiguous = r"\d{1,9}[.,:A-Za-z]" if col == 0 else r"\d{1,9}[.,:A-Z]"
        for row in rows:
            cell = row[col]
            if not cell:
                continue
            if cell.text.isdecimal() and len(cell.text) <= 9:
                values.append(int(cell.text))
            elif is_numeric_cell(cell.text) and not re.fullmatch(ambiguous, cell.text):
                # A digit may look like a lower-case letter in a faint scan.
                # Do not count such a token as a page or discard a clear unit.
                if (col != 2 or faint_folio or len(cell.words) != 1
                        or cell.words[0].get("confidence", 100) >= 40
                        or not re.fullmatch(r"\d{1,5}[giloq]", cell.text)):
                    return False
                faint_folio = True
        series.append(values)
    indices, pages = series
    if faint_folio:
        return (len(pages) >= 4 and len(pages) + 1 == len(indices) == len(rows)
                and all(b == a + 1 for a, b in zip(indices, indices[1:]))
                and all(b > a for a, b in zip(pages, pages[1:])))
    support = min(len(indices), len(pages))
    if support >= .7 * len(rows):
        return True
    # With more missing or garbled tokens require independent ordered
    # majorities on both sides. Several sections can start on one page.
    if 2 * support <= len(rows) or any(a > b for a, b in zip(pages, pages[1:])):
        return False
    if all(a < b for a, b in zip(indices, indices[1:])):
        return True
    # A dropped leading digit can break the section sequence. Only disregard
    # one weak index when its page is also unreadable and a strict majority
    # of intact pairs independently predicts the same starting index.
    offsets, weak = [], []
    for pos, (index, _, page) in enumerate(rows):
        if not index or not index.text.isdecimal() or len(index.text) > 9:
            continue
        if page and page.text.isdecimal() and len(page.text) <= 9:
            offsets.append(int(index.text) - pos)
        elif len(index.words) == 1 and index.words[0].get("confidence", 100) < 50:
            weak.append(pos)
        else:
            return False
    return (len(weak) == 1 and len(offsets) >= 3 and 2 * len(offsets) > len(rows)
            and len(set(offsets)) == 1 and offsets[0] > 0)


def _contents_beside_text(grid: list[list[Span | None]]) -> bool:
    # A parallel paragraph can make a stand-alone heading look like the
    # first row of a larger grid. Look within its own three columns only.
    if len(grid) < 3 or len(grid[0]) < 4:
        return False
    for i, span in enumerate(grid[0][:-2]):
        if not span or not _CONTENTS.fullmatch(span.text) or any(grid[0][i + 1:i + 3]):
            continue
        if _numbered_contents([row[i:i + 3] for row in grid[1:]]):
            return True
    return False


def _contents_with_margin(grid: list[list[Span | None]], heading: Span, height: float) -> bool:
    """A separate contents title may be followed by a second column of prose."""
    if len(grid) < 3 or len(grid[0]) != 4:
        return False
    for start, margin in ((0, 3), (1, 0)):
        first = next((row[start] for row in grid if row[start]), None)
        if (not first or abs(first.bounds[0] - heading.bounds[0]) > height
                or not 0 <= first.bounds[1] - heading.bounds[3] <= 4 * height):
            continue
        # Preserve a complete fourth column or a single numeric measurement.
        if (any(not row[margin] for row in grid)
                and not any(row[margin] and is_numeric_cell(row[margin].text) for row in grid)
                and _numbered_contents([row[start:start + 3] for row in grid])):
            return True
    return False


def _near_contents_heading(grid: list[list[Span | None]], heading: Span, height: float) -> bool:
    if len(grid) < 3 or len(grid[0]) != 3:
        return False
    first = next((r[0] for r in grid if r[0]), None)
    top = next(s for s in grid[0] if s)
    return (first is not None and abs(first.bounds[0] - heading.bounds[0]) <= height
            and 0 <= top.bounds[1] - heading.bounds[3] <= 7 * height)


def _incomplete_outline(grid: list[list[Span | None]]) -> bool:
    """Only discount one weak index when the page on that line is absent."""
    offsets = set()
    weak = 0
    for i, (index, title, page) in enumerate(grid):
        if (not index or not title or not any(c.isalpha() for c in title.text)
                or (page and not re.fullmatch(r"\d{1,6}", page.text))):
            return False
        if re.fullmatch(r"\d{1,5}", index.text):
            offsets.add(int(index.text) - i)
        elif (not page and len(index.words) == 1 and index.words[0].get("confidence", 100) < 40
              and len(index.text) == 1 and index.text.isalpha()):
            weak += 1
        else:
            return False
    return weak == 1 and len(offsets) == 1 and min(offsets) > 0


def _section_folios(grid: list[list[Span | None]], heading: Span, height: float) -> bool:
    """Require an explicit contents title, a section sequence and a separate page margin."""
    if not _near_contents_heading(grid, heading, height):
        return False
    pages, indices, labels = [], [], []
    broken_level = False
    punctuated_page = False
    chapter = r"(?:part|chapter)\s*(\d{1,5})|第\s*(\d{1,5})\s*[章节]"
    for index, title, page in grid:
        if title:
            if is_numeric_cell(title.text):
                return False
            labels.append(title.bounds[2])
        if page:
            if re.fullmatch(r"\d{1,6}", page.text):
                pages.append(page)
            elif not punctuated_page and re.fullmatch(r"\d{1,6}[.．]", page.text):
                # Do not count this as an intact page number.
                punctuated_page = True
            elif is_numeric_cell(page.text):
                return False
        if not index:
            continue
        text = re.sub(r"(?<=[.．])\s+(?=\d)", "", index.text.strip())
        if re.fullmatch(r"\d{1,5}(?:[.．]\d{1,4}){1,4}[.．、]?", text):
            indices.append(tuple(map(int, re.split("[.．]", text.rstrip(".．、")))))
        elif match := re.fullmatch(r"(\d{1,5})[.,、:;．)）]?|" + chapter, text, re.I):
            indices.append((int(match[1] or match[2] or match[3]),))
        elif (not broken_level and "." in text
              and re.fullmatch(r"\d{1,5}(?:[.,:]\s?\d{1,2}){2,4}", text)):
            # Ignore one malformed marker only with a separately established
            # nested outline. Do not recode commas, times or measurements.
            broken_level = True
        elif is_numeric_cell(text):
            return False
    if (2 * len(labels) <= len(grid) or min(len(pages), len(indices)) < max(3, .6 * len(grid))
            or (len(pages) + len(indices) < 1.5 * len(grid) and not _incomplete_outline(grid))):
        return False
    if min(s.bounds[0] for s in pages) - max(labels) < 8 * height:
        return False
    values = [int(s.text) for s in pages]
    if len(set(values)) < 3 or any(a > b for a, b in zip(values, values[1:])):
        return False
    # Ignore OCR-flattened section numbers when most other entries
    # still have multiple levels. Keep genuine decimal series unless the
    # title and numbering provide independent evidence for an outline.
    sections = [s for s in indices if len(s) > 1]
    if punctuated_page and 2 * len(sections) <= len(grid):
        return False
    if not sections:
        return not broken_level and all(a < b for a, b in pairwise(indices))
    nested = [s for s in sections if len(s) >= 3]
    if len(nested) >= 3 and 2 * len(nested) > len(grid):
        return all(a < b for a, b in pairwise(nested))
    if broken_level or 2 * len(sections) <= len(grid) or any(a >= b for a, b in pairwise(sections)):
        return False
    if any(b[0] == a[0] + 1 and a[1] > 1 and b[1] == 1 for a, b in pairwise(sections)):
        return True
    return (heading.text.strip().casefold() != "contents" and len(sections) >= 3
            and all(b[:-1] == a[:-1] and b[-1] == a[-1] + 1 for a, b in pairwise(sections)))


def _explicit_contents(heading: Span) -> bool:
    """A bare 'Contents' or a clipped word is less specific than a whole title."""
    label = heading.text.strip()
    return label.casefold() != "contents" and bool(_CONTENTS.fullmatch(label))


def _possible_folios(grid: list[list[Span | None]], heading: Span, height: float) -> bool:
    """Warn on ambiguous section numbers or decimals, never discard these readings."""
    if len(grid) < 4 or not _near_contents_heading(grid, heading, height):
        return False
    # Keep actual column headings such as ID / Name / Count or a unit.
    if grid[0][-1] and not any(c.isdigit() for c in grid[0][-1].text):
        return False
    labels = [r[1] for r in grid if r[1]]
    pages = [r[2] for r in grid if r[2]]
    if (2 * len(labels) < len(grid) or not pages
            or sum(any(c.isalpha() for c in s.text) for s in labels) < .5 * len(grid)
            or min(s.bounds[0] for s in pages) - max(s.bounds[2] for s in labels) < 10 * height
            or max(s.bounds[2] for s in pages) - min(s.bounds[2] for s in pages) > height):
        return False
    intact = [int(p.text) for p in pages if re.fullmatch(r"\d{1,6}", p.text)]
    if (len(intact) < max(3, .5 * len(grid)) or len(set(intact)) < 3
            or sum(a > b for a, b in pairwise(intact)) > 1):
        return False
    # A final letter may be a unit. Only warn in a well-supported page
    # margin, and keep that reading out of all integer sequences.
    unusual = [p for p in pages if not re.fullmatch(r"\d{1,6}[.．,，:）)\]]?", p.text)]
    if unusual and not (len(unusual) == 1 and re.fullmatch(r"\d{1,6}[A-Z]", unusual[0].text)
                        and _explicit_contents(heading) and len(intact) >= 4
                        and all(a < b for a, b in pairwise(intact))):
        return False
    markers = 0
    for index, _, _ in grid:
        if index is None:
            continue
        text = re.sub(r"(?<=[.．])\s+(?=\d)", "", index.text.strip())
        if re.fullmatch(r"\d{1,5}(?:[.．]\d{1,4}){0,4}[.．、]?", text):
            markers += 1
        elif re.search(r"[+−%‰°]|^-\d", text):
            return False
    return markers >= max(3, .5 * len(grid))


def _ordered_outline(grid, heading, height):
    """A remote contents title needs independent sequences in both margins."""
    if len(grid) < 5 or not _possible_folios(grid, heading, height):
        return False
    offsets = Counter()
    paired = set()
    pages = []
    for i, (number, title, page) in enumerate(grid):
        if not number or not title or not any(c.isalpha() for c in title.text) or is_numeric_cell(title.text):
            return False
        if re.fullmatch(r"\d{1,5}", number.text):
            offsets[int(number.text) - i] += 1
        elif not (len(number.words) == 1 and number.words[0].get("confidence", 100) < 40
                  and re.fullmatch(r"\d{1,5}[A-Z]", number.text)):
            return False
        if page:
            if not re.fullmatch(r"\d{1,6}", page.text):
                return False
            pages.append(int(page.text))
            paired.add(int(number.text) - i if number.text.isdecimal() else None)
    if not offsets:
        return False
    start, count = offsets.most_common(1)[0]
    if start <= 0 or count < len(grid) - 1 or any(a >= b for a, b in pairwise(pages)):
        return False
    # Allow missing pages under an explicit title only if all intact
    # pairs agree independently on the starting section.
    return len(pages) >= len(grid) - 1 or (_explicit_contents(heading) and len(pages) >= 4 and paired == {start})


def _noisy_contents_label(span):
    return (len(span.words) == 1 and span.words[0].get("confidence", 100) < 60
            and bool(re.fullmatch(r"(?:Gontents|C0ntents|Content5)", span.text.strip(), re.I)))


def _outline_next_to_prose(grid, title, height):
    """An independent text column permits one damaged margin or title, never both."""
    if not title or len(grid) < 5 or not _near_contents_heading(grid, title, height):
        return False
    if _noisy_contents_label(title):
        return (all(row[0] and row[-1] and row[0].text.isdecimal() and row[-1].text.isdecimal()
                    for row in grid) and _ordered_outline(grid, title, height))
    if not _CONTENTS.fullmatch(title.text.strip()):
        return False
    offsets, pages, weak = [], [], []
    for i, (index, label, page) in enumerate(grid):
        if (not index or not label or not page or not re.fullmatch(r"\d{1,5}", index.text)
                or not any(c.isalpha() for c in label.text) or is_numeric_cell(label.text)
                or page.bounds[0] - label.bounds[2] < 9 * height):
            return False
        if re.fullmatch(r"\d{1,6}", page.text):
            offsets.append(int(index.text) - i)
            pages.append(int(page.text))
        elif (len(page.words) == 1 and page.words[0].get("confidence", 100) < 70
              and re.fullmatch(r"[A-Za-z]", page.text)):
            weak.append((i, index))
        else:
            return False
    if (not 1 <= len(weak) <= 2 or len(set(offsets)) != 1 or offsets[0] <= 0
            or not all(a < b for a, b in pairwise(pages))):
        return False
    return all(int(index.text) == offsets[0] + i or (
        index.words[0].get("confidence", 100) < 70 and str(offsets[0] + i)[1:] == index.text)
               for i, index in weak)


def _distant_contents(rows: list[list[Span | None]], height: float, header: bool) -> bool:
    """Check damaged margins below a separate, explicit contents heading."""
    if len(rows) < 5:
        return False
    pages = []
    unreadable = 0
    paired_offsets = []
    weak_pair = False
    indices = 0
    for pos, (index, title, page) in enumerate(rows):
        if (not index or not title or not page or not any(c.isalpha() for c in title.text)
                or is_numeric_cell(title.text) or page.bounds[0] - title.bounds[2] < 8 * height
                or len(index.words) != 1 or len(index.text) > 6):
            return False
        # If neither edge of the first row looks numeric, preserve it as
        # a header unless both are weak tokens containing actual digits.
        if not pos and header and not all(
                len(s.words) == 1 and s.words[0].get("confidence", 100) < 50
                and re.fullmatch(r"[A-Za-z]\d{1,5}", s.text) for s in (index, page)):
            return False
        if index.text.isdecimal():
            indices += 1
        elif is_numeric_cell(index.text) and (index.words[0].get("confidence", 100) >= 50
                                              or not re.fullmatch(r"\d{1,5}[A-Z]", index.text)):
            return False
        if re.fullmatch(r"\d{1,6}", page.text):
            pages.append(int(page.text))
            if index.text.isdecimal():
                paired_offsets.append(int(index.text) - pos)
        elif len(page.words) == 1 and page.words[0].get("confidence", 100) < 50:
            if re.fullmatch(r"\d{1,5}l", page.text):
                # A trailing letter could be a unit. Keep it unless the
                # opposite margin is also unreadable and other pairs agree.
                if weak_pair or index.words[0].get("confidence", 100) >= 50 or index.text.isdecimal():
                    return False
                weak_pair = True
            elif not re.fullmatch(r"(?:[A-Za-z]\d{1,5}|\d{1,6}[)\]）])", page.text):
                return False
            unreadable += 1
        else:
            return False
    if not unreadable or indices < 2:
        return False
    if header or unreadable > 1 or weak_pair:
        # No value is inferred from the damaged tokens. The intact entries
        # must independently account for both the order and the row spacing.
        return ((not weak_pair or unreadable == 2) and unreadable <= 2
                and len(paired_offsets) >= max(3, .6 * len(rows))
                and len(set(paired_offsets)) == 1 and paired_offsets[0] > 0
                and all(a < b for a, b in pairwise(pages)))
    # A lost digit can reverse one pair. Both endpoints and all other
    # legible page numbers must still agree on the direction.
    reversal = next((i for i, (a, b) in enumerate(zip(pages, pages[1:])) if a >= b), None)
    if reversal is None:
        return True
    for i in (reversal, reversal + 1):
        if 0 < i < len(pages) - 1:
            kept = pages[:i] + pages[i + 1:]
            if all(x < y for x, y in zip(kept, kept[1:])):
                return True
    return False

def _offset_folios(rows, words, height):
    """Check for opposite loose ends when a tilted page list slips by one line."""
    if len(rows) < 5 or len(rows[0]) != 2 or not all(rows[0]):
        return False
    heading = rows[0][1]
    if (len(heading.words) != 1 or heading.words[0].get("confidence", 100) >= 50
            or is_numeric_cell(heading.text) or _UNIT_SUFFIX.search(heading.text)):
        return False
    last = -1
    for label, page in rows[1:]:
        if (not label or not page or is_numeric_cell(label.text)
                or page.bounds[0] - label.bounds[2] < 8 * height
                or not re.fullmatch(r"\d{1,6}", page.text) or int(page.text) <= last):
            return False
        last = int(page.text)
    # Require both a preceding page number and a trailing label, each
    # one line beyond the apparent grid. Never infer a missing number.
    pitch = median(b[1].bounds[1] - a[1].bounds[1] for a, b in pairwise(rows))
    if not height <= pitch <= 5 * height:
        return False
    first, final = heading.bounds, rows[-1][0].bounds
    before = after = False
    for word in words:
        x, y = word["bbox_pixels"][:2]
        text = word["raw_text"]
        if abs(y - first[1] + pitch) <= .5 * height and abs(x - first[0]) <= height:
            before |= bool(re.fullmatch(r"\d{1,6}", text)) and int(text) < int(rows[1][1].text)
        if abs(y - final[1] - pitch) <= .5 * height and abs(x - final[0]) <= height:
            after |= text.isalpha()
    return before and after


def _unlabelled_folios(grid: list[list[Span | None]], height: float, title: bool) -> bool:
    """A missing first page number can disguise a contents entry as a header."""
    if len(grid) < 5 or len(grid[0]) != 3 or grid[0][-1] is not None:
        return False
    labels = [s for row in grid for s in row[:2] if s]
    pages = [row[-1] for row in grid if row[-1]]
    if (len(labels) < len(grid) or any(is_numeric_cell(s.text) for s in labels)
            or len(pages) < max(4, .7 * len(grid))
            or any(not re.fullmatch(r"\d{1,6}", s.text) for s in pages)
            or min(s.bounds[0] for s in pages) - max(s.bounds[2] for s in labels) < 8 * height):
        return False
    values = [int(s.text) for s in pages]
    if len(set(values)) < 3 or any(a > b for a, b in zip(values, values[1:])):
        return False
    # Without an explicit heading, preserve plausible data with legible labels.
    weak = sum(min(w.get("confidence", 100) for w in s.words) < 50 for s in labels)
    return title or 2 * weak > len(labels)


def _repeated_axes(grid: list[list[Span | None]]) -> bool:
    """Small panels can repeat the same horizontal tick run and axis text."""
    if len(grid) > 4:
        return False
    for ticks, labels in zip(grid, grid[1:]):
        seen = set()
        for tick, label in zip(ticks, labels):
            if not tick or not label or not any(c.isalpha() for c in label.text):
                continue
            parts = tick.text.split()
            if len(parts) < 4 or not all(re.fullmatch(r"[+−-]?\d+(?:[.,]\d+)?", p) for p in parts):
                continue
            pair = (tick.text, label.text)
            if pair in seen:
                return True
            seen.add(pair)
    return False


def _offset_measurement_header(rows: list[list[Span]], anchors, height: float) -> bool:
    """A centred label can sit slightly off a column of left- or right-aligned readings."""
    if len(rows) < 5 or len(anchors) < 3 or any(len(row) != len(anchors) for row in rows):
        return False
    if any(is_numeric_cell(h.text) for h in rows[0]) or any(_prose(s) for row in rows for s in row):
        return False
    # Require continuous whitespace separating the complete columns, including
    # their labels. Never bridge a neighbouring value or infer a missing label.
    right = None
    measured = 0
    for i, (label, reference) in enumerate(zip(rows[0], anchors)):
        if (min(abs(x - a) for x, a in zip(label.anchors, reference)) > 2 * height
                or abs(label.anchors[1] - reference[1]) > 3 * height):
            return False
        if right is not None and min(row[i].bounds[0] for row in rows) - right < height:
            return False
        right = max(row[i].bounds[2] for row in rows)
        if _UNIT_SUFFIX.search(label.text):
            readings = sum(is_numeric_cell(row[i].text) for row in rows[1:])
            if 4 * readings >= 3 * (len(rows) - 1):
                measured += 1
    return measured >= 2


def _aligned_grid(rows: list[list[Span]], height: float, caption: bool,
                  rejected: Counter, contents: Span | None = None, *,
                  allow_offset_header: bool = False) -> list[list[Span | None]]:
    if len(rows) < 2:
        rejected["isolated_row"] += 1
        return []
    if len(rows) == 2:
        # An adjacent column can split a slanted line across two visual
        # groups. Require two physical lines after adjacent prose is removed.
        top = max(s.bounds[1] for row in rows for s in row)
        bottom = min(s.bounds[3] for row in rows for s in row)
        if bottom - top > height / 2:
            rejected["overlapping_rows"] += 1
            return []
    columns, support = Counter(map(len, rows)).most_common(1)[0]
    if support < 2 or any(len(row) > columns for row in rows):
        rejected["unstable_column_count"] += 1
        return []
    # An inserted blank is allowed only when the other cells have a unique
    # column. Bound the expanded matrix even for sparse or pathological input.
    if columns * len(rows) > 2 * sum(map(len, rows)):
        rejected["sparse_grid"] += 1
        return []
    full = [row for row in rows if len(row) == columns]
    anchors = [tuple(median(values) for values in zip(*(r[col].anchors for r in full)))
               for col in range(columns)]

    def fits(cell: Span, index: int) -> bool:
        return any(abs(x - anchor) <= height * .95 for x, anchor in zip(cell.anchors, anchors[index]))

    grid: list[list[Span | None]] = []
    for row in rows:
        if len(row) == columns:
            if any(not fits(cell, i) for i, cell in enumerate(row)):
                if not (allow_offset_header and caption and not grid
                        and _offset_measurement_header(rows, anchors, height)):
                    rejected["unaligned_columns"] += 1
                    return []
                row = [replace(cell, offset_header=True) if not fits(cell, i) else cell
                       for i, cell in enumerate(row)]
            grid.append(list(row))
            continue
        partial: list[Span | None] = [None] * columns
        cursor = 0
        for cell in row:
            while cursor < columns and not fits(cell, cursor):
                cursor += 1
            if cursor >= columns or (cursor + 1 < columns and fits(cell, cursor + 1)):
                rejected["ambiguous_missing_cell"] += 1
                return []
            partial[cursor] = cell
            cursor += 1
        grid.append(partial)

    header = not any(is_numeric_cell(cell.text) for cell in rows[0])
    if not caption and _repeated_axes(grid):
        rejected["possible_plot_axes"] += 1
        return []
    if header and _contents_beside_text(grid):
        rejected["possible_table_of_contents"] += 1
        return []
    if _numbered_paragraphs(grid) or (not caption and (
            _parallel_lists(grid) or _list_beside_paragraph(grid) or _facing_notes(grid))):
        rejected["possible_numbered_prose"] += 1
        return []
    data = rows[int(header):]
    if not caption and header and _shifted_references(grid):
        rejected["possible_reference_list"] += 1
        return []
    if not caption and not header and columns >= 3:
        # Bracketed indices can be misread as short nonnumeric strings.
        citations = sum(_reference_row(row) for row in rows)
        if citations >= 2 and 2 * citations >= len(rows):
            rejected["possible_reference_list"] += 1
            return []
        if _numbered_prose(rows):
            rejected["possible_numbered_prose"] += 1
            return []
    numeric_rows = sum(any(is_numeric_cell(cell.text) for cell in row) for row in data)
    if not caption and columns == 2 and header and len(data) >= 3:
        # Labels on adjacent plots can line up across a large empty space.
        # Keep even noisy grids when one column shows a repeated numeric series.
        far_apart = all(r[1].bounds[0] - r[0].bounds[2] > 8 * height for r in rows)
        if far_apart and any(all(len(r[i].text) == 1 for r in rows) for i in (0, 1)):
            weak = sum(min(w.get("confidence", 100) for w in s.words) < 50 for r in rows for s in r)
            if weak > len(rows) and all(2 * sum(is_numeric_cell(r[i].text) for r in data) <= len(data)
                                        for i in (0, 1)):
                rejected["possible_chart_labels"] += 1
                return []
    terminal_integers = sum(row[-1].text.isascii() and row[-1].text.isdecimal() for row in data)
    has_contents = (contents is not None and columns == 3
                    and 0 <= rows[0][0].bounds[1] - contents.bounds[3] <= 4 * height
                    and rows[0][0].bounds[0] - height <= contents.bounds[0] <= rows[0][-1].bounds[2])
    page_label = not grid[0][-1] or grid[0][-1].text.casefold() in {"page", "pages", "页码", "页"}
    if ((has_contents and (not header or page_label) and _numbered_contents(grid[int(header):]))
            or (contents and (not header or page_label) and _section_folios(grid, contents, height))
            or (has_contents and _distant_contents(grid, height, header))
            or (contents and not header and _contents_with_margin(grid, contents, height))
            or (contents and not header and not caption and _ordered_outline(grid, contents, height))
            or (not caption and header and _unlabelled_folios(grid, height, has_contents))):
        rejected["possible_table_of_contents"] += 1
        return []
    if (not caption and (not header or rows[0][-1].text.casefold() in {"page", "pages", "页码"})
            and terminal_integers >= len(data) * .7
            and not any(is_numeric_cell(cell.text) for row in data for cell in row[:-1])):
        rejected["possible_table_of_contents"] += 1
        return []
    compact = all(len(cell.words) <= 3 and not _prose(cell) for row in rows for cell in row)
    # Whitespace and repeated line starts alone describe two-column prose too.
    # Text-only candidates need both an explicit caption and three compact columns.
    textual = (caption and columns >= 3 and compact and len(rows) >= 4
               and len({row[0].text for row in data}) > 1
               and not any(cell.text.endswith((".", "!", "?")) for row in data for cell in row))
    numeric = (numeric_rows >= max(1 if header else 2, (len(data) + 1) // 2)
               and (columns >= 3 or (header and compact)))
    if not (numeric or textual):
        rejected["insufficient_table_evidence"] += 1
        return []
    return grid


def _descending_ticks(grid, column: int) -> bool:
    values = [row[column].text for row in grid if row[column]]
    if len(values) != len(grid) or not all(re.fullmatch(r"\d{1,6}", s) for s in values):
        return False
    # A misread digit disturbs both adjacent differences. Check the actual
    # positions against a common step, without correcting any tick value.
    ticks = list(map(int, values))
    if any(a <= b for a, b in pairwise(ticks)):
        return False
    step = Counter(a - b for a, b in pairwise(ticks)).most_common(1)[0][0]
    support = Counter(v + i * step for i, v in enumerate(ticks))
    return max(support.values()) >= max(4, (3 * len(grid) + 3) // 4)


def _non_table_series(grid, heading: Span, height: float) -> str:
    """Require independent layout evidence in addition to an explicit local title."""
    n = len(grid)
    first = grid[0][0]
    if (n < 4 or not first or not 0 <= first.bounds[1] - heading.bounds[3] <= 5 * height
            or abs(first.bounds[0] - heading.bounds[0]) > 3 * height):
        return ""
    kind = _OTHER_HEADING.fullmatch(heading.text.strip()).lastgroup
    if kind == "refs" and len(grid[0]) == 5:
        entries = sum(1 for index, author, title, year, _ in grid
                      if index and author and title and year and "," in author.text
                      and re.fullmatch(r"[\[(]?\d{1,5}[\])]", index.text)
                      and title.text.endswith(".") and re.fullmatch(r"(?:18|19|20)\d\d[.,]?", year.text))
        if entries >= max(3, (n + 1) // 2):
            return "possible_reference_list"
    if kind == "index" and len(grid[0]) == 2:
        pages = [p for _, p in grid[1:] if p]
        label = grid[0][1]
        if (not label or len(label.text) > 2 or is_numeric_cell(label.text)
                or len(pages) != n - 1 or not all(re.fullmatch(r"\d{1,6}", p.text) for p in pages)
                or not all(a and b and not is_numeric_cell(a.text) and b.bounds[0] - a.bounds[2] >= 8 * height
                           for a, b in grid)):
            return ""
        # Allow a single out-of-order number only in a long index.
        if sum(int(a.text) >= int(b.text) for a, b in pairwise(pages)) <= int(n >= 8):
            return "possible_table_of_contents"
    if kind == "plot" and len(grid[0]) in (3, 4):
        # Two regular descending scales with isolated symbols between them.
        for column in range(1, len(grid[0]), 2):
            symbols = [row[column].text for row in grid if row[column]]
            if (sum(s in {"+", "×", "•"} for s in symbols) * 2 <= n
                    or any(len(s) > 2 or any(c.isdigit() for c in s) for s in symbols)):
                return ""
        if _descending_ticks(grid, 0) and _descending_ticks(grid, 2):
            return "possible_plot_axes"
    return ""


def _caption_key(text: str) -> tuple[str, int] | None:
    """Ignore label styling and leading zeros when comparing numbered captions."""
    if not _CAPTION.match(text):
        return None
    match = re.search(r"([a-z]?)([0-9]{1,3})$", caption_label(text).casefold())
    return (match[1], int(match[2])) if match else None


_NOTE_HEADING = re.compile(r"(?:notes?|remarks?|comments?|description|observations?|备注|说明|注释)", re.I)


def _notes_grid(rows: list[list[Span]], height: float, *, native: bool,
                caption_left: float) -> list[list[Span | None]]:
    """Recover a labelled edge column only across a complete series of measurements."""
    header, *body = rows
    width = len(header)
    if (width < 3 or len(body) < 3 or any(len(r) != width for r in body)
            or any(is_numeric_cell(s.text) or _prose(s) for s in header)):
        return []
    edges = [i for i in (0, width - 1) if _NOTE_HEADING.fullmatch(header[i].text.replace(" ", ""))]
    if len(edges) != 1:
        return []
    col = edges[0]
    if not col and caption_left >= header[1].bounds[0] - height:
        # A caption starting over the measurements does not also anchor a
        # separate block of text to its left.
        return []
    if (sum(_prose(row[col]) for row in body) < 2 or any(is_numeric_cell(row[col].text) for row in body)
            or any(_prose(s) for row in body for i, s in enumerate(row) if i != col)):
        return []
    # Independent line numbers, dates and page counts do not establish a table.
    if not any(sum(is_numeric_cell(s.text) and bool(re.search(r"\d[.,]\d", s.text)) for s in column)
               >= (len(body) + 1) // 2 for i, column in enumerate(zip(*body)) if i != col):
        return []
    gaps = []
    for row in body:
        left, right = row[:2] if not col else row[-2:]
        if _prose(row[col]):
            gaps.append(right.bounds[0] - left.bounds[2])
        note_y = median(_midpoint(w) for w in row[col].words)
        line_y = median(_midpoint(w) for i, s in enumerate(row) if i != col for w in s.words)
        if abs(note_y - line_y) > .35 * height:
            return []
    # Left-aligned remarks leave variable whitespace *after* the sentence.
    # Allow a wider leading column only under its own aligned table caption.
    anchored_left = not col and abs(caption_left - header[0].bounds[0]) <= height
    limit = (17 if native else 24) if anchored_left else (11 if native else 16)
    if median(gaps) > limit * height:
        return []
    grid = _aligned_grid(rows, height, True, Counter())
    for row in grid:
        row[col] = replace(row[col], note_column=True)
    return grid


def _aligned_region(words: list[dict], rejected: Counter, *, rules: tuple = (),
                    native: bool = False, external_title: bool = False) -> Iterator[list[list[Span | None]]]:
    height = median(w["bbox_pixels"][3] - w["bbox_pixels"][1] for w in words)
    # Native PDF boxes span the font height, OCR boxes hug the visible glyphs.
    # Using the latter's gap on PDF words can glue two numeric columns together.
    gap = max(4, (.85 if native else 1.8) * height)
    rows: list[list[Span]] = []
    untrimmed: list[list[Span]] = []
    removed: list[Span] = []
    following: Span | None = None
    first_line = last_line = 0
    previous = caption_y = measurement_label_y = None
    caption_left = 0.0
    contents = None
    clipped_contents = None
    faint_heading = None
    fragments: list[Span] = []
    other_heading = None
    caption = False
    paired_titles = False

    def finish():
        # Never bridge an intervening sentence, missing row or a second caption.
        if (untrimmed and last_line - first_line + 1 == len(untrimmed)
                and (grid := _notes_grid(untrimmed, height, native=native, caption_left=caption_left))):
            if following and any(s.note_column and abs(s.bounds[0] - following.bounds[0]) <= height
                                 for s in grid[0]):
                rejected["ambiguous_note_continuation"] += 1
                return []
            return grid
        # The long lines of adjacent prose can be removed while short lines
        # at the very same anchor survive as a plausible sparse column.
        if removed and any(rows[0][0].bounds[0] - height <= s.bounds[0] <= rows[0][-1].bounds[2]
                           for s in removed):
            rejected["ambiguous_adjacent_prose"] += 1
            return []
        close_title = (measurement_label_y is not None and rows
                       and 0 < rows[0][0].bounds[1] - measurement_label_y <= 7 * height)
        if (caption or external_title or close_title) and not native and (proposal := _close_columns(rows, height)):
            if trial := _aligned_grid(proposal, height, caption, Counter(), contents):
                return trial
        grid = _aligned_grid(rows, height, caption, rejected, contents, allow_offset_header=not native)
        # One caption can support a comparison table of paired answers.
        # Two different captions above independent numbered sentences cannot.
        if (grid and caption and paired_titles and _parallel_lists(grid)
                and not any(s and is_numeric_cell(s.text) for row in grid for s in (row[1], row[3]))):
            rejected["possible_numbered_prose"] += 1
            return []
        if grid and not caption and other_heading and (reason := _non_table_series(grid, other_heading, height)):
            rejected[reason] += 1
            return []
        if native or not grid:
            return grid
        if not caption and _offset_folios(grid, words, height):
            rejected["possible_table_of_contents"] += 1
            return []
        if not caption and _fragmented_citations(grid, fragments, height):
            rejected["possible_reference_list"] += 1
            return []
        if (not caption and len(removed) >= len(grid)
                and _unlabelled_series(grid, faint_heading, rules, height)):
            rejected["ambiguous_numbered_series"] += 1
            return []
        if (not caption and len(removed) >= 3
                and _outline_next_to_prose(grid, contents or clipped_contents, height)):
            rejected["possible_table_of_contents"] += 1
            return []
        if ((contents and _possible_folios(grid, contents, height))
                or (not caption and clipped_contents and len(grid) >= 5
                    and _possible_folios(grid, clipped_contents, height))):
            for row in grid:
                if row[-1]:
                    row[-1] = replace(row[-1], possible_page_number=True)
        grid = _coincident_readings(grid, height)
        return _separate_caption(grid) if caption else _separate_measurement_title(grid)

    lines = _visual_lines(words, height, gap, join_heading=not native)
    if not native and any(w["raw_text"] == "|" for w in words):
        lines = _split_grid_strokes(lines, height)
    for line, (y, spans) in enumerate(lines):
        if not native:
            for span in spans:
                if _split_decimal(span.words):
                    span.text = "".join(w["raw_text"] for w in span.words[:2])
                    if len(span.words) == 3:
                        span.text += " " + span.words[2]["raw_text"]
        label = _CAPTION.match(" ".join(s.text for s in spans))
        original = spans
        substantial = [s for s in spans if not _prose(s)]
        if len(substantial) >= 2 and len(substantial) < len(spans):
            # Preserve adjacent running text in the raw words, outside the grid.
            if spans[:len(substantial)] == substantial or spans[-len(substantial):] == substantial:
                spans = substantial
        if rows and (label or y - previous > 5 * height or (len(spans) > 1 and not substantial)):
            grid = finish()
            if grid:
                yield grid
            rows = []
            untrimmed = []
            removed = []
            fragments = []
            faint_heading = None
            following = None
        if label:
            caption_y = y
            caption_left = spans[0].bounds[0]
            paired_titles = (not native and len(spans) == 2
                             and len({key for s in spans if (key := _caption_key(s.text))}) == 2)
            contents = None
            clipped_contents = None
            other_heading = None
            continue
        if (untrimmed and line == last_line + 1 and len(original) == 1
                and y - previous <= 4 * height and _prose(original[0])):
            following = original[0]
        if not native and not rows and len(spans) == 1 and supported_caption(spans[0].text):
            # A Roman or lettered label may support a repeated decimal
            # boundary. It cannot by itself establish a text-only table.
            measurement_label_y = y
            continue
        # The other text column can share the heading's baseline.
        if len(spans) >= 2 and not caption:
            for edge, rest in ((spans[0], spans[1:]), (spans[-1], spans[:-1])):
                if not (_CONTENTS.fullmatch(edge.text.strip()) or (not native and _noisy_contents_label(edge))):
                    continue
                distance = max(rest[0].bounds[0] - edge.bounds[2], edge.bounds[0] - rest[-1].bounds[2])
                if distance >= 8 * height and (any(_prose(s) for s in rest)
                        or (sum(len(s.words) for s in rest) >= 4 and not any(is_numeric_cell(s.text) for s in rest))):
                    spans = [edge]
                    break
        if len(spans) == 1 and _OTHER_HEADING.fullmatch(spans[0].text.strip()):
            other_heading = spans[0]
            continue
        if len(spans) == 1 and _CONTENTS.fullmatch(spans[0].text.strip()):
            contents = spans[0]
            continue
        if not native and len(spans) == 1 and (
                _CLIPPED_CONTENTS.fullmatch(spans[0].text.strip()) or _noisy_contents_label(spans[0])):
            # A damaged title alone cannot exclude a grid.
            clipped_contents = spans[0]
            continue
        if len(spans) < 2 or not substantial:
            if not native and len(spans) == 1:
                span = spans[0]
                if rows:
                    fragments.append(span)
                elif (rules and len(span.words) == 1 and span.text.isalpha()
                      and span.words[0].get("confidence", 100) < 30):
                    faint_heading = span
            continue
        if not rows:
            caption = caption_y is not None and y - caption_y <= 7 * height
            first_line = line
        if caption and not paired_titles:
            untrimmed.append(original)
            last_line = line
        if original is not spans:
            removed.extend(s for s in original if _prose(s))
        rows.append(spans)
        previous = y
    if rows:
        grid = finish()
        if grid:
            yield grid


def _adjacent_tables(words: list[dict]) -> list[list[list[Span | None]]]:
    """Separate two numbered tables only if both independently support a grid."""
    if sum(w["raw_text"].casefold().startswith(("tab", "表")) for w in words) < 2:
        return []
    height = median(w["bbox_pixels"][3] - w["bbox_pixels"][1] for w in words)
    captions = [s for _, spans in _visual_lines(words, height, 1.8 * height)
                for s in spans if _caption_key(s.text)]
    if len(captions) != 2:
        return []
    captions.sort(key=lambda s: s.bounds[0])
    left, right = captions
    # "Table 1" and "Tab. 01 (continued)" can label parts of one table.
    if (_caption_key(left.text) == _caption_key(right.text)
            or abs(left.bounds[1] - right.bounds[1]) > 2.5 * height):
        return []
    cut = right.bounds[0] - 1.5 * height
    if any(w["bbox_pixels"][0] < cut < w["bbox_pixels"][2] for w in words):
        return []
    sides = ([w for w in words if w["bbox_pixels"][0] < cut],
             [w for w in words if w["bbox_pixels"][0] >= cut])
    if not all(sides) or min(w["bbox_pixels"][0] for w in sides[1]) - max(
            w["bbox_pixels"][2] for w in sides[0]) < 3 * height:
        return []
    grids = []
    vertical = []
    for side, caption in zip(sides, captions):
        candidates = list(_aligned_region(side, Counter()))
        if len(candidates) != 1:
            return []
        grid = join_header_units(candidates[0])
        # A broken unit line stays in the matrix and triggers check_row_origin.
        # Validate the measurements below it without assigning a unit.
        data = grid[1:]
        if data and _uncertain_unit_row([s.text if s else None for s in data[0]]):
            data = data[1:]
        if (len(data) < 3 or len(grid[0]) < 3 or any(not s or is_numeric_cell(s.text) for s in grid[0])
                or any(not row[0] or is_numeric_cell(row[0].text)
                       or sum(bool(s and is_numeric_cell(s.text)) for s in row[1:]) < 2 for row in data)):
            return []
        top = min(s.bounds[1] for s in grid[0])
        bottom = max(s.bounds[3] for s in grid[-1] if s)
        if (not 0 <= top - caption.bounds[3] <= 7 * height
                or abs(grid[0][0].bounds[0] - caption.bounds[0]) > 2 * height):
            return []
        # A split may not abandon units, row labels or an intervening reading.
        included = {id(w) for row in grid for s in row if s for w in s.words}
        if any(id(w) not in included and caption.bounds[3] < _midpoint(w) <= bottom + height
               for w in side):
            return []
        head = candidates[0][0][0]
        candidates[0][0][0] = replace(head, preceding_words=tuple(caption.words) + head.preceding_words)
        grids.append(candidates[0])
        vertical.append((top, bottom))
    (t1, b1), (t2, b2) = vertical
    if min(b1, b2) - max(t1, t2) < .6 * min(b1 - t1, b2 - t2):
        return []
    return grids


_PROSE_HEADING = re.compile(
    r"(?:abstract|introduction|discussion|conclusions?|results and discussion|摘要|引言|讨论|结论|结果与讨论)[:：]?", re.I)


def _table_beside_prose(words: list[dict], *, native: bool = False) -> Iterator[list[list[Span | None]]]:
    """Retry a captioned half-page only across a continuous, empty gutter."""
    if not any(w["raw_text"].casefold().startswith(("tab", "表")) for w in words):
        return
    boxes = sorted(w["bbox_pixels"] for w in words)
    height = median(b[3] - b[1] for b in boxes)
    left, right = boxes[0][0], max(b[2] for b in boxes)
    end = left
    gaps = []
    for x, _, stop, _ in boxes:
        mid = (x + end) / 2
        if x - end >= 3 * height and abs(mid - (left + right) / 2) <= (right - left) / 6:
            gaps.append((x - end, mid))
        end = max(end, stop)
    if not gaps:
        return
    cut = max(gaps)[1]
    line_gap = max(4, (.85 if native else 1.8) * height)
    captions = [s for _, spans in _visual_lines(words, height, line_gap)
                for s in spans if _CAPTION.match(s.text)]
    if len(captions) != 1:
        return
    side = captions[0].bounds[0] < cut
    region, other = [], []
    for w in words:
        (region if (w["bbox_pixels"][0] < cut) == side else other).append(w)
    grids = list(_aligned_region(region, Counter(), native=native))
    if len(grids) != 1:
        return
    grid = grids[0]
    if (len(grid) < 4 or len(grid[0]) < 3 or any(None in row for row in grid)
            or any(is_numeric_cell(s.text) for s in grid[0])
            or any(sum(is_numeric_cell(s.text) for s in row[1:]) < 2 for row in grid[1:])):
        return
    # Require repeated fractional measurements in two distinct columns.
    # Line numbers and page references alone cannot establish a table.
    supported = sum(sum(is_numeric_cell(s.text) and bool(re.search(r"\d[.,]\d", s.text))
                        for s in column) >= max(3, len(grid) // 2)
                    for i, column in enumerate(zip(*grid[1:])) if i)
    top = min(s.bounds[1] for s in grid[0])
    bottom = max(s.bounds[3] for s in grid[-1])
    if supported < 2 or not 0 <= top - captions[0].bounds[3] <= 7 * height:
        return
    # Slant can detach an entire column of labels into single-word lines.
    # Never retry with just the remaining numbers or lose a line of units.
    included = {id(w) for row in grid for s in row for w in s.words}
    if any(id(w) not in included and top - height <= _midpoint(w) <= bottom + height
           for w in region):
        return
    # Do not drop another measurement column or notes aligned with the grid.
    prose_lines = 0
    section = False
    for y, spans in _visual_lines(other, height, line_gap):
        if top - height <= y <= bottom + height:
            if any(is_numeric_cell(s.text) for s in spans):
                return
            if (len(spans) == 1 and abs(y - top) <= height
                    and _PROSE_HEADING.fullmatch(spans[0].text)):
                section = True
            prose_lines += any(_prose(s) for s in spans)
    if (section and prose_lines >= 2) or (not native and prose_lines > len(grid)):
        grid[0][0] = replace(grid[0][0], adjacent_prose=True)
        yield grid


def aligned_candidates(words: list[dict], rejected: Counter, *,
                       native: bool = False, external_title: bool = False) -> Iterator[list[list[Span | None]]]:
    # Keep whitespace-only grid strokes in the TSV, out of the values.
    rules = () if native else tuple(sorted(
        (box for w in words if not w["raw_text"].strip() and (box := w["bbox_pixels"])
         and box[2] - box[0] >= 12 * (box[3] - box[1])), key=lambda box: box[1]))
    words = [w for w in words if w["raw_text"].strip()]
    if not words:
        return
    if not native and (pair := _adjacent_tables(words)):
        yield from pair
        return
    found = False
    for grid in _aligned_region(words, rejected, native=native, external_title=external_title, rules=rules):
        found = True
        yield grid
    if not found:
        yield from _table_beside_prose(words, native=native)
