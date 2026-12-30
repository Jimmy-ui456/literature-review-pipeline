"""Check tilted measurement rows without changing OCR evidence."""
from __future__ import annotations

import math
import re
from collections import Counter
from contextlib import contextmanager
from dataclasses import dataclass, replace
from statistics import median

from .ocr_layout import (Span, _UNIT_SUFFIX, _visual_lines, aligned_candidates, is_numeric_cell,
                         join_header_units, supported_caption)


_MAX_RECOVERY_ANGLE = 3.0


@dataclass
class TiltedLayout:
    angle: float
    words: list[dict]
    rows: list[list[Span | None]] | None
    conflict: bool = False

    @property
    def can_recover(self) -> bool:
        return abs(self.angle) <= _MAX_RECOVERY_ANGLE


def _rotation(image) -> float | None:
    """Find an isolated horizontal ink peak on a bounded grayscale thumbnail."""
    from PIL import Image

    scale = min(1., 900 / max(image.size))
    width, height = round(image.width * scale), round(image.height * scale)
    if min(width, height) < 60:
        return None
    gray = image.resize((width, height), Image.Resampling.BOX).convert("L")
    ink = gray.point([max(0, 215 - i) for i in range(256)])

    def score(step):
        slope = math.tan(math.radians(step / 20))
        # Sample parallel lines in the thumbnail only. The parser still
        # reads the original words and checks symbols on the original scan.
        sample = ink.transform(ink.size, Image.Transform.AFFINE, (1, 0, 0, slope, 1, -slope * width / 2))
        profile = sample.resize((1, height), Image.Resampling.BOX).tobytes()
        return sum(v * v for v in profile)

    # Coarse sweep, then refine by 0.05 degrees. A boundary maximum,
    # a competing angle or a negligible improvement is insufficient.
    # A steep scan can also create a shallow peak when adjacent
    # columns line up one row apart. Look outside the accepted band.
    scores = {k: score(k) for k in range(-120, 121, 5)}
    best = max(scores, key=scores.get)
    if not best or abs(best) >= 115 or scores[best] <= 1.1 * scores[0]:
        return None
    for step in range(best - 4, best + 5):
        if step not in scores:
            scores[step] = score(step)
    best = max(scores, key=scores.get)
    competitor = max(value for step, value in scores.items() if abs(step - best) >= 12)
    if 7 <= abs(best) <= 110 and scores[best] > 1.08 * competitor:
        return best / 20
    return None


@contextmanager
def check_raster(image, max_pixels):
    """Prepare a separate check image. Never replace the primary raster or clip its edges."""
    from PIL import Image

    angle = _rotation(image)
    if angle is None:
        yield image, {"status": "no_stable_angle"}
        return
    theta = math.radians(angle)
    sn, cs = abs(math.sin(theta)), math.cos(theta)
    # Pillow rounds the extrema outwards on both sides. Bound the canvas
    # before converting or rotating a potentially very large page.
    width = math.ceil(image.width * cs + image.height * sn) + 2
    height = math.ceil(image.width * sn + image.height * cs) + 2
    if width * height > max_pixels:
        yield image, {"status": "pixel_limit"}
        return
    with image.convert("L") as gray:
        if "A" in image.getbands() or "transparency" in image.info:
            with image.convert("RGBA") as rgba, rgba.getchannel("A") as alpha:
                gray.paste(255, mask=alpha.point(lambda a: 255 - a))
        with gray.rotate(angle, expand=True, resample=Image.Resampling.BICUBIC, fillcolor=255) as check:
            yield check, {"status": "applied", "degrees_ccw": angle, "source_size_pixels": list(image.size),
                          "coordinates": "rotated_image_pixels_top_left", "resampling": "grayscale_bicubic"}


def projected_words(words, center, sn, cs):
    """Rotate word centers for grouping, retaining the original objects."""
    cx, cy = center
    for word in words:
        x0, y0, x1, y1 = word["bbox_pixels"]
        x, y = (x0 + x1) / 2 - cx, (y0 + y1) / 2 - cy
        dx, dy = x * (cs - 1) + y * sn, y * (cs - 1) - x * sn
        yield {**word, "_original": word, "bbox_pixels": [x0 + dx, y0 + dy, x1 + dx, y1 + dy]}


def original_span(span: Span) -> Span:
    words = [w["_original"] for w in span.words]
    return replace(span, words=words, bounds=Span.from_words(words).bounds,
                   dividers=tuple(w["_original"] for w in span.dividers),
                   preceding_words=tuple(w["_original"] for w in span.preceding_words))


def _measurement_pair(rows):
    """A pre-existing pair of labeled numeric columns, not just aligned prose."""
    return (len(rows) >= 4 and len(rows[0]) == 2
            and all(s and _UNIT_SUFFIX.search(s.text) for s in rows[0])
            and rows[0][0].text != rows[0][1].text
            and sum(all(s and is_numeric_cell(s.text) for s in row) for row in rows[1:]) >= 3)


