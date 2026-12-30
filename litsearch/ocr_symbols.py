"""Read-only OCR symbol checks. Report uncertain marks without replacing text."""
from __future__ import annotations

import re
from collections import Counter, defaultdict
from itertools import groupby, islice


SIMPLE_NUMBER = re.compile(
    r"(?P<sign>[+−-]?)\s*(?P<number>\d+(?:[.,]\d+)?|[.,]\d+)"
    r"\s*(?P<unit>[a-zA-Z%µμ°][a-zA-Z%µμ°0-9./\-]{0,12})?[*†]?"
)


def _digit_masks(image, cell):
    """Return unambiguous, separated prints for one decimal token, or nothing."""
    text = cell["raw_text"]
    if (not cell["row"] or not cell["column"] or len(cell["word_records"]) != 1
            or not re.fullmatch(r"[0-9]{1,5}[.,][0-9]{1,5}", text)):
        return ()
    word, = cell["word_records"]
    x, y, r, z = word["bbox_pixels"]
    height = z - y
    if (word["raw_text"] != text or not 8 <= height <= 96 or not 1.5 * height < r - x < 11 * height
            or x < 0 or y < 0 or r > image.width or z > image.height):
        return ()
    from PIL import Image

    digits = text.replace(".", "").replace(",", "")
    masks = []
    with image.crop((x, y, r, z)) as crop, crop.convert("L") as gray:
        dark, light = gray.getextrema()
        if light - dark < 72:
            return ()
        with gray.point(lambda p: 255 if p < dark + .55 * (light - dark) else 0) as ink:
            start = 0
            for occupied, band in groupby(ink.getprojection()[0]):
                end = start + sum(1 for _ in band)
                if occupied:
                    with ink.crop((start, 0, end, height)) as mark:
                        a, b, c, d = mark.getbbox()
                        if d - b > .52 * height:  # ignore small punctuation
                            if len(masks) == len(digits):
                                return ()
                            with mark.crop((a, b, c, d)) as glyph, glyph.resize((8, 14), Image.Resampling.BOX) as tile:
                                bits = sum(1 << i for i, v in enumerate(tile.tobytes()) if v >= 128)
                            masks.append((digits[len(masks)], c - a, d - b, bits))
                start = end
    return masks if len(masks) == len(digits) else ()


def _shape_conflict(index, digit, width, height, mask, peers):
    """Require the same competing print in two other cells with a clear separation."""
    nearest = 113
    other = defaultdict(dict)
    for pos, label, w, h, pattern in peers:
        if pos == index or abs(h - height) > max(2, .14 * height) or abs(w - width) > max(2, .12 * height):
            continue
        distance = (pattern ^ mask).bit_count()
        if label == digit:
            nearest = min(nearest, distance)
        elif distance <= 22:
            matches = other[label]
            matches[pos] = min(matches.get(pos, 113), distance)
    rivals = sorted(sorted(matches.values())[1] for matches in other.values() if len(matches) >= 2)
    # Out of 112 pixels, allow 10 differences and require a 12-pixel margin
    # over both the stated digit and any other repeated alternative.
    return (bool(rivals) and rivals[0] <= 10 and nearest >= rivals[0] + 12
            and (len(rivals) == 1 or rivals[1] >= rivals[0] + 12))


def check_digit_shapes(cells, image):
    """Compare nearby decimal readings in bounded groups. Never infer a replacement."""
    if image is None or getattr(image, "mode", None) not in ("1", "L", "RGB", "RGBA", "CMYK"):
        return
    printed = ((cell, masks) for cell in cells if (masks := _digit_masks(image, cell)))
    while group := list(islice(printed, 32)):
        peers = [(i, *m) for i, (_, masks) in enumerate(group) for m in masks]
        for i, (cell, masks) in enumerate(group):
            if any(_shape_conflict(i, *m, peers) for m in masks):
                cell["review_flags"].append("check_digit_shape")


