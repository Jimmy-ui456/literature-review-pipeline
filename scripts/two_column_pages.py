"""Two-column printed pages. Produce gold coordinates before any OCR."""
from __future__ import annotations

import io
import random

TABLES = ("rules", "wrap", "rowlines", "tight", "catalog", "catalog_wrap")
CONTROLS = ("columns", "caption_note", "chart", "heading", "page_notes", "contents")
LABELS = ("Amber", "Blue", "Coral", "Gold", "Indigo", "Jade", "Lilac", "Pearl", "Rose", "Silk")
TEXT = (
    "The light meter was stored inside a small cabinet.",
    "A calibration card stayed on the desk until the next shift.",
    "Every display was adjusted by hand in the morning.",
    "Check each reading closely before publishing a summary.",
    "A short note identifies the operator and the room.",
    "Please see the methods for further details and notes.",
    "No duplicate estimates were included in the report.",
)


def example(layout: str, seed: int, repeat: int) -> tuple[bytes, list[list[str]], int]:
    from reportlab.pdfgen.canvas import Canvas

    if layout not in TABLES + CONTROLS:
        raise ValueError("Unknown two-column page layout")
    rng = random.Random(f"printed-pages-v1/{seed}/{layout}/{repeat}")
    dpi = rng.choice((150, 175, 200, 225, 250, 300))
    font = rng.choice(("Times-Roman", "Helvetica", "Helvetica-Bold", "Times-Italic"))
    size = rng.choice((8, 9, 10))
    pitch = rng.choice((1.26, 1.4, 1.53)) * size
    step = 1.38 * size
    width, height = 616, 354
    length = rng.randint(245, 263)
    left = rng.randint(21, 33)
    right = rng.randint(315, 333)
    if rng.getrandbits(1):
        left, right = right, left
    count = rng.randint(4, 6)
    top = rng.randint(58, 76)
    cap = str(rng.randint(1, 36))
    paper = io.BytesIO()
    canvas = Canvas(paper, pagesize=(width, height), invariant=1)
    canvas.setFont(font, size)
    canvas.setLineWidth(rng.choice((.5, .66, .8)))

    def text(x, y, value):
        canvas.drawString(x, height - y, value)

    def line(y, a=0, b=length):
        canvas.line(left + a, height - y, left + b, height - y)

    def paragraph(x, y, stop):
        while y < stop:
            value = rng.choice(TEXT)
            while canvas.stringWidth(value, font, size) > length - 3:
                value = value.rsplit(" ", 1)[0]
            text(x, y, value)
            y += step

    paragraph(right, 24, height - 14)
    paragraph(left, 21, top - 3 * step)
    gold = []
    if layout == "columns":
        paragraph(left, top - 2 * step, height - 15)
    elif layout in CONTROLS:
        label = "Fig." if layout == "chart" else "Table"
        text(left, top - 1.6 * step, f"{label} {cap}")
        text(left, top - .45 * step, "Light meter calibration and logbook entries.")
        line(top)
        # Deliberately place a plausible caption above non - table content.
        if layout == "chart":
            for r in range(6):
                y = top + step * (1 + 1.6 * r)
                line(y + 2)
                text(left + 4, y, str(10 * r))
                text(left + 70 + 7 * r, y, "series")
                text(left + 115 + 13 * r, y, f"{rng.uniform(2, 99):.2f}")
        elif layout == "contents":
            text(left + 6, top + step, "Contents")
            line(top + 1.3 * step)
            for r in range(5):
                text(left + 4, top + step * (r + 2.5), str(12 + r))
                text(left + 40, top + step * (r + 2.5), "Technical description")
                text(left + 210, top + step * (r + 2.5), str((r + 1) * 7))
        elif layout == "heading":
            for offset, value in enumerate(("North", "East", "West")):
                text(left + 5 + offset * 80, top + step, value)
            line(top + 1.4 * step)
            paragraph(left, top + step * 2.6, top + 9.9 * step)
        elif layout == "page_notes":
            for r in range(8):
                text(left + 5, top + step * (r + 1), f"[{r+1}] Office note")
                text(left + 105, top + step * (r + 1), f"Room {r+10}")
            line(top + 2.3 * step)
        else:
            paragraph(left, top + step, top + 10 * step)
            line(top + 1.3 * step)
        line(top + 10.7 * step)
        paragraph(left, top + 12 * step, height - 12)
    else:
        catalog = layout.startswith("catalog")
        wrapped = layout in {"wrap", "catalog_wrap", "rowlines"}
        ncols = 3 if catalog else (6 if layout == "tight" else rng.choice((4, 5)))
        spacing = (length - 12) / ncols
        xs = [left + 6, left + 76, left + 180] if catalog else [left + 6 + j * spacing for j in range(ncols)]
        text(left, top - 1.6 * step, f"Table {cap}")
        text(left, top - .45 * step, "Light meter calibration and logbook entries.")
        line(top)
        titles = (["Shade", "Description", "Location"] if catalog
                  else ["Shade", "Time", "Bias", "Loss", "Gain", "Shift"][:ncols])
        for j, v in enumerate(titles):
            text(xs[j], top + size * 1.25, v)
        y = top + size * 1.76
        if not catalog:
            for j, v in enumerate(["", "(s)", "(mV)", "(dB)", "(cd)", "(ms)"][:ncols]):
                if j:
                    text(xs[j], y + size * .75, v)
                    titles[j] += "\n" + v
            y += size * 1.27
            for j in range(ncols):
                line(y, xs[j] - left - 2, xs[j] - left + spacing - 7)
        else:
            line(y)
        gold.append(titles)
        labels = rng.sample(LABELS, count)
        for r in range(count):
            y += pitch + .24 * size
            row = [labels[r]]
            if catalog:
                row.extend([rng.choice(("Desk light", "White flash", "Yellow card", "Hand meter", "Dark filter")),
                            rng.choice(("Lobby", "Lab", "Store", "Studio"))])
            else:
                for _ in range(ncols - 1):
                    value = f"{rng.randint(1, 89)}.{rng.randint(0, 99):02}"
                    row.append(value)
            for j, v in enumerate(row):
                text(xs[j], y, v)
            if wrapped and (not catalog or r % 2 == 0):
                y += pitch
                extra = "(low)" if not catalog else "matte"
                text(xs[0] + 6, y, extra)
                row[0] += "\n"+extra
            gold.append(row)
            if layout == "rowlines" and r < count - 1:
                line(y + .47 * size)
        y += .62 * size
        line(y)
        if y >= height - 8:
            raise ValueError("Generated table does not fit the page")
        paragraph(left, y + step * 1.5, height - 12)
    canvas.showPage()
    canvas.save()
    return paper.getvalue(), gold, dpi