def _preserves_pair(prior, proposed):
    """Without a caption, require every original cell at the same row and relative column."""
    if len(proposed) != len(prior) or len(proposed[0]) <= 2:
        return False
    if any(not row[0] or is_numeric_cell(row[0].text) for row in proposed):
        return False

    def tokens(cell):
        return [id(w) for w in cell.words] if cell else []

    return all(tokens(old[j]) == tokens(new[j + 1])
               for old, new in zip(prior, proposed) for j in range(2))


def _row_conflict(prior, lines, height, pair):
    """Look for repeated disagreements, not one raised symbol or noisy word."""
    positions = {id(w["_original"]): (i, j) for i, line in enumerate(lines)
                 for j, s in enumerate(line) for w in s.words}
    split = 0
    left = []
    for row in prior[1:]:
        cells = [positions[id(s.words[0])] for s in row if s]
        if len(cells) < 2:
            continue
        if len({i for i, j in cells}) > 1:
            split += 1
        elif pair and cells[0][1] > 0:
            # A pair of measurements can remain internally consistent
            # while losing every row label and part of the first value.
            left.append(lines[cells[0][0]][0].bounds[0])
    return (split >= 3 and 2 * split >= len(prior) - 1
            or len(left) >= 3 and 2 * len(left) >= len(prior) - 1 and max(left) - min(left) <= height)


def tilted_grid(image, words: list[dict], prior: list) -> TiltedLayout | None:
    """Require a caption or a pair of previously grouped measurement columns."""
    if (image is None or image.mode not in ("1", "L", "RGB", "RGBA", "CMYK")
            or not 8 <= len(words) <= 2000 or len(prior) > 1):
        return None
    visible = [w for w in words if w["raw_text"].strip()]
    pair = bool(prior) and _measurement_pair(prior[0])
    if not pair and not any(re.match(r"^(?:(?:table|tab\.?)\b|表)", w["raw_text"], re.I) for w in visible):
        return None
    if sum(any(c.isdecimal() for c in w["raw_text"]) for w in visible) < 4:
        return None
    angle = _rotation(image)
    if angle is None or (abs(angle) > _MAX_RECOVERY_ANGLE and not prior):
        return None
    height = median(w["bbox_pixels"][3] - w["bbox_pixels"][1] for w in visible)
    radians = math.radians(angle)
    sn, cs = math.sin(radians), math.cos(radians)
    if abs(sn) * image.width < .5 * height:
        return None
    layout = list(projected_words(visible, (image.width / 2, image.height / 2), sn, cs))
    lines = [line for _, line in _visual_lines(layout, height, 1.8 * height)]
    captions = [s for row in lines for s in row if supported_caption(s.text)]
    if len(captions) > 1 or (not captions and not pair):
        return None
    # Strong peaks outside the recovery band can veto contradictory
    # assignments but cannot create a new grid.
    rows = None
    if abs(angle) <= _MAX_RECOVERY_ANGLE:
        rows = _tilted_rows(layout, captions[0] if captions else None, height, image.width, sn, prior)
    if not rows and prior and _row_conflict(prior[0], lines, height, pair):
        return TiltedLayout(angle, layout, None, conflict=True)
    if not rows and (not captions or abs(angle) > _MAX_RECOVERY_ANGLE):
        return None
    return TiltedLayout(angle, layout, rows)


def _tilted_rows(layout, caption, height, image_width, sn, prior):
    grids = list(aligned_candidates(layout, Counter()))
    if len(grids) != 1:
        return None
    rows = join_header_units(grids[0])
    if any(c and is_numeric_cell(c.text) for c in rows[0][1:]):
        return None
    # A second or third line of a title can otherwise shift every
    # measurement down a row. Leave such cases to the physical rules.
    if not rows[1][0] or not any(c and is_numeric_cell(c.text) for c in rows[1][1:]):
        return None
    top = min(c.bounds[1] for c in rows[0] if c)
    if caption and not 0 <= top - caption.bounds[3] <= 6 * height:
        return None
    wide = 0
    for row in rows[1:]:
        if not row[0] or not row[-1] or not any(c and is_numeric_cell(c.text) for c in row[1:]):
            continue
        width = row[-1].bounds[2] - row[0].bounds[0]
        wide += width >= .45 * image_width and abs(sn) * width >= .45 * height
    if wide < 3:
        return None
    proposed = [[original_span(c) if c else None for c in row] for row in rows]
    if not caption and not _preserves_pair(prior[0], proposed):
        return None
    if prior:
        def members(grid):
            return {id(w) for row in grid for c in row if c for w in c.words}

        if not members(prior[0]).issubset(members(proposed)):
            return None
    return proposed