def _ink_before_fraction(image, bbox) -> bool:
    """Check the margin immediately before a bare decimal. Never infer a digit."""
    x, top, _, bottom = bbox
    h = bottom - top
    if (image is None or not 7 <= h <= 180 or x < h or x > image.width
            or top < 0 or bottom > image.height):
        return False
    with image.crop((x - h, top, x, bottom)) as strip, strip.convert("L") as gray:
        dark, light = gray.getextrema()
        if light - dark < 64:
            return False
        with gray.point(lambda p: 255 if p < dark + .55 * (light - dark) else 0) as mask:
            box = mask.getbbox()
            if not box:
                return False
            left, a, right, b = box
            return (right >= .68 * h and b - a >= .55 * h and right - left >= .25 * h
                    and .06 <= mask.histogram()[255] / (h * h) <= .65)


def _lower_crossbar(image, bbox) -> bool:
    """Check for a second short stroke below a plus. Never decide the operator."""
    a, b, c, d = bbox
    width, height = c - a, d - b
    if image is None or not (7 <= height <= 96 and 4 <= width <= 1.65 * height):
        return False
    pad = max(3, round(.42 * height))
    box = (a - pad, b - 1, c + pad, d + pad)
    if box[0] < 0 or box[1] < 0 or box[2] > image.width or box[3] > image.height:
        return False
    with image.crop(box) as region, region.convert("L") as gray:
        dark, light = gray.getextrema()
        if light - dark < 72:
            return False
        threshold = dark + .55 * (light - dark)
        pixels = gray.load()
        bands, stems = [], []
        center = (gray.width - 1) / 2
        for y in range(gray.height):
            line = [x for x in range(gray.width) if pixels[x, y] < threshold]
            if not line:
                continue
            middle = (line[-1] + line[0]) / 2
            size = line[-1] + 1 - line[0]
            if abs(middle - center) > .22 * height:
                continue
            if size <= .32 * height:
                stems.append(y)
            elif (size >= max(.48 * height, .56 * width) and len(line) >= .82 * size
                  and line[0] > 0 and line[-1] < gray.width - 1):
                if bands and bands[-1][1] + 1 == y:
                    bands[-1][1] = y
                    bands[-1][2] = max(bands[-1][2], size)
                else:
                    bands.append([y, y, size])
    if len(bands) != 2:
        return False
    (first, end, span), (lower, last, base) = bands
    return (.25 * height <= first - 1 <= .64 * height and .27 * height <= lower - end <= .84 * height
            and .68 * height <= last <= 1.28 * height and .78 * span <= base <= 1.24 * span
            and sum(y < first for y in stems) >= .18 * height
            and sum(end < y < lower for y in stems) >= .15 * height)


_SUSPECT_PAIR = re.compile(
    r"\d[.,]\s*\d+(?:(?:\s*(?:[+−|=£士土十上]|[Il|士土十上]\s*\+|\+\s*[士土十上])\s*|\s+)"
    r"\d+[.,]\s*\d+|\s+\+\s+0\d{1,3}\b)"
)
_PAIR = re.compile(r"[−+-]?\d{1,10}(?:[.,]\d+)?\s*[+±]\s*\d+(?:[.,]\d+)?")
_DAMAGED_PAIR = re.compile(
    r"[−+-]?\d+[.,]\d{4,}[.,]\d{1,3}"  # two decimals joined by a misread delimiter
    r"|[−+-]?\d+[.,]\s*\d+\s*(?:[Il|]\s*\+|\+\s*[£=]\s*\d+[.,]\d+)"
    r"|[−+-]?\d+(?:[.,]\d+)?\s*[a-zA-Zµμ%]{1,5}\s+[−+-]?\d+[.,]\d+"
)
_EXPONENT = re.compile(r"""[−+-]?\d+(?:[.,]\d+)?\s*[xX×]\s*10\s*(?:[+−-]?\s*\d{1,3}['"?]?|[?°])""")


