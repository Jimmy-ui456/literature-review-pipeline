"""Preserve numeric typography in PDF text and flag table superscripts and subscripts."""
from __future__ import annotations

import math
import re
from dataclasses import dataclass

from .pdf_forms import PaintedForms
from .quantities import superscript_digits


_BASE = re.compile(r"(?:^|[^\w.]|[×x])10$")
_EXPONENT = re.compile(r"[+−-]?[0-9]{1,3}")
_UNIT = re.compile(
    r"(?:[%‰‱°℃]|(?:[fpnμµumckMGT]?(?:W|A|V|Hz|J|m|L|s|g|Pa|Ω|eV|mol)|K|dB|ppm)(?![A-Za-z]))"
)


def _script_runs(line: list[dict]):
    """Find smaller characters above or below an adjacent base, without interpreting them."""
    for i, (base, first) in enumerate(zip(line, line[1:]), 1):
        if not (base["text"][-1].isalnum() or base["text"][-1] in ")]）"):
            continue
        h = base["bottom"] - base["top"]
        small = first["bottom"] - first["top"]
        gap = first["x0"] - base["x1"]
        if not (.4 * h <= small <= .89 * h and -.1 * h <= gap <= .65 * h):
            continue
        raised = first["top"] < base["top"] and .23 * h <= base["bottom"] - first["bottom"] <= .8 * h
        lowered = (gap <= .25 * h and first["top"] - base["top"] >= .25 * h
                   and .065 * h <= first["bottom"] - base["bottom"] <= .48 * h)
        if not (raised or lowered):
            continue
        pattern = r"[+−-]|\d+" if raised else r"[a-zA-Zα-ωΑ-Ω]|\d+"
        end = i
        while end < len(line):
            g = line[end]
            if (not re.fullmatch(pattern, g["text"])
                    or abs(g["bottom"] - first["bottom"]) > .1 * h
                    or abs(g["top"] - first["top"]) > .1 * h
                    or (end > i and not -.1 * h <= g["x0"] - line[end - 1]["x1"] <= .4 * h)):
                break
            end += 1
        number = "".join(g["text"] for g in line[i:end])
        if re.fullmatch(r"[+−-]?\d+" if raised else r"(?:[a-zA-Zα-ωΑ-Ω]{1,3}|\d+)", number):
            yield i, end, "superscript" if raised else "subscript"


def table_scripts(raw: str, glyphs: list[dict]) -> tuple[str, list[str]] | None:
    """Show possible scripts only when the extracted text follows the printed order."""
    if not raw or len(glyphs) < 2:
        return None
    ink = [g for g in glyphs if g["text"].strip() and g["bottom"] > g["top"]]
    if not ink or not all(g.get("upright", True) for g in ink):
        return None
    lines = []
    first = first_height = 0.0
    for g in sorted(ink, key=lambda c: c["top"] + c["bottom"]):
        center = (g["top"] + g["bottom"]) / 2
        height = g["bottom"] - g["top"]
        if not lines or center - first > .68 * max(first_height, height):
            first, first_height = center, height
            lines.append([])
        lines[-1].append(g)
    spans, letters = [], []
    for line in lines:
        line.sort(key=lambda g: g["x0"])
        offsets = [len(letters)]
        for g in line:
            letters.extend("".join(g["text"].split()))
            offsets.append(len(letters))
        spans.extend((offsets[i], offsets[j], typ) for i, j, typ in _script_runs(line))
    if not spans:
        return None
    names = {"superscript": "上标", "subscript": "下标"}
    types = list(dict.fromkeys(kind for _, _, kind in spans))
    flags = ["check_pdf_" + t for t in types]
    # Do not rearrange glyphs if the text layer read scripts first.
    if ("".join(letters) != "".join(raw.split())
            or any(a < prev for (_, prev, _), (a, _, _) in zip(spans, spans[1:]))):
        return "〔疑似" + "和".join(names[t] for t in types) + "，字符顺序请核对原图〕", flags
    positions = [i for i, c in enumerate(raw) if not c.isspace()]
    pieces, start = [], 0
    for a, b, typ in spans:
        pieces.append(raw[start:positions[a]].rstrip())
        pieces.append("〔" + names[typ] + " " + "".join(letters[a:b]) + "〕")
        start = positions[b - 1] + 1
    return "".join(pieces) + raw[start:], flags


