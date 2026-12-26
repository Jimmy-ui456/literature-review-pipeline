"""Exclude ink that is wholly outside its enclosing PDF Form XObject."""
from __future__ import annotations

import math
from collections import Counter


class FormTextHold(ValueError):
    """Text extracted from a PDF form may not be part of its visible drawing."""


def _bounds(raw):
    # The two points are opposite corners, even when the writer uses top-left
    # first. They are not a starting point and a pair of distances.
    x0, y0, x1, y1 = map(float, raw)
    if not all(map(math.isfinite, (x0, y0, x1, y1))) or x0 == x1 or y0 == y1:
        raise ValueError("invalid form box")
    return min(x0, x1), min(y0, y1), max(x0, x1), max(y0, y1)


class PaintedForms:
    """Collect objects used by Do operators, resolving each name in its own scope."""

    def __init__(self, page):
        self.page = page
        self.stack = [page]
        self.forms = {}

    def enter(self, args):
        parent = self.stack[-1]
        self.stack.append(None)
        if not args or not parent or "/Resources" not in parent:
            return
        resources = parent["/Resources"]
        if "/XObject" not in resources or args[0] not in resources["/XObject"]:
            return
        obj = resources["/XObject"][args[0]]
        if obj.get("/Subtype") == "/Form":
            self.stack[-1] = obj

    def text_shown(self):
        obj = self.stack[-1]
        if len(self.stack) > 1 and obj is not None and len(self.forms) <= 128:
            self.forms[id(obj)] = obj

    def leave(self, op, args, cm, tm):
        if op == b"Do" and len(self.stack) > 1:
            self.stack.pop()

    def check(self):
        if len(self.forms) > 128:
            raise FormTextHold
        for form in self.forms.values():
            try:
                _check_one_form(self.page, form)
            except FormTextHold:
                raise
            except Exception as exc:
                # If the separate form pass fails, do not splice unrelated
                # pages around an unreadable section into a single quotation.
                raise FormTextHold from exc


def _check_one_form(page, form):
    left, lower, right, upper = _bounds(form["/BBox"])
    outside = False
    nested = 0

    def before(op, args, cm, tm):
        nonlocal nested
        if op == b"Do":
            nested += 1

    def after(op, args, cm, tm):
        nonlocal nested
        if op == b"Do":
            nested -= 1

    def visit(value, cm, tm, _font, size):
        nonlocal outside
        if (nested or outside or not value.strip() or cm[1] or cm[2] or tm[1] or tm[2]
                or min(cm[0], cm[3], tm[0], tm[3], size) <= 0):
            return
        x, y = cm[4] + tm[4] * cm[0], cm[5] + tm[5] * cm[3]
        # A callback gives a run origin, not a glyph box. Leave room for
        # ascenders, offsets and the entire run if it starts to the left.
        pad = 2 + 2 * size * max(cm[0] * tm[0], cm[3] * tm[3])
        outside = (y < lower - pad or y > upper + pad or x > right + pad
                   or x + (len(value) + 1) * pad < left)

    # Nested visitor errors may be swallowed by pypdf. Raise after the pass.
    page.extract_xform_text(form, visitor_operand_before=before, visitor_operand_after=after, visitor_text=visit)
    if outside:
        raise FormTextHold


def _box(node, resources):
    from pdfminer.pdftypes import resolve1
    from pdfminer.psparser import literal_name

    source = resolve1(resources.get(node.name))
    if not source or literal_name(source.get("Subtype")) != "Form":
        return None
    raw = resolve1(source.get("BBox"))
    if not isinstance(raw, (list, tuple)) or len(raw) != 4:
        return None
    x0, y0, x1, y1 = _bounds(raw)
    a, b, c, d, e, f = node.matrix
    if b or c or min(a, d) <= 0:
        return None
    box = x0 * a + e, y0 * d + f, x1 * a + e, y1 * d + f
    return box if all(map(math.isfinite, box)) else None


def visible_form_page(page):
    """Filter only unambiguous, fully clipped direct children of an axis-aligned form."""
    media = getattr(page, "mediabox", None)
    objects = getattr(getattr(page, "page_obj", None), "resources", None)
    if (getattr(page, "rotation", 0) or not isinstance(media, (list, tuple)) or tuple(media[:2]) != (0, 0)
            or not isinstance(objects, dict) or "XObject" not in objects):
        return page, {}
    from pdfminer.layout import LTChar, LTCurve, LTFigure, LTLine, LTRect
    from pdfminer.pdftypes import resolve1

    resources = resolve1(objects["XObject"])
    if not isinstance(resources, dict):
        return page, {}
    kinds = {LTChar: "char", LTLine: "line", LTRect: "rect", LTCurve: "curve"}
    outside = Counter()
    for node in page.layout:
        if not isinstance(node, LTFigure):
            continue
        try:
            box = _box(node, resources)
        except (AttributeError, KeyError, TypeError, ValueError, OverflowError):
            continue
        if not box:
            continue
        left, lower, right, upper = box
        for child in node:
            kind = kinds.get(type(child))
            if not kind:
                continue
            x0, y0, x1, y1 = child.bbox
            pad = max(2, getattr(child, "size", 0), getattr(child, "linewidth", 0) or 0)
            if x1 < left - pad or x0 > right + pad or y1 < lower - pad or y0 > upper + pad:
                outside[kind, x0, y0, x1, y1] += 1
    if not outside:
        return page, {}

    def key(obj):
        return (obj["object_type"], obj["x0"], obj["y0"], obj["x1"], obj["y1"])

    # Layout flattening loses parentage. Keep co-located visible copies intact
    # when fewer objects were clipped than the page contains at those bounds.
    total = Counter(k for kind in kinds.values() for obj in page.objects.get(kind, ())
                    if (k := key(obj)) in outside)
    excluded = {k for k, count in outside.items() if count == total[k]}
    counts = Counter()
    for k in sorted(excluded):
        counts[k[0]] += outside[k]
    if not counts:
        return page, {}
    filtered = page.filter(lambda obj: obj["object_type"] not in kinds.values() or key(obj) not in excluded)
    return filtered, dict(counts)