def _detached_bar(image, bbox) -> bool:
    """Inspect the first glyph for a short bar separated from the strokes above."""
    if image is None:
        return False
    x, y, r, b = bbox
    h = b - y
    if not (8 <= h <= 140 and x > 0 and x < r <= image.width and y > 1 and b + 3 <= image.height):
        return False
    box = (x - 1, y - 2, min(r + 1, x + round(1.4 * h), image.width), b + 3)
    with image.crop(box) as region, region.convert("L") as gray:
        dark, light = gray.getextrema()
        if light - dark < 72:
            return False
        threshold = dark + .6 * (light - dark)
        pixels = gray.load()
        ink = [any(pixels[i, j] < threshold for j in range(gray.height)) for i in range(gray.width)]
        start = next((i for i, v in enumerate(ink) if v), None)
        if start is None or start > .25 * h + 1:
            return False
        stop = next((i for i in range(start, gray.width) if not ink[i]), gray.width)
        width = stop - start
        if not .32 * h <= width <= 1.3 * h:
            return False
        rows = [[i - start for i in range(start, stop) if pixels[i, j] < threshold] for j in range(gray.height)]
    counts = list(map(len, rows))
    last = max(i for i, count in enumerate(counts) if count)
    gap = next((i for i in range(last, -1, -1) if not counts[i]), 0)
    if (last < .78 * h or gap < .59 * h or not .04 * h <= last - gap <= .32 * h
            or max(counts[gap:]) < .73 * width):
        return False
    above = max((i for i in range(gap) if counts[i]), default=0)
    if above < .42 * h or gap - above > .36 * h or sum(bool(c) for c in counts[:gap]) < .36 * h:
        return False
    # A faint serif 2 can also have a disconnected base. Both tips of an
    # angle return to the same side of the glyph, away from its centre.
    top = next(row for row in rows if row)
    tips = [sum(row) / len(row) for row in (top, rows[above])]
    return max(tips) < .42 * (width - 1) or min(tips) > .58 * (width - 1)


def _triangle_base(image, bbox) -> bool:
    """A hollow leading triangle with a baseline can be mistaken for a capital A."""
    x, y, right, bottom = bbox
    h = bottom - y
    if (image is None or image.mode not in ("1", "L", "RGB", "RGBA", "CMYK")
            or not 10 <= h <= 128 or not (0 <= x < right <= image.width and 0 <= y < bottom <= image.height)):
        return False
    right = min(right, x + round(1.5 * h))
    with image.crop((x, y, right, bottom)) as region, region.convert("L") as gray:
        dark, light = gray.getextrema()
        if light - dark < 72:
            return False
        with gray.point(lambda p: 255 if p < dark + .55 * (light - dark) else 0) as mask:
            xs, _ = mask.getprojection()
            if not any(xs):
                return False
            left = xs.index(1)
            end = xs.index(0, left) if 0 in xs[left:] else mask.width
            width = end - left
            if left > .12 * h or not .36 * h <= width <= 1.3 * h:
                return False
            pixels = mask.load()
            rows = [[i - left for i in range(left, end) if pixels[i, j]] for j in range(h)]
    occupied = [j for j, row in enumerate(rows) if row]
    rows = rows[occupied[0]:occupied[-1] + 1]
    size = len(rows)
    if not .5 * size <= width <= 1.25 * size or size < .62 * h or not all(rows):
        return False
    tip = rows[round(.1 * (size - 1))]
    if min(tip) < .18 * width or max(tip) > .82 * width or len(tip) > .52 * width:
        return False
    # An ordinary A has the bar in its middle. A distinct underline
    # or a filled triangle is insufficient evidence.
    for line in rows[round(.4 * size):round(.8 * size)]:
        if len(line) > .84 * (line[-1] - line[0] + 1):
            return False
    return any(len(line) >= .8 * width for line in rows[round(.85 * (size - 1)):])