@dataclass(slots=True)
class _Run:
    text: str
    start: int
    x: float
    y: float
    height: float
    rise: float


def _attached(base: _Run, power: _Run, unit: _Run) -> bool:
    """Require a short raised span and return to the original baseline."""
    h = base.height
    if (not h or not .44 * h <= power.height <= .88 * h or
            not .85 * h <= unit.height <= 1.15 * h or
            not .18 * h <= power.y - base.y <= .8 * h or abs(unit.y - base.y) > .1 * h):
        return False
    # Text rise (Ts) inside a single text object can keep the same text
    # matrix in all three callbacks, even as the glyph cursor advances.
    if power.rise > base.rise and abs(power.x - base.x) < .02 * h and abs(unit.x - base.x) < .02 * h:
        return True
    # Separate draw operations must also be adjacent on the horizontal axis.
    before = power.x - base.x
    after = unit.x - power.x
    width = len(base.text.rstrip()) * h
    return (.15 * width <= before <= .85 * width and
            .16 * power.height <= after <= (len(power.text.strip()) + .6) * power.height)


def _restore(text: str, runs: list[_Run]) -> str:
    changes = []
    for i in range(1, len(runs) - 1):
        number = runs[i]
        if not _EXPONENT.fullmatch(number.text.strip()):
            continue
        base, unit = runs[i - 1], runs[i + 1]
        if (not _BASE.search(base.text.rstrip()) or not _UNIT.match(unit.text.lstrip())
                or not _attached(base, number, unit)):
            continue
        # Nested forms can send duplicate callbacks. Only change an exact,
        # locally aligned span. Preserve all surrounding words and their order.
        start = base.start + len(base.text.rstrip())
        end = unit.start
        if (not text.startswith(base.text, base.start) or not text.startswith(unit.text, end)
                or text[start:end].strip() != number.text.strip()):
            continue
        changes.append((start, end, superscript_digits(number.text)))
    if not changes:
        return text
    pieces = []
    cursor = 0
    for start, end, replacement in changes:
        pieces.extend((text[cursor:start], replacement))
        cursor = end
    pieces.append(text[cursor:])
    return "".join(pieces)


def measurement_text(page, *, observe=None, observe_text=None) -> str:
    """Use pypdf's existing text pass. Do not interpret a plain 102 as 10²."""
    if getattr(page, "mediabox", None) is None:
        return page.extract_text()
    runs: list[_Run] = []
    offset = 0
    rise = painted_rise = 0.0
    saved = []
    painted = PaintedForms(page)

    def operand(op, args, cm, tm):
        nonlocal rise, painted_rise
        if observe is not None:
            observe(op, args, cm, tm)
        if op == b"Ts" and args:
            rise = float(args[0])
        elif op == b"Do":
            painted.enter(args)
        elif op == b"q":
            saved.append(rise)
        elif op == b"Q":
            rise = saved.pop() if saved else 0.0
        elif op in (b"Tj", b"TJ", b"'", b'"'):
            painted.text_shown()
            painted_rise = rise

    def visit(value, cm, tm, _font, size):
        nonlocal offset
        if observe_text is not None:
            observe_text(value, cm, tm, _font, size)
        start = offset
        offset += len(value)
        if not value.strip() or len(runs) >= 50_000:
            return
        # Limit the inference to horizontal, upright text with simple transforms.
        if cm[1] or cm[2] or tm[1] or tm[2] or min(cm[0], cm[3], tm[0], tm[3], size) <= 0:
            return
        x = cm[4] + tm[4] * cm[0]
        y = cm[5] + (tm[5] + painted_rise * tm[3]) * cm[3]
        height = size * cm[3] * tm[3]
        if all(map(math.isfinite, (x, y, height))):
            runs.append(_Run(value, start, x, y, height, painted_rise))

    text = page.extract_text(visitor_operand_before=operand, visitor_operand_after=painted.leave, visitor_text=visit)
    if text:
        painted.check()
    return _restore(text, runs) if text and offset == len(text) else text
