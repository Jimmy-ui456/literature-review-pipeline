"""One explicitly selected rectangle on the displayed page, in percent."""
from __future__ import annotations

import hashlib
import io
import math
import re
from dataclasses import dataclass


class AreaError(ValueError):
    """A selection cannot be located without risking unrelated text."""


@dataclass(frozen=True)
class PagePreview:
    page: int
    sha256: str
    size: tuple[int, int]
    rgb: bytes


def render_preview(raw: bytes, suffix: str, page_number: int, max_pixels: int) -> PagePreview:
    """Render in the bounded worker. Only clean RGB pixels go to the UI."""
    from PIL import Image

    limit = 1800

    def pixels(image):
        if image.width * image.height > max_pixels:
            raise AreaError("Preview exceeds max_pixels")
        image.thumbnail((limit, limit), Image.Resampling.LANCZOS)
        with Image.new("RGB", image.size, "white") as background, image.convert("RGBA") as rgba:
            background.paste(rgba, mask=rgba)
            return PagePreview(page_number, hashlib.sha256(raw).hexdigest(), image.size, background.tobytes())

    if suffix == ".pdf":
        import pypdfium2 as pdfium

        with pdfium.PdfDocument(raw) as document:
            if not 1 <= page_number <= len(document):
                raise AreaError("Invalid or excessive page range")
            page = document[page_number - 1]
            try:
                w, h = page.get_size()
                if not (math.isfinite(w) and math.isfinite(h) and min(w, h) > 0):
                    raise AreaError("Invalid PDF page size")
                scale = min(3, limit / max(w, h))
                if math.ceil(w * scale) * math.ceil(h * scale) > max_pixels:
                    raise AreaError("Preview exceeds max_pixels")
                bitmap = page.render(scale=scale)
                try:
                    with bitmap.to_pil() as image:
                        return pixels(image)
                finally:
                    bitmap.close()
            finally:
                page.close()
    with Image.open(io.BytesIO(raw)) as image:
        if not 1 <= page_number <= getattr(image, "n_frames", 1):
            raise AreaError("Invalid or excessive page range")
        image.seek(page_number - 1)
        return pixels(image)


def area_edges(spec: str) -> tuple[int, int, int, int]:
    """Use integer hundredths of a percent for stable preview-to-document mapping."""
    parts = spec.split(",") if isinstance(spec, str) and len(spec) <= 64 else []
    if len(parts) != 4 or not all(re.fullmatch(r"[0-9]{1,3}(?:\.[0-9]{1,2})?", p.strip()) for p in parts):
        raise AreaError("--table-area needs four percentages L,T,R,B with up to two decimal places")
    x0, y0, x1, y1 = (round(float(p) * 100) for p in parts)
    if not 0 <= x0 < x1 <= 10000 or not 0 <= y0 < y1 <= 10000:
        raise AreaError("--table-area edges must increase within 0 to 100 percent")
    return x0, y0, x1, y1


def area_from_drag(start, end, size: tuple[int, int]) -> str:
    """Clamp a drag to the displayed image, including reverse drags."""
    w, h = size
    left, right = sorted((start[0], end[0]))
    top, bottom = sorted((start[1], end[1]))
    spec = ",".join(f"{100 * max(0, min(v, s)) / s:.2f}"
                    for v, s in zip((left, top, right, bottom), (w, h, w, h)))
    area_edges(spec)
    return spec


def area_pixels(spec: str, size: tuple[int, int]) -> tuple[int, int, int, int]:
    w, h = size
    x0, y0, x1, y1 = (round(v * s / 10000) for v, s in zip(area_edges(spec), (w, h, w, h)))
    if x0 == x1 or y0 == y1:
        raise AreaError("--table-area rounds to an empty region at this resolution")
    return x0, y0, x1, y1


def ink_at_edges(crop, box, size) -> list[str]:
    """Look only inside a manual crop. Dark marks may be text or ruling."""
    from PIL import Image

    w, h = crop.size
    x0, y0, x1, y1 = box
    edges = [("left", x0 > 0, (0, 0, min(2, w), h)),
             ("top", y0 > 0, (0, 0, w, min(2, h))),
             ("right", x1 < size[0], (max(0, w - 2), 0, w, h)),
             ("bottom", y1 < size[1], (0, max(0, h - 2), w, h))]
    marked = []
    for name, inside, region in edges:
        if not inside:
            continue
        with crop.crop(region) as strip, strip.convert("RGBA") as ink, Image.new("L", strip.size, 255) as white:
            white.paste(ink, mask=ink)
            if sum(white.histogram()[:155]) >= 3:
                marked.append(name)
    return marked


def selected_pdf_page(page, spec: str):
    """Preserve original page coordinates. Never make clipped numbers look complete."""
    w, h = page.width, page.height
    if page.rotation or page.bbox != (0, 0, w, h) or page.cropbox != page.bbox:
        # A displayed selection cannot be safely applied to misaligned glyphs.
        return None
    left, top, right, bottom = (v * s / 10000 for v, s in zip(area_edges(spec), (w, h, w, h)))

    def inside(obj):
        return (left <= obj["x0"] and obj["x1"] <= right
                and top <= obj["top"] and obj["bottom"] <= bottom)

    for word in page.extract_words():
        if (word["x1"] > left and word["x0"] < right and word["bottom"] > top
                and word["top"] < bottom and not inside(word)):
            raise AreaError("--table-area cuts through PDF text. Leave space around the complete table.")
    return page.filter(inside)