def check_symbols(cell, image):
    text = cell["raw_text"]
    if len(text) >= 80:
        return
    data = cell["row"] and cell["column"]
    if image is not None and "A" in text:
        for index, word in enumerate(cell["word_records"]):
            if word["raw_text"].startswith("A") and _triangle_base(image, word["bbox_pixels"]):
                cell["review_flags"].append("check_triangle")
                cell["symbol_evidence"] = {"word_index": index, "observation": "hollow_triangle_with_base"}
                break
    if (_SUSPECT_PAIR.search(text) or (data and "+" in text and _PAIR.fullmatch(text))
            or (data and _DAMAGED_PAIR.fullmatch(text))):
        cell["review_flags"].append("check_number_pair")
        words = cell["word_records"]
        if (len(words) == 3 and words[1]["raw_text"] == "+" and
                all(SIMPLE_NUMBER.fullmatch(w["raw_text"]) for w in (words[0], words[2])) and
                _lower_crossbar(image, words[1]["bbox_pixels"])):
            cell["review_flags"].append("check_lower_bar")
            cell["symbol_evidence"] = {"word_index": 1, "observation": "short_bar_below_cross"}
    if not data:
        return
    if re.fullmatch(r"[+−-]?\d+[.,]\s*\d+\s*[=＝]", text):
        cell["review_flags"].append("check_unit_marker")
    elif re.fullmatch(r"[一ー–—=]\s*\d+[.,]\s*\d+(?:\s*[A-Za-z]{1,8})?", text):
        cell["review_flags"].append("check_sign_shape")
    elif re.match(r"[+−-]?\d+[.,]{2}\d", text):
        cell["review_flags"].append("check_number_format")
    elif _EXPONENT.fullmatch(text):
        cell["review_flags"].append("check_exponent")
    elif (re.fullmatch(r"(?:[<>]\s*|2)\d+(?:[.,-]\d+)?", text)
          and _detached_bar(image, cell["word_records"][0]["bbox_pixels"])):
        cell["review_flags"].append("check_bound_bar")
    elif (re.fullmatch(r"[.,]\s*\d+(?:\s*[A-Za-z%µμ°]{1,8})?", text)
          and _ink_before_fraction(image, cell["word_records"][0]["bbox_pixels"])):
        cell["review_flags"].append("check_leading_ink")


_LABEL = re.compile(r"([A-Za-z]{1,16}[-_]?)([0-9]{1,8})")
_LOOKALIKE = str.maketrans("Il|!iOo", "1111100")


def _check_label_digits(cells):
    """Flag ambiguous letters only in a series anchored by a literal numbered label."""
    labels = [(c, c["raw_text"].strip()) for c in cells if c["row"] and len(c["raw_text"]) <= 25]
    for step in (1, -1):
        # A series has a common prefix and constant difference between the
        # suffix and the signed row index. Never emit a reconstructed ID.
        anchors = Counter((m[1], int(m[2]) - step * c["row"])
                          for c, text in labels if (m := _LABEL.fullmatch(text)))
        if not anchors:
            return
        suspect = defaultdict(list)
        for cell, text in labels:
            for size in range(1, min(len(text), 9)):
                suffix = text[-size:]
                digits = suffix.translate(_LOOKALIKE)
                if not digits.isascii() or not digits.isdecimal():
                    break
                if digits != suffix:
                    key = (text[:-size], int(digits) - step * cell["row"])
                    if key in anchors:
                        suspect[key].append(cell)
        for key, matches in suspect.items():
            if anchors[key] + len(matches) >= 3:
                for cell in matches:
                    if "check_label_digits" not in cell["review_flags"]:
                        cell["review_flags"].append("check_label_digits")


def check_column_symbols(cells):
    """Use repeated patterns only as review hints for outliers in the same data column."""
    if len(cells) < 3:
        return
    if not cells[0]["column"]:
        _check_label_digits(cells)
        return
    data = [c for c in cells if c["row"] and len(c["raw_text"]) < 80]
    limits = sum(bool(re.match(r"[<>≤≥]\s*\d", c["raw_text"])) for c in data)
    pairs = sum(bool(_PAIR.fullmatch(c["raw_text"])) for c in data)
    for cell in data:
        text = cell["raw_text"]
        if limits >= 2 and re.fullmatch(r"[£$]\s*\d+(?:[.,]\d+)?", text):
            cell["review_flags"].append("check_bound_symbol")
        if (pairs >= 3 and 2 * pairs > len(data)
                and re.fullmatch(r"\d{3,}(?:[.,]\d+)?|\d+[.,]\d{4,}|\d+\s+(?:t\s+)?\d+[.,]\d+", text)):
            cell["review_flags"].append("check_pair_pattern")
