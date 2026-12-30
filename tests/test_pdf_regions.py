"""Fresh synthetic documents for independently captioned PDF regions."""
from __future__ import annotations

import copy
import hashlib
import importlib.util
import io
import json
import re
import unittest

from litsearch.document_parse import DocumentBytes, Options, parse_document
from litsearch.table_viewer import review_html


def make_pdf(pages):
    from reportlab.pdfgen.canvas import Canvas

    stream = io.BytesIO()
    pdf = Canvas(stream, pagesize=(580, 740), pageCompression=0)
    for page in pages:
        page(pdf)
        pdf.showPage()
    pdf.save()
    return stream.getvalue()


def region(pdf, y, text="Table 2. Instrument summary", x=35):
    pdf.setFont("Helvetica", 10)
    pdf.drawString(x, y + 15, text)
    for pos in [y, y - 24, y - 72, y - 120]:
        pdf.line(x + 12, pos, x + 216, pos)
    for i, (first, second) in enumerate([
        ("Group", "Description"), ("Amber panel", "Reference setting"),
        ("", "Controlled environment"), ("Pearl panel", "Comparison setting"), ("", "Second reading")
    ]):
        pdf.drawString(x + 17, y - 16 - 24 * i, first)
        pdf.drawString(x + 99, y - 16 - 24 * i, second)


def comparisons(pdf, flaw=""):
    pdf.setFont("Helvetica", 10)
    if flaw != "nocaption":
        pdf.drawString(50, 680, "Table 3. Instrument comparison")
    for pos in (0, 1, 4, 7, 10):
        if pos == 10 and flaw == "truncated":
            continue
        y = 660 - pos * 18
        pdf.line(50, y, 445 if pos == 4 and flaw == "partial" else 495, y)
    for r in range(10):
        cells = ["Property", "Red", "Blue", "Green"]
        if r:
            if r % 3 == 1 or (flaw == "few" and r not in (2, 3)):
                cells = [f"Channel {r}", "Mode A", "Mode B", "Mode C"]
            else:
                cells = [f"Reading {r}", f"-{r}.00", f"{r}.15", f"{r}.20"]
            if r == 2 and flaw == "empty":
                cells[1] = ""
            if r == 2 and flaw == "pair":
                cells[1] = "3.42 4.13"
            if r == 4 and flaw == "phrase":
                cells[2] = "the last column"
            if flaw == "prose":
                cells = ["There are", "further details", "Now consider", "the evidence"]
        y = 647 - r * 18
        for x, value in zip((55, 205, 309, 413), cells):
            pdf.drawString(x, y, value)
        if r == 2 and flaw == "overlap":
            pdf.drawString(209, y, "X")
    if flaw == "tail":
        pdf.drawString(205, 467, "Other")
        pdf.drawString(309, 467, "More")


def narrow_readings(pdf, change):
    pdf.setFont("Courier", 10)
    pdf.drawString(52, 680, "Table 2. Lamp readings")
    for k in (0, 1, 4, 7):
        pdf.line(52, 660 - k * 18, 397, 660 - k * 18)
    for r in range(7):
        values = ["Factor", "Blue", "Red"]
        if r in (1, 4):
            values = [f"Source {r}", "Mode A", "Mode B"]
        elif r:
            values = [f"Parameter {r}", f"{r}9.00", f"{r}5.10"]
        if change == "clipped" and r == 3:
            values = ["Comparison", "", ""]
        y = 647 - r * 18
        for x, value in zip((57, 207, 311), values):
            pdf.drawString(x, y, value)
        if change == "note" and r == 2:
            pdf.drawString(171, y, "note")
        if change == "overlap" and r == 2:
            pdf.drawString(209, y, "X")


def shared_measurements(p, flaw=""):
    left, start, end = 34, 332, 540
    p.setFont("Helvetica", 9)
    p.drawString(left, 691, "Table 2. Instrument data")
    for y in (672, 636, 546):
        p.line(left, y, end, y)
    if flaw != "no_rule":
        p.line(start, 654, end, 654)
    p.drawCentredString(436 if flaw != "shift" else 462, 660, "Channel [%]")
    for x, label, unit in ((41, "Lamp", ""), (150, "Range", "[cm]"), (217, "Layer", "(code)")):
        p.drawString(x, 660, label)
        p.drawString(x, 642, "[cm" if flaw == "open" and unit == "[cm]" else unit)
    for j, col in enumerate(("Red", "Green", "Blue")):
        p.drawString(start + 7 + j * 69, 642, "Red" if flaw == "duplicate" else col)
    for i, y in enumerate((623, 596, 580, 563)):
        p.drawString(41, y, "Lamp " + chr(65 + i))
        p.drawString(150, y, f"{9 + i}.01")
        p.drawString(217, y, "Outer")
        if i == 0:
            p.drawString(217, y - 11, "section 4" if flaw == "digits" else "section")
        for j in range(3):
            if (i, j) != (1, 2) or flaw != "missing":
                p.drawString(start + 7 + 69 * j, y, str(19 + i + j))


def split_measurements(p, mode="split"):
    p.setFont("Helvetica", 9)
    p.drawString(45, 686, "Table 4. Lamp intensity")
    for y in (670, 634, 573):
        p.line(45, y, 529, y)
    if mode != "separate":
        p.line(391, 653, 529, 653)
        p.drawCentredString(460 if mode == "split" else 458, 658, "Channel [%]")
    else:
        p.drawString(398, 658, "Channel")
        p.drawString(467, 658, "Temp")
    cols = [52, 148, 217, 282, 398, 467]
    for row, labels in enumerate((("Station", "Range", "Voltage", "Layer"),
                                  ("", "[cm]", "[mV", "(code)", "Red", "Blue"))):
        for x, name in zip(cols, labels):
            p.drawString(x, 658 - row * 18, name)
    for j in range(4):
        for x, value in zip(cols, [f"Lamp {j}", str(80+j), f"{9+j}.02", "Clear", "79", "21"]):
            p.drawString(x, 621 - 14*j, value)


def flat_readings(p, tail=False):
    p.setFont("Courier", 8)
    p.drawString(12, 686, "Table 4. Lamp intensity")
    for y in (670, 638, 559):
        p.line(12, y, 565, y)
    p.line(358, 655, 565, 655)
    p.drawCentredString(461.5, 660, "Channel [%]")
    for x, label, unit in [(19, "Station", ""), (115, "Range", "[cm]"), (184, "Voltage", "[mV]"),
                           (249, "Layer", "(code)"), (365, "", "Red"), (434, "", "Blue"), (503, "", "Green")]:
        p.drawString(x, 660, label)
        p.drawString(x, 644, unit)
    for i in range(6):
        for x, value in zip([19, 115, 184, 249, 365, 434, 503], [f"Lamp {i}", str(80+i), f"{i+9}.02",
                                                                 "Clear", "79", "21", "32"]):
            p.drawString(x, 627 - 12.4 * i, value)
    if tail:
        p.drawString(365, 548, "21")
        p.drawString(434, 548, "34")


def triangular_pairs(p, flaw=""):
    p.setFont("Helvetica", 9)
    p.drawString(44, 704, "Table 4. Pair comparisons")
    for y in (686, 650, 620, 590, 560):
        if y != 560 or flaw != "tail":
            p.line(44, y, 526, y)
    p.line(182, 668, 526, 668)
    p.drawCentredString(354, 674, "Lens pair")
    p.drawString(50, 656, "Model")
    labels = ["Lens A", "Lens B", "Lens C", "Lens D"]
    for j, label in enumerate(labels):
        p.drawRightString(262 + j * 86, 656, label)
    for i in range(3):
        p.drawString(50, 632 - 30 * i, "Other" if i == 1 and flaw == "row_name" else labels[i])
        for r, measure in enumerate(("ratio", "fit")):
            y = 639 - i * 30 - r * 15
            p.drawString(118, y, "wrong" if i == 1 and flaw == "measure" else measure)
            for j in range(4):
                value = "–" if j < i else "1" if j == i else "0.975" if r else "-1.13 ± 0.04"
                if (i, j, r) == (0, 2, 0) and flaw == "error":
                    value = "-1.13 ±"
                if (i, j, r) == (2, 1, 1) and flaw == "dash":
                    value = "0"
                p.drawRightString(262 + j * 86, y, value)


def repeated_blocks(pdf, flaw=""):
    pdf.setFont("Helvetica", 10)
    pdf.drawString(42, 708, "Table 5. Reading by block")
    for y in (690, 650, 590, 530, 470):
        pdf.line(42, y, 388, y)
    if flaw != "no_title_rule":
        pdf.line(197, 670, 388, 670)
    pdf.drawString(49, 667, "Period")
    pdf.drawString(140, 667, "Panel")
    pdf.drawCentredString(292, 678, "Readings")
    for x, name in zip((244, 306, 370), ("Red", "Blue", "Gold")):
        pdf.drawRightString(x, 655, name)
    labels = ["First", "Second", "Third"]
    if flaw == "open_end":
        labels.append("Fourth")
    for block, label in enumerate(labels):
        y = 650 - block * 60
        dy = 15 if block == 1 and flaw == "offset" else 0
        pdf.drawString(49, y - 33 + dy, label)
        for i, name in enumerate(("Jade", "Pearl", "Onyx")):
            row = y - 15 - 18 * i
            if block == 1 and flaw == "reordered":
                name = ("Jade", "Onyx", "Pearl")[i]
            pdf.drawString(140, row, name)
            for n, x in enumerate((244, 306, 370)):
                if not (block == 1 and i == 1 and n == 1 and flaw == "missing"):
                    pdf.drawRightString(x, row, f"{block + 1}.{i}{n}")


def paired_columns(pdf, flaw="", angle=90):
    pdf.setFont("Helvetica", 10)
    caption = "Table 6. Continued." if flaw == "continued" else "Table 6. Optical panels"
    pdf.drawString(42, 708, caption)
    for y in (690, 650, 590, 530, 470, 410):
        if not (y == 410 and flaw == "open"):
            pdf.line(42, y, 531, y)
    pdf.drawString(88, 677, "Panel")
    pdf.drawString(168, 677, "Count")
    for j, (a, b, title) in enumerate(((224, 367, "Readings"), (381, 531, "Category"))):
        if not (j == 1 and flaw == "no_rule"):
            pdf.line(a, 670, b, 670)
        pdf.drawCentredString((a + b) / 2, 677, title)
    for i, x in enumerate((258, 334, 419, 491)):
        pdf.drawCentredString(x, 657, "Other" if i == 3 and flaw == "header" else ("Red", "Blue")[i % 2])
    for n, label in enumerate(("Day A", "Day B", "Day C", "Day D")):
        top = 650 - 60 * n
        if not (n == 0 and flaw in ("blank", "continued")):
            pdf.saveState()
            pdf.translate(56, top - (8 if flaw == "cross" and n == 1 else 30))
            pdf.rotate(angle if flaw != "tilt" or n != 3 else 75)
            pdf.drawCentredString(0, -3, "Day B" if n == 3 and flaw == "repeat" else label)
            pdf.restoreState()
        for r in range(3):
            y = top - 15 - 18 * r
            pdf.drawString(88, y, "Tile " + chr(65 + 3 * n + r))
            pdf.drawCentredString(183, y, str(n + r + 1))
            if not (flaw == "missing" and n == 2 and not r):
                pdf.drawCentredString(258, y, f"{n}.{r}2")
            pdf.drawCentredString(334, y, f"-{r}.{n}3")
            pdf.drawCentredString(419, y, "High" if r == 1 else "Low")
            pdf.drawCentredString(491, y, "Low" if r == 1 else "High")


def sectioned(pdf, flaw=""):
    pdf.setFont("Helvetica", 10)
    pdf.drawString(42, 716, "Table 3. Sensor panels")
    for y in (695, 675, 655, 575, 555, 475):
        if y != 555 or flaw != "open":
            pdf.line(42, y, 432, y)
    if flaw == "extra":
        pdf.line(169, 600, 432, 600)
    for x, header in zip((214, 316, 418), ("Red", "Blue", "Gold")):
        pdf.drawRightString(x, 681, header)
    for group, name in enumerate(("Morning light", "Afternoon light")):
        y = 661 - 100 * group
        if group and flaw == "duplicate":
            name = "Morning light"
        if group and flaw == "split":
            pdf.drawString(340, y, "Note")
        pdf.drawString(47, y, name)
        for row, label in enumerate(("Reference", "West", "East", "North")):
            y -= 20
            pdf.drawString(47, y, "South" if group and row == 1 and flaw == "changed" else label)
            for j, x in enumerate((214, 316, 418)):
                if row == 0 and j and flaw != "full" and not (group and flaw == "unequal"):
                    continue
                if group and row == 2 and j == 1:
                    if flaw == "hole":
                        continue
                    if flaw == "shifted":
                        x += 18
                value = f"-{group + 1}.{row}{j}" + (" (0.4)" if row < 2 else "")
                if group and row == 1 and (j == 1 or (j == 2 and flaw == "two_broken")):
                    if flaw in ("unbalanced", "two_broken"):
                        value = value.replace("(", "")
                    if flaw == "no_delimiters":
                        value = value.replace("(", "").replace(")", "")
                if row == 2 and j == 2 and flaw == "joined":
                    value += " 4.2"
                pdf.drawRightString(x, y, value)
    if flaw == "tail":
        pdf.drawRightString(214, 463, "3.0")
        pdf.drawRightString(316, 463, "3.1")


def left_panel(pdf, *, change_row=False):
    """The far-right heading reaches beyond the longest printed number."""
    pdf.setFont("Times-Roman", 11)
    pdf.drawString(44, 678, "Table 2. Light readings")
    y = 665
    for group in range(2):
        if group == 0:
            pdf.line(41, y, 553, y)
            pdf.drawString(49, y - 14, "Sensor")
            for col in range(5):
                pdf.drawString(150 + col * 85.4, y - 14, f"LED {col + 1}")
            y -= 20
        pdf.line(41, y, 553, y)
        pdf.drawString(49, y - 14, "Morning" if group == 0 else "Evening")
        y -= 20
        pdf.line(41, y, 553, y)
        for row in range(5):
            name = "Other" if change_row and group == 1 and row == 2 else f"Unit-{row + 1}"
            pdf.drawString(49, y - 14, name)
            for col in range(5):
                pdf.drawString(150 + col * 85.4, y - 14, "1.25" if row < 3 else "-1.55")
            y -= 20
    pdf.line(41, y, 553, y)


def horizontal(pdf, flaw=""):
    pdf.setFont("Helvetica", 10)
    pdf.drawString(35, 696, "Table 4. Panel measurements")
    for y in (680, 647, 563):
        pdf.line(35, y, 340, y)
    for x, title, unit in [(40, "Panel", ""), (164, "Distance", "(cm)"), (262, "Mass", "(mg)")]:
        pdf.drawString(x, 666, title)
        if unit:
            pdf.drawString(x, 654, unit)
    for i in range(4):
        y = 631 - i * 18
        pdf.drawString(40, y, f"Group {i + 1}")
        if not (i == 1 and flaw == "empty"):
            pdf.drawRightString(217, y, f"{i + 1}.2" + (" 5.6" if flaw == "joined" else ""))
        pdf.drawRightString(322, y, f"-0.{i + 1}0 [3]")
    if flaw == "note":
        pdf.drawString(44, 603, "Additional note")
    if flaw == "bar":
        pdf.line(155, 665, 333, 665)


def overlapping_shades(pdf, flaw=""):
    """A short right-column caption shares a baseline with prose at left."""
    pdf.setFont("Helvetica", 9)
    pdf.drawRightString(281 if flaw != "continuous" else 303, 700, "The next series is shown in")
    if flaw != "no_title":
        pdf.drawString(304, 700, "TABLE 4")
    pdf.drawString(304, 687, "Optical signals")
    if flaw != "no_top":
        pdf.line(304, 681, 544, 681)
    for i, name in enumerate(("Filter", "Red", "Green", "Blue")):
        x = 304 + 60 * i
        pdf.setFillGray(.86)
        pdf.rect(x - (9 if i else 0), 665, 60 + (9 if i else 0) + (9 if i < 3 else 0),
                 15, stroke=0, fill=1)
        pdf.setFillGray(0)
        pdf.drawCentredString(x + 30, 669, name)
    for i in range(5):
        if flaw == "prose":
            pdf.drawString(304, 650 - 14 * i, "A paragraph describes the sample and filter quality.")
        else:
            for j, text in enumerate((f"Filter {i}", f"{i}.1", f"{i}.3", f"{i}.6")):
                pdf.drawCentredString(334 + 60 * j, 650 - 14 * i, text)
    if flaw != "no_bottom":
        pdf.line(304, 584, 544, 584)


def described_readings(pdf, flaw=""):
    pdf.setFont("Helvetica", 9)
    pdf.drawString(38, 700, "Table 3. Layer measurements")
    for i, name in enumerate(("Layer", "Description", "L", "M")):
        x = 38 + i * 80
        pdf.setFillGray(.88)
        pdf.rect(x, 670, 80, 16, stroke=0, fill=1)
        pdf.setFillGray(0)
        pdf.drawString(x + 3, 675, name)
        if i >= 2:
            pdf.setFont("Helvetica", 6)
            pdf.drawString(x + 3 + pdf.stringWidth(name, "Helvetica", 9), 673.5, "i")
            pdf.setFont("Helvetica", 9)
    for i in range(5):
        y = 655 - 15 * i
        pdf.drawString(41, y, "L")
        pdf.setFont("Helvetica", 6)
        pdf.drawString(41 + pdf.stringWidth("L", "Helvetica", 9), y - 1.5, str(i + 1))
        pdf.setFont("Helvetica", 9)
        value = {"decimal": "1.25", "mixed": "A 1.2", "blank": "", "sentence": "no. 5"}.get(flaw, "green film")
        pdf.drawString(121, y, "red film" if i != 1 else value)
        pdf.drawString(201, y, "4.05")
        pdf.drawString(281, y, "-" if flaw == "all_dash" else "0.50")
    pdf.line(38, 590, 358, 590)


def shaded(pdf, flaw="", *, curves=False):
    pdf.setFont("Helvetica", 9)
    if flaw != "no_title":
        pdf.drawString(38, 700, "Table 2. Signal readings")
    for i, label in enumerate(("", "Red", "Green", "Blue")):
        x = 38 + i * 60
        pdf.setFillGray(.86)
        if curves:
            path = pdf.beginPath()
            path.moveTo(x, 686)
            path.lineTo(x + 60, 686)
            path.lineTo(x + 60, 670)
            path.lineTo(x, 670)
            path.close()
            pdf.drawPath(path, fill=1, stroke=0)
        else:
            pdf.rect(x, 670, 60, 16, stroke=0, fill=1)
        pdf.setFillGray(0)
        pdf.drawCentredString(x + 30, 675, label)
    if flaw == "only_heading":
        return
    for i, row in enumerate([("Alpha", "4.9", "12.0", "-3.8"), ("Beta", "-", "13", "4"),
                             ("Gamma", "3.0", "12.2", "3.9"), ("Delta", "4", "14.0", "2")]):
        for j, text in enumerate(row):
            if i == 1 and j == 2 and flaw == "gap":
                continue
            pdf.drawCentredString(68 + j * 60, 655 - i * 15,
                                  "note" if i == 2 and j == 2 and flaw == "text" else text)
    if flaw != "no_bottom":
        pdf.line(38, 601, 278, 601)
    if flaw == "continues":
        for j in range(3):
            pdf.drawCentredString(128 + 60 * j, 590, "4.8")


def open_sides(pdf, *, left=False, right=False, label=True, flaw="", x=32):
    # Some publishers draw only the rules between columns. The first and
    # last columns have no outer vertical stroke. One superheading spans two.
    y = 612
    pdf.setFont("Helvetica", 10)
    if label:
        pdf.drawString(x, y + 9, "Table 8. Readings in two batches")
    positions = [x + j * 83 for j in range(6)]
    for j, xx in enumerate(positions):
        if (not j and not left) or (j == 5 and not right):
            continue
        pdf.line(xx, y - 80, xx, y - (20 if j in (2, 4) else 0))
    for i in range(5):
        for j in range(1 if i == 1 else 0, 5):
            if i == 2 and j == 4 and flaw == "broken":
                continue
            pdf.line(positions[j] + .15, y - 20 * i, positions[j + 1] - .15, y - 20 * i)
    for i, row in enumerate((("Batch", "Time", "", "Reading", ""),
                             ("", "Start", "End", "Min", "Max"),
                             ("Amber", "9", "15", "0.25", "1.25"),
                             ("Pearl", "10", "16", "0.50", "1.50"))):
        for j, word in enumerate(row):
            if word and not (flaw == "empty" and j == 4 and i >= 2):
                pdf.drawString(positions[j] + 5, y - 13 - 20 * i, word)
    if flaw == "outside":
        pdf.drawString(positions[-1] - 5, y - 53, "1244")


def slipped(pdf,flaw=""):
    pdf.setFont("Helvetica", 10)
    pdf.drawString(40, 669, "Table 10. Meter readings")
    # A row-spanning right column shares a value among four different runs.
    for x in (40, 133, 242, 321):
        pdf.line(x, 650, x, 550)
    for pos in range(6):
        pdf.line(40, 650 - 20 * pos, 321 if pos in (0, 1, 5) else 242, 650 - 20 * pos)
    for i, (a, b) in enumerate((("Run", "Minutes"), ("A", "12"), ("B", "14"), ("C", "32"), ("D", "24"))):
        pdf.drawString(48, 636 - i * 20, a)
        pdf.drawString(143, 636 - i * 20, b)
    pdf.drawString(244, 636, "Index")
    pdf.drawString(244, 586, "0.935")
    if flaw == "clean":
        return
    for x in (244, 246, 248, 250, 252, 254):
        pdf.line(x, 60, x, 62)
    if flaw == "crossing":
        pdf.drawString(239, 566, "2.8")


def separated_title(pdf, *, gap=True, footer=True, continuation="Scores in both groups."):
    pdf.setFont("Helvetica-Bold", 10)
    pdf.drawString(40, 684, "TABLE 5")
    pdf.setFont("Helvetica", 10)
    pdf.drawString(102 if gap else 87, 684, continuation)
    for pos in (675, 655, 589):
        pdf.line(40, pos, 534, pos)
    for i, row in enumerate((("Group", "Member", "Score"), ("Alpha", "Green", "12"),
                             ("Beta", "Red", "21"), ("Gamma", "Blue", "10"))):
        for x, text in zip((44, 172, 381), row):
            pdf.drawString(x, 662 - 21 * i, text)
    if footer:
        pdf.drawString(40, 571, "a Statistical notes for the complete comparison.")
        for i in range(10):
            pdf.drawString(40, 500 - i * 14, "This material belongs to the body of the paper.")
        pdf.line(40, 44, 534, 44)
        pdf.setFont("Helvetica", 8)
        pdf.drawString(40, 29, "1 of 14")
        pdf.drawString(470, 29, "Journal name")


def boxed_below(pdf, *, duplicate=False, above=False, prose=False):
    pdf.setFont("Helvetica", 10)
    if above:
        pdf.drawString(40, 668, "Table 4. Earlier label")
    for x in [40, 120, 210]:
        pdf.line(x, 650, x, 590)
    for y in [650, 630, 610, 590]:
        pdf.line(40, y, 210, y)
    for i, (one, two) in enumerate([("Sample", "Signal"), ("Alpha", "19"), ("Beta", "17")]):
        pdf.drawString(46, 636 - i * 20, one)
        pdf.drawString(126, 636 - i * 20, two)
    if prose:
        pdf.drawString(40, 579, "Some text")
    pdf.drawString(40, 569, "Table 12. This caption extends past the outer rule.")
    if duplicate:
        pdf.drawString(40, 554, "Table 13. Other information.")


@unittest.skipUnless(all(importlib.util.find_spec(m) for m in ("pdfplumber", "reportlab")), "PDF extras")
class RegionTests(unittest.TestCase):
    def parse(self, raw):
        return parse_document(DocumentBytes(raw, ".pdf"), Options())

    def test_missing_side_rules_restore_only_printed_columns_and_merged_headers(self):
        from litsearch.table_viewer import _groups
        for left, right in ((False, False), (True, False), (False, True)):
            with self.subTest(left=left, right=right):
                report = self.parse(make_pdf([lambda p: open_sides(p, left=left, right=right)]))
                table, = report["tables"]
                self.assertEqual(table["raw_matrix"], [
                    ["Batch", "Time", None, "Reading", None],
                    [None, "Start", "End", "Min", "Max"],
                    ["Amber", "9", "15", "0.25", "1.25"], ["Pearl", "10", "16", "0.50", "1.50"]])
                self.assertEqual(table["source_label"], "Table 8")
                self.assertEqual(len(table["cells"]), 17)
                self.assertFalse(report["pages"][0].get("table_regions"))
                self.assertTrue(all("check_pdf_open_side" in c["review_flags"]
                                    and c["status"] == "unresolved" for c in table["cells"]))
                self.assertEqual(table["layout_evidence"], "horizontal_rule_endpoints")
                self.assertEqual(table["grid"][0][0], table["grid"][1][0])
                self.assertEqual(table["grid"][0][3], table["grid"][0][4])
                group, = _groups(report)
                self.assertEqual(group["cells"][0]["rows"], 2)
                self.assertEqual(group["cells"][2]["cols"], 2)
                self.assertEqual(len(group["cells"]), 17)

    def test_uncertain_side_columns_require_review_and_never_invent_cells(self):
        for opts in ({"flaw": "empty"}, {"flaw": "broken"}, {"flaw": "outside"}, {"label": False}):
            with self.subTest(opts=opts):
                report = self.parse(make_pdf([lambda p: open_sides(p, **opts)]))
                self.assertFalse(any(e["layer"] == "native" for e in report["pages"][0]["errors"]))
                self.assertTrue(report["tables"])
                for t in report["tables"]:
                    self.assertNotEqual(t.get("layout_evidence"), "horizontal_rule_endpoints")
                    self.assertTrue(all("check_pdf_frame_coverage" in cell["review_flags"]
                                        and cell["status"] == "unresolved" for cell in t["cells"]))
                if opts.get("label", True):
                    region, = report["pages"][0]["table_regions"]
                    self.assertEqual(region["label"], "Table 8")

    def test_closed_grid_needs_no_inferred_outer_edge(self):
        report = self.parse(make_pdf([lambda p: open_sides(p, left=True, right=True)]))
        table, = report["tables"]
        self.assertEqual(len(table["cells"]), 17)
        self.assertFalse(any("check_pdf_open_side" in c.get("review_flags", ()) for c in table["cells"]))

    def test_small_footer_graphics_must_not_move_a_vertical_rule_or_split_a_decimal(self):
        from litsearch.table_viewer import _groups
        for flaw in ("", "clean"):
            with self.subTest(flaw=flaw):
                report = self.parse(make_pdf([lambda p: slipped(p, flaw)]))
                table, = report["tables"]
                self.assertEqual(table["raw_matrix"], [
                    ["Run", "Minutes", "Index"], ["A", "12", "0.935"], ["B", "14", None],
                    ["C", "32", None], ["D", "24", None]])
                self.assertEqual(len(table["cells"]), 12)
                group, = _groups(report)
                value, = (cell for cell in group["cells"] if cell["r"] == 2 and cell["c"] == 3)
                self.assertEqual(value["rows"], 4)
                if flaw == "clean":
                    self.assertNotIn("rule_adjustments", table)
                    self.assertFalse(any("check_pdf_rule_shift" in c.get("review_flags", ()) for c in table["cells"]))
                else:
                    self.assertEqual(table["rule_adjustments"], [{"axis": "x", "from": 248, "to": 242}])
                    self.assertTrue(all(c["status"] == "unresolved" and "check_pdf_rule_shift" in c["review_flags"]
                                        for c in table["cells"] if c["column"] > 0))
                    self.assertTrue(all(c["status"] == "pending_review" for c in table["cells"] if c["column"] == 0))

    def test_print_crossing_the_corrected_rule_is_not_silently_reassigned(self):
        report = self.parse(make_pdf([lambda p: slipped(p, "crossing")]))
        table, = report["tables"]
        self.assertNotIn("rule_adjustments", table)
        self.assertTrue(all(c.get("status") == "unresolved" and "check_pdf_rule_alignment" in c["review_flags"]
                            for c in table["cells"] if c["column"] > 0))

    def test_printed_title_separation_supports_a_frame_without_extending_to_the_page_number(self):
        from litsearch.pdf_regions import captioned_regions
        from litsearch.document_parse import _TablePage
        import pdfplumber
        for opts in ({}, {"footer": False}, {"gap": False}, {"continuation": "shows both groups."}):
            with self.subTest(opts=opts), pdfplumber.open(io.BytesIO(make_pdf(
                    [lambda p: separated_title(p, **opts)]))) as pdf:
                frames = captioned_regions(_TablePage(pdf.pages[0]))
                if "continuation" in opts or "gap" in opts:
                    self.assertEqual(frames, [])
                    continue
                frame, = frames
                self.assertEqual(frame["label"], "TABLE 5")
                self.assertEqual(frame["bbox"], [40, 65, 534, 151])

    def test_separated_stacked_panels_have_their_own_below_titles(self):
        def stack(pdf):
            pdf.setFont("Helvetica", 10)
            for number, y in ((6, 650), (7, 540)):
                for x in (40, 120, 210):
                    pdf.line(x, y, x, y - 60)
                for i in range(4):
                    pdf.line(40, y - i * 20, 210, y - i * 20)
                for i, (a, b) in enumerate([("Metric", "Score"), ("Alpha", "19"), ("Beta", "17")]):
                    pdf.drawString(46, y - 14 - 20 * i, a)
                    pdf.drawString(126, y - 14 - 20 * i, b)
                pdf.drawString(40, y - 77, f"Table {number}. Data.")
                pdf.line(42, y - 84, 340, y - 84)
        report = self.parse(make_pdf([stack]))
        self.assertEqual([t.get("source_label") for t in report["tables"]], ["Table 6", "Table 7"])
        self.assertNotIn("Table 6", str(report["tables"][1]["caption"]))

    def test_below_title_is_a_hint_only_for_immediately_adjacent_ruled_table(self):
        for opts in ({}, {"prose": True}, {"above": True}, {"duplicate": True}):
            with self.subTest(opts=opts):
                report = self.parse(make_pdf([lambda p: boxed_below(p, **opts)]))
                table, = report["tables"]
                if not opts:
                    self.assertEqual(table["source_label"], "Table 12")
                    self.assertGreater(table["label_bbox"][1], table["bbox"][3])
                    self.assertEqual(table["label_basis"], "caption_below_ruled_table")
                else:
                    self.assertNotEqual(table.get("source_label"), "Table 12")

    def test_raised_digit_in_a_count_is_separate_in_both_review_views(self):
        from litsearch.document_review import _review_rows
        from litsearch.table_viewer import _groups

        def draw(pdf):
            for x in [50, 160, 280]:
                pdf.line(x, 470, x, 650)
            for y in range(470, 651, 30):
                pdf.line(50, y, 280, y)
            for i, (base, suffix, rise) in enumerate([
                    ("Count", "", 0), ("3", "3", 3.5), ("33", "", 0),
                    ("1.6 x 10", "-12", 4), ("3", "2", 0), ("H", "2", -3)]):
                y = 631 - i * 30
                pdf.setFont("Helvetica", 10)
                pdf.drawString(70, y, "Item" if not i else str(i))
                pdf.drawString(180, y, base)
                offset = pdf.stringWidth(base, "Helvetica", 10)
                pdf.setFont("Helvetica", 7)
                pdf.drawString(181 + offset, y + rise, suffix)

        report = self.parse(make_pdf([draw]))
        table, = [t for t in report["tables"] if t["cells"]]
        before = copy.deepcopy(table["raw_matrix"])
        cells = {c["row"]: c for c in table["cells"] if c["column"] == 1}
        marked = [i for i, c in sorted(cells.items()) if "check_pdf_superscript" in c.get("review_flags", ())]
        self.assertEqual(marked, [1, 3])
        self.assertEqual(cells[1]["status"], "unresolved")
        self.assertEqual("".join(cells[1]["raw_text"].split()), "33")
        rows = {r[3]: r for r in _review_rows(report) if r[4] == 2}
        group, = _groups(report)
        shown = {c["r"]: c for c in group["cells"] if c["c"] == 2}
        for row, fragment in ((2, "3〔上标 3〕"), (4, "10〔上标 -12〕")):
            self.assertIn(fragment, rows[row][5])
            self.assertIn("脚注", rows[row][6])
            self.assertEqual(shown[row]["order"], 0)
            self.assertEqual(shown[row]["value"], rows[row][5])
        self.assertEqual(rows[3][5], "33")
        self.assertEqual(table["raw_matrix"], before)
        self.assertIsNone(report["human_review"])

    def test_shading_is_a_column_hint_only_with_a_table_body(self):
        for curves in (False, True):
            with self.subTest(curves=curves):
                report = self.parse(make_pdf([lambda pdf: shaded(pdf, curves=curves)]))
                table, = [t for t in report["tables"] if t["cells"]]
                self.assertEqual(table["layout_evidence"], "caption_and_shaded_columns")
                self.assertEqual(len(report["tables"]), 1)
                self.assertEqual(report["pages"][0]["errors"], [])
                self.assertEqual(table["raw_matrix"][0], ["", "Red", "Green", "Blue"])
                self.assertEqual(table["raw_matrix"][1], ["Alpha", "4.9", "12.0", "-3.8"])
                self.assertEqual(table["raw_matrix"][-1], ["Delta", "4", "14.0", "2"])
                self.assertEqual(len(table["cells"]), 20)
                dash, = [c for c in table["cells"] if c["raw_text"] == "-"]
                self.assertEqual(dash["status"], "unresolved")
                self.assertIn("check_pdf_dash", dash["review_flags"])
                self.assertTrue(all("check_pdf_shaded_columns" in c["review_flags"] for c in table["cells"]))
                self.assertFalse(report["pages"][0].get("table_regions"))

    def test_printed_table_label_stays_separate_from_the_generated_id(self):
        from litsearch.table_viewer import _groups
        report = self.parse(make_pdf([shaded]))
        table, = report["tables"]
        self.assertEqual((table["id"], table["source_label"]), ("table-1", "Table 2"))
        self.assertLess(table["label_bbox"][1], table["bbox"][1])
        group, = _groups(report)
        self.assertEqual(group["label"], "Table 2")
        self.assertEqual(group["id"], "table-1")
        self.assertEqual(group["label_box"], table["label_bbox"])
        if importlib.util.find_spec("openpyxl"):
            from litsearch.document_review import review_workbook
            from openpyxl import load_workbook
            with review_workbook(report) as fp:
                book = load_workbook(fp)
            self.addCleanup(book.close)
            header, *rows = list(book["逐格复核"].values)
            self.assertIn("原表号线索", header)
            self.assertEqual({(r[2], r[header.index("原表号线索")]) for r in rows}, {("table-1", "Table 2")})

    def test_no_printed_number_assumed_for_ambiguous_frames_or_a_conflicting_caption(self):
        from litsearch.pdf_regions import bind_table_labels
        box = [15, 100, 510, 240]
        region = {"label": "Table8", "bbox": box, "label_bbox": [15, 80, 320, 91]}
        table = {"bbox": box, "cells": [{}], "caption": None}
        for records, frames in (([dict(table), dict(table)], [region]),
                                ([dict(table)], [region, dict(region, label="Table 10")]),
                                ([dict(table, caption={"raw_text": "Table 7. Densities"})], [region]),
                                ([dict(table, bbox=[20, 100, 230, 140])], [region]),
                                ([dict(table)], [dict(region, label_bbox=[10, 10, 330, 15])])):
            bind_table_labels(records, frames)
            self.assertFalse(any("source_label" in t for t in records))
        bind_table_labels([table], [region])
        self.assertEqual(table["source_label"], "Table8")

    def test_overlapping_backgrounds_locate_the_table_but_do_not_define_columns(self):
        for flaw in ("", "prose", "no_title", "no_top", "no_bottom", "continuous"):
            with self.subTest(flaw=flaw):
                report = self.parse(make_pdf([lambda pdf: overlapping_shades(pdf, flaw)]))
                self.assertFalse([table for table in report["tables"] if table["cells"]])
                regions = report["pages"][0].get("table_regions", ())
                self.assertEqual(len(regions), int(not flaw))
                if regions:
                    self.assertEqual(regions[0]["label"], "TABLE 4")
                    self.assertEqual(regions[0]["status"], "located_only")
                    self.assertEqual(regions[0]["bbox"], [304, 59, 544, 156])
                    self.assertNotIn("column_edges", regions[0])

    def test_shaded_table_can_have_a_description_before_two_numeric_columns(self):
        report = self.parse(make_pdf([described_readings]))
        table, = [t for t in report["tables"] if t["cells"]]
        self.assertEqual(table["layout_evidence"], "caption_and_shaded_columns")
        self.assertEqual(len(table["cells"]), 24)
        self.assertEqual(table["raw_matrix"][2][1:], ["green film", "4.05", "0.50"])
        cells = {(c["row"], c["column"]): c for c in table["cells"]}
        self.assertEqual(cells[1, 0]["review_text"], "L〔下标 1〕")
        self.assertEqual(cells[0, 2]["review_text"], "L〔下标 i〕")
        self.assertEqual({k for k, c in cells.items() if "check_pdf_subscript" in c["review_flags"]},
                         {(0, 2), (0, 3), *((i, 0) for i in range(1, 6))})
        for flaw in ("decimal", "mixed", "blank", "sentence", "all_dash"):
            with self.subTest(flaw=flaw):
                report = self.parse(make_pdf([lambda pdf: described_readings(pdf, flaw)]))
                self.assertFalse([table for table in report["tables"] if table["cells"]])
                self.assertEqual(len(report["pages"][0]["table_regions"]), 1)

    def test_caption_does_not_certify_a_shaded_header_or_unaligned_readings(self):
        for flaw in ("no_title", "no_bottom", "only_heading", "gap", "text", "continues"):
            with self.subTest(flaw=flaw):
                report = self.parse(make_pdf([lambda pdf: shaded(pdf, flaw)]))
                self.assertFalse([t for t in report["tables"] if t["cells"]])
                regions = report["pages"][0].get("table_regions", [])
                self.assertEqual(len(regions), int(flaw in ("gap", "text", "continues")))
                if regions:
                    self.assertEqual(regions[0]["bbox"], [38, 54, 278, 139])
                    self.assertEqual(regions[0]["status"], "located_only")

    def test_short_comparison_labels_and_signed_readings_share_the_same_columns(self):
        data = self.parse(make_pdf([comparisons]))
        table, = [t for t in data["tables"] if t["cells"]]
        self.assertEqual(table["layout_evidence"], "caption_and_comparison_rows")
        self.assertEqual(len(table["cells"]), 40)
        self.assertEqual(table["raw_matrix"][1], ["Channel 1", "Mode A", "Mode B", "Mode C"])
        self.assertEqual(table["raw_matrix"][-1], ["Reading 9", "-9.00", "9.15", "9.20"])
        self.assertTrue(all("check_pdf_comparison" in c["review_flags"] for c in table["cells"]))
        self.assertFalse(data["pages"][0].get("table_regions"))
        self.assertEqual(table["status"], "extracted_pending_review")
        self.assertIsNone(data["human_review"])

    def test_comparison_preserves_the_gutter_and_withholds_incomplete_or_ambiguous_cells(self):
        flaws = ("partial", "tail", "prose", "empty", "few", "pair", "phrase", "overlap", "nocaption")
        data = self.parse(make_pdf([lambda p, k=k: comparisons(p, k) for k in flaws]))
        self.assertFalse([t["page"] for t in data["tables"] if t["cells"]])
        self.assertTrue(all(p.get("table_regions") for p in data["pages"][:-1]))
        self.assertFalse(data["pages"][-1].get("table_regions"))

    def test_last_visible_row_warns_if_a_horizontal_separator_hides_more_readings(self):
        data = self.parse(make_pdf([lambda p: comparisons(p, "truncated")]))
        table, = [t for t in data["tables"] if t["cells"]]
        self.assertEqual(table["raw_matrix"][-1][0], "Reading 6")
        flagged = [c for c in table["cells"] if "check_pdf_table_tail" in c.get("review_flags", ())]
        self.assertEqual({c["id"] for c in flagged}, set(table["grid"][-1]))
        self.assertTrue(all(c["status"] == "unresolved" for c in flagged))

    def test_extra_print_in_a_label_or_reading_requires_review_without_guessing(self):
        data = self.parse(make_pdf([lambda p, k=k: narrow_readings(p, k) for k in ("ok", "note", "overlap")]))
        clean, note, overlap = [t for t in data["tables"] if t["cells"]]
        self.assertTrue(all(c["status"] == "pending_review" for c in clean["cells"]))
        for table, col, text, flag in ((note, 0, "Parameter 2 note", "check_pdf_label_gap"),
                                       (overlap, 1, "2X9.00", "check_pdf_overprint")):
            suspect, = [c for c in table["cells"] if c["status"] == "unresolved"]
            self.assertEqual(suspect["id"], table["grid"][2][col])
            self.assertEqual(suspect["raw_text"], text)
            self.assertIn(flag, suspect["review_flags"])

    def test_clipped_letters_keep_the_full_region_and_mark_just_the_short_cells(self):
        from litsearch.table_viewer import _groups

        data = self.parse(make_pdf([lambda p: narrow_readings(p, "clipped")]))
        table, = [t for t in data["tables"] if t["cells"]]
        self.assertEqual(table["partial_region"], "Table 2")
        self.assertEqual(table["raw_matrix"][1][-1], "Mode")
        marked = [c for c in table["cells"] if "check_pdf_frame_coverage" in c.get("review_flags", ())]
        self.assertEqual({c["id"] for c in marked}, {table["grid"][r][-1] for r in (1, 4)})
        part, area = list(_groups(data))
        self.assertTrue(area["region"])
        self.assertTrue(part["native"] and area["native"])
        self.assertEqual(part["fragment"], area["id"])
        self.assertEqual([(c["r"], c["c"]) for c in part["cells"] if c["order"] == 0], [(2, 3), (5, 3)])

    def test_shared_numeric_heading_keeps_units_and_wrapped_text_in_place(self):
        from litsearch.table_viewer import _groups

        data = self.parse(make_pdf([shared_measurements]))
        table, = [t for t in data["tables"] if t["cells"]]
        self.assertEqual(table["layout_evidence"], "caption_and_shared_heading")
        self.assertEqual(len(table["cells"]), 31)
        self.assertEqual(table["raw_matrix"][0], ["Lamp", "Range\n[cm]", "Layer\n(code)", "Channel [%]", None, None])
        self.assertEqual(table["raw_matrix"][1], [None, None, None, "Red", "Green", "Blue"])
        self.assertEqual(table["raw_matrix"][2], ["Lamp A", "9.01", "Outer\nsection", "19", "20", "21"])
        self.assertEqual(table["grid"][0][:3], table["grid"][1][:3])
        self.assertEqual(len(set(table["grid"][0][3:])), 1)
        self.assertTrue(all("check_pdf_shared_heading" in c["review_flags"] for c in table["cells"]))
        group, = _groups(data)
        self.assertTrue(group["shared"])
        self.assertFalse(group["grouped"])
        self.assertTrue(any(c["value"] == "Channel [%]" and c["cols"] == 3 for c in group["cells"]))

    def test_header_repair_must_retain_every_printed_letter_and_each_original_reading(self):
        from unittest.mock import patch

        from litsearch.document_parse import _keeps_shared_heading

        # Both candidates must refer to the same original glyph objects on a single page.
        with patch("litsearch.document_parse._keeps_shared_heading", wraps=_keeps_shared_heading) as check:
            self.parse(make_pdf([flat_readings]))
        check.assert_called_once()
        old, new = check.call_args.args
        self.assertEqual(old["raw_matrix"][1][1], "[cm]")
        self.assertTrue(_keeps_shared_heading(old, new))
        old["raw_matrix"][1][1] = "[m]"
        self.assertFalse(_keeps_shared_heading(old, new))
        old["raw_matrix"][1][1] = "[cm]"
        # Two cells both read 79. Swapping only their positions is still wrong.
        a, b = [c for c in old["cells"] if c["raw_text"] == "79"][:2]
        a["raw_characters"], b["raw_characters"] = b["raw_characters"], a["raw_characters"]
        self.assertFalse(_keeps_shared_heading(old, new))

    def test_flat_candidate_marks_unresolved_heading_and_values_below_bottom_rule(self):
        data = self.parse(make_pdf([flat_readings, lambda p: flat_readings(p, True)]))
        complete, suspect = [t for t in data["tables"] if t["cells"]]
        self.assertEqual(complete["layout_evidence"], "caption_and_shared_heading")
        self.assertEqual(suspect["method"], "pdfplumber_text_geometry")
        self.assertNotIn("layout_evidence", suspect)
        marked = {c["id"] for c in suspect["cells"] if "check_pdf_uncertain_heading" in c.get("review_flags", ())}
        self.assertEqual(marked, {i for row in suspect["grid"][:2] for i in row[-3:]})
        outside = [c for c in suspect["cells"] if "check_pdf_below_frame" in c.get("review_flags", ())]
        self.assertEqual([c["raw_text"] for c in outside], ["21", "34"])
        self.assertTrue(all(c["status"] == "unresolved" for c in outside))

    def test_printed_subrule_marks_a_split_word_or_orphaned_unit_without_joining_the_columns(self):
        from litsearch.document_review import _review_rows
        from litsearch.table_viewer import _groups

        data = self.parse(make_pdf([lambda p, m=m: split_measurements(p, m)
                                    for m in ("split", "unit", "separate")]))
        tables = [t for t in data["tables"] if t["cells"]]
        self.assertEqual(len(tables), 3)
        for i, table in enumerate(tables):
            self.assertNotIn("layout_evidence", table)
            self.assertEqual(table["raw_matrix"][-1][-2:], ["79", "21"])
            titles = table["raw_matrix"][0][-2:]
            self.assertTrue(all(titles))
            expected = set()
            if i < 2:
                self.assertEqual("".join("".join(titles).split()), "Channel[%]")
                expected = {cid for row in table["grid"][:2] for cid in row[-2:]}
            marked = {c["id"] for c in table["cells"] if "check_pdf_uncertain_heading" in c.get("review_flags", ())}
            self.assertEqual(marked, expected)
            unit = next(c for c in table["cells"] if c["id"] == table["grid"][1][2])
            self.assertEqual(unit["raw_text"], "[mV")
            self.assertEqual(unit["status"], "unresolved")
            self.assertIn("check_pdf_unit_brackets", unit["review_flags"])
        self.assertEqual(sum("单位括号" in row[6] for row in _review_rows(data)), 3)
        for group, count in zip(_groups(data), [5, 5, 1], strict=True):
            self.assertEqual(sum(c["order"] == 0 for c in group["cells"]), count)

    def test_triangular_table_keeps_dash_sign_error_and_empty_metric_heading(self):
        from litsearch.table_viewer import _groups

        data = self.parse(make_pdf([triangular_pairs]))
        table, = [t for t in data["tables"] if t["cells"]]
        self.assertEqual(len(table["cells"]), 40)
        self.assertEqual(table["layout_evidence"], "caption_and_triangular_pairs")
        self.assertEqual(table["raw_matrix"][0][1], "")
        self.assertEqual(table["raw_matrix"][6], ["Lens C", "ratio", "–", "–", "1", "-1.13 ± 0.04"])
        self.assertEqual(table["raw_matrix"][7], [None, "fit", "–", "–", "1", "0.975"])
        self.assertEqual(table["grid"][2][0], table["grid"][3][0])
        self.assertEqual(len(set(table["grid"][0][2:])), 1)
        marked = [c for c in table["cells"] if "check_pdf_dash" in c["review_flags"]]
        self.assertEqual(len(marked), 6)
        self.assertTrue(all(c["raw_text"] == "–" and c["status"] == "unresolved" for c in marked))
        self.assertTrue(next(_groups(data))["grouped"])
        self.assertIsNone(data["human_review"])

    def test_incomplete_underlined_tables_do_not_silently_gain_shared_headers(self):
        pages = [(shared_measurements, k) for k in ("shift", "open", "duplicate", "no_rule", "missing", "digits")]
        pages += [(triangular_pairs, k) for k in ("row_name", "measure", "error", "dash", "tail")]
        data = self.parse(make_pdf([lambda p, fn=fn, k=k: fn(p, k) for fn, k in pages]))
        self.assertFalse([t["page"] for t in data["tables"] if t["cells"]])
        self.assertTrue(all(p.get("table_regions") for p in data["pages"]))

    def test_section_bands_link_repeated_rows_to_the_printed_label_and_leave_blanks(self):
        for flaw in ("", "full"):
            with self.subTest(layout=flaw):
                report = self.parse(make_pdf([lambda pdf: sectioned(pdf, flaw)]))
                table, = [t for t in report["tables"] if t["cells"]]
                self.assertEqual(table["layout_evidence"], "caption_and_repeated_section_rows")
                self.assertEqual(table["raw_matrix"][1], ["Morning light", None, None, None])
                self.assertEqual(table["raw_matrix"][7][1], "-2.00 (0.4)")
                if not flaw:
                    self.assertEqual(table["raw_matrix"][7][2:], ["", ""])
                self.assertEqual(len(table["cells"]), 38)
                by_id = {c["id"]: c for c in table["cells"]}
                self.assertEqual(len(set(table["grid"][6])), 1)
                for index in (1, 6):
                    label = table["grid"][index][0]
                    self.assertEqual(by_id[label]["colspan"], 4)
                    for row in table["grid"][index + 1:index + 5]:
                        self.assertTrue(all(by_id[c]["section_label_cell"] == label for c in row))
                self.assertTrue(all("check_pdf_section" in c["review_flags"] for c in table["cells"]))
                self.assertFalse(report["pages"][0].get("table_regions"))
                self.assertEqual(table["status"], "extracted_pending_review")
                self.assertEqual([v["text"] for v in by_id[table["grid"][9][2]]["raw_characters"]], list("-2.21"))

    def test_section_frame_restores_the_last_heading_from_its_original_print(self):
        report = self.parse(make_pdf([left_panel]))
        table, = [t for t in report["tables"] if t["cells"]]
        self.assertEqual(table["raw_matrix"][0], ["Sensor", "LED 1", "LED 2", "LED 3", "LED 4", "LED 5"])
        self.assertEqual(table["layout_evidence"], "caption_and_repeated_section_rows")
        self.assertEqual(table["raw_matrix"][2], ["Unit-1", *["1.25"] * 5])
        self.assertEqual(table["raw_matrix"][11], ["Unit-4", *["-1.55"] * 5])
        cells = {c["id"]: c for c in table["cells"]}
        header = cells[table["grid"][0][-1]]
        self.assertEqual("".join(g["text"] for g in header["raw_characters"]), "LED 5")
        self.assertEqual(cells[table["grid"][8][-1]]["section_label_cell"], table["grid"][7][0])
        if "previous_header_text" in header:
            self.assertEqual(header["previous_header_text"], "LED")
            self.assertIn("check_pdf_header_extension", header["review_flags"])
            self.assertEqual(header["status"], "unresolved")

    def test_different_sections_in_a_flat_grid_cannot_assign_repeated_names(self):
        report = self.parse(make_pdf([lambda p: left_panel(p, change_row=True)]))
        table, = [t for t in report["tables"] if t["cells"]]
        self.assertEqual(table["raw_matrix"][10][0], "Other")
        self.assertNotIn("layout_evidence", table)
        for cell in table["cells"]:
            self.assertNotIn("section_label_cell", cell)
            if cell["row"] and cell["raw_text"]:
                self.assertIn("check_pdf_section_order", cell["review_flags"])
                self.assertEqual(cell["status"], "unresolved")
        self.assertEqual(table["raw_matrix"][2][1], table["raw_matrix"][8][1])
        self.assertIsNone(report["human_review"])

    def test_repeated_readings_must_keep_the_same_glyphs_at_the_same_positions(self):
        from litsearch.document_parse import _keeps_section_cells
        table, = [t for t in self.parse(make_pdf([left_panel]))["tables"] if t["cells"]]
        old = dict(table, method="pdfplumber_text_geometry", cells=[dict(c) for c in table["cells"]])
        cells = {(c["row"], c["column"]): c for c in old["cells"]}
        for c in old["cells"]:
            c["colspan"] = 1
        for row in (1, 7):
            for col in range(1, 6):
                blank = dict(row=row, column=col, rowspan=1, colspan=1, raw_text="", raw_characters=[])
                old["cells"].append(blank)
                cells[row, col] = blank
        title = cells[0, 5]
        title.update(raw_text="LED", raw_characters=title["raw_characters"][:3])
        self.assertTrue(_keeps_section_cells(old, table))
        a, b = cells[2, 1], cells[3, 1]
        self.assertEqual(a["raw_text"], b["raw_text"])
        a["row"], b["row"] = b["row"], a["row"]
        self.assertFalse(_keeps_section_cells(old, table))
        a["row"], b["row"] = b["row"], a["row"]
        cells[1, 2]["raw_characters"] = [{"text": "4"}]
        self.assertFalse(_keeps_section_cells(old, table))
        cells[1, 2]["raw_characters"] = []
        title["raw_characters"] = copy.deepcopy(title["raw_characters"])
        self.assertFalse(_keeps_section_cells(old, table))

    def test_an_outer_frame_can_replace_only_its_own_rejected_text_candidate(self):
        import pdfplumber
        from litsearch.document_parse import _TablePage, _recover_captioned_tables, _untrusted_pdf_table
        from litsearch.pdf_regions import captioned_regions

        raw = make_pdf([sectioned])
        with pdfplumber.open(io.BytesIO(raw)) as pdf:
            page = _TablePage(pdf.pages[0])
            region, = captioned_regions(page)
            left, top, right, bottom = region["bbox"]
            for dx, dy, replace in ((5, 6, True), (-3, 4, False), (50, 65, False)):
                with self.subTest(dx=dx):
                    old = [left + dx, top + dy, right - 10, bottom - dy]
                    rejected = _untrusted_pdf_table("table-2", 1, old, [], "columns_lack_stable_alignment_anchors")
                    tables = [rejected]
                    self.assertEqual(_recover_captioned_tables(page, tables, 1, 2, Options()), [])
                    self.assertEqual(len(tables), 1 if replace else 2)
                    self.assertEqual(tables[-1]["id"], "table-2" if replace else "table-3")
                    if replace:
                        audit = tables[0]["rejected_candidate"]
                        self.assertEqual(audit["failure_reason"], rejected["failure_reason"])
                        self.assertEqual(audit["bbox"], old)
                    else:
                        self.assertEqual(tables[0], rejected)
                        self.assertNotIn("rejected_candidate", tables[1])

    def test_unstable_section_rows_keep_their_original_region_for_review(self):
        flaws = ("open", "extra", "duplicate", "split", "changed", "unequal", "hole", "shifted", "joined", "tail",
                 "two_broken", "no_delimiters")
        report = self.parse(make_pdf([lambda pdf, f=f: sectioned(pdf, f) for f in flaws]))
        self.assertEqual([flaws[i] for i, p in enumerate(report["pages"]) if not p.get("table_regions")], [])
        self.assertFalse(any(t["cells"] for t in report["tables"]))

    def test_incomplete_parenthesis_stays_verbatim_and_unresolved_in_its_section(self):
        from litsearch.document_review import _review_rows
        from litsearch.table_viewer import _groups

        report = self.parse(make_pdf([lambda p: sectioned(p, "unbalanced")]))
        table, = [t for t in report["tables"] if t["cells"]]
        value, = [c for c in table["cells"] if "check_pdf_parenthesis" in c["review_flags"]]
        self.assertEqual((value["row"], value["column"], value["raw_text"]), (8, 2, "-2.11 0.4)"))
        self.assertEqual(value["status"], "unresolved")
        self.assertEqual(value["section_label_cell"], table["grid"][6][0])
        row, = [r for r in _review_rows(report) if r[5] == value["raw_text"]]
        self.assertIn("括号", row[6])
        self.assertIn("Afternoon light", row[6])
        group, = _groups(report)
        point, = [c for c in group["cells"] if c["value"] == value["raw_text"]]
        self.assertEqual((point["section"], point["order"]), (7, 0))
        self.assertEqual(next(c for c in group["cells"] if c["r"] == 7)["cols"], 4)

    def test_centered_headers_and_blocks_are_shared_without_copying_any_text(self):
        report = self.parse(make_pdf([repeated_blocks]))
        table, = [t for t in report["tables"] if t["cells"]]
        self.assertEqual(len(table["cells"]), 45)
        self.assertEqual(len(table["grid"]), 11)
        self.assertEqual(table["raw_matrix"][0], ["Period", "Panel", "Readings", None, None])
        self.assertEqual(table["raw_matrix"][1], [None, None, "Red", "Blue", "Gold"])
        self.assertEqual(table["raw_matrix"][2], ["First", "Jade", "1.00", "1.01", "1.02"])
        self.assertEqual(table["raw_matrix"][3], [None, "Pearl", "1.10", "1.11", "1.12"])
        cells = {c["raw_text"]: c for c in table["cells"]}
        self.assertEqual(cells["Period"]["rowspan"], 2)
        self.assertEqual(cells["Readings"]["colspan"], 3)
        self.assertEqual(cells["Second"]["rowspan"], 3)
        self.assertEqual([row[0] for row in table["grid"][5:8]], [cells["Second"]["id"]] * 3)
        self.assertIn("check_pdf_group", cells["Second"]["review_flags"])
        self.assertFalse(report["pages"][0].get("table_regions"))

    def test_distinct_parent_headings_and_vertical_side_labels_keep_their_own_glyphs(self):
        for angle in (90, -90):
            with self.subTest(angle=angle):
                raw = make_pdf([lambda p: paired_columns(p, angle=angle)])
                report = self.parse(raw)
                table, = [t for t in report["tables"] if t["cells"]]
                self.assertEqual(table["layout_evidence"], "caption_and_repeated_column_groups")
                self.assertEqual(table["raw_matrix"][:2], [
                    ["", "Panel", "Count", "Readings", None, "Category", None],
                    [None, None, None, "Red", "Blue", "Red", "Blue"]])
                self.assertEqual(table["raw_matrix"][5], ["Day B", "Tile D", "2", "1.02", "-0.13", "Low", "High"])
                self.assertEqual(table["grid"][5][0], table["grid"][7][0])
                self.assertEqual(table["grid"][0][3], table["grid"][0][4])
                self.assertNotEqual(table["grid"][0][3], table["grid"][0][5])
                self.assertEqual(len(table["cells"]), 85)
                self.assertTrue(all("check_pdf_column_groups" in c["review_flags"] for c in table["cells"]))
                side = next(c for c in table["cells"] if c["raw_text"] == "Day B")
                self.assertEqual(side["rowspan"], 3)
                self.assertTrue(all(not g["upright"] for g in side["raw_characters"]))
                self.assertFalse(report["pages"][0].get("table_regions"))

    def test_continuation_keeps_unprinted_group_blank_without_copying_prior_page(self):
        report = self.parse(make_pdf([paired_columns, lambda p: paired_columns(p, "continued")]))
        tables = [t for t in report["tables"] if t.get("layout_evidence") == "caption_and_repeated_column_groups"]
        self.assertEqual([t["page"] for t in tables], [1, 2])
        self.assertEqual([t["raw_matrix"][2][0] for t in tables], ["Day A", ""])
        self.assertEqual(tables[1]["raw_matrix"][5][0], "Day B")
        self.assertEqual(tables[1]["grid"][4][0], tables[1]["grid"][2][0])

    @unittest.skipUnless(importlib.util.find_spec("openpyxl"), "Workbook extras")
    def test_filtered_workbook_keeps_the_row_and_two_heading_levels_with_each_value(self):
        from openpyxl import load_workbook
        from litsearch.document_review import review_workbook

        report = self.parse(make_pdf([paired_columns, lambda p: paired_columns(p, "continued"),
                                      repeated_blocks, triangular_pairs, shared_measurements, sectioned]))
        before = copy.deepcopy(report)
        with review_workbook(report) as stream:
            book = load_workbook(stream)
        self.addCleanup(book.close)
        self.assertEqual(report, before)
        sheet = book["逐格复核"]
        self.assertEqual(sheet.auto_filter.ref, f"A1:R{sheet.max_row}")
        self.assertEqual((sheet["P1"].value, sheet["Q1"].value, sheet["R1"].value),
                         ("组名与行名（位置参照）", "上层表头与列名（位置参照）", "原表号线索"))
        self.assertEqual(sheet["R2"].value, "Table 6")
        rows = {(row[1], row[3], row[4]): (row[5], *row[15:17]) for row in list(sheet.values)[1:]}
        self.assertEqual(rows[1, 6, 4], ("1.02", "Day B / Tile D", "Readings / Red"))
        self.assertEqual(rows[1, 6, 6], ("Low", "Day B / Tile D", "Category / Red"))
        self.assertEqual(rows[2, 3, 5], ("-0.03", "（空白） / Tile A", "Readings / Blue"))
        self.assertEqual(rows[3, 4, 4], ("1.11", "First / Pearl", "Readings / Blue"))
        self.assertEqual(rows[4, 8, 6], ("0.975", "Lens C / fit", "Lens pair / Lens D"))
        self.assertEqual(rows[5, 3, 6], ("21", "Lamp A", "Channel [%] / Blue"))
        self.assertEqual(rows[5, 3, 2], ("9.01", "Lamp A", "Range [cm]"))
        self.assertEqual(rows[6, 8, 3], (None, "Afternoon light / Reference", "Blue"))

    @unittest.skipUnless(importlib.util.find_spec("openpyxl"), "Workbook extras")
    def test_excel_context_is_literal_and_does_not_shift_the_second_ocr_result(self):
        from openpyxl import load_workbook
        from litsearch.document_review import review_workbook

        report = self.parse(make_pdf([shared_measurements]))
        report["options"].update(ocr_check_dpi=360, dpi=210)
        for c in report["tables"][0]["cells"]:
            if c["raw_text"] == "Lamp A":
                c["raw_text"] = "=A1+1"
            if c["raw_text"] == "Channel [%]":
                c["raw_text"] = "Channel" + "x" * 32757
        with review_workbook(report) as stream:
            book = load_workbook(stream)
        self.addCleanup(book.close)
        sheet = book["逐格复核"]
        self.assertEqual(sheet["P1"].value, "第二次 OCR（仅供对照）")
        row, = [r for r in sheet if (r[3].value, r[4].value) == (3, 6)]
        self.assertEqual((row[15].value, row[16].value, row[16].data_type), (None, "=A1+1", "s"))
        self.assertEqual(row[17].value, "完整内容见 document.json")

    def test_frame_check_only_expands_printing_ligatures_and_preserves_digit_order(self):
        from litsearch.pdf_regions import matches_printed_text

        def matches(value, chars):
            glyphs = [{"x0": i, "text": c} for i, c in enumerate(chars)]
            return matches_printed_text(value, glyphs[::-1], single_line=True)

        self.assertTrue(matches("Traffic flow", "Traﬃcﬂow"))
        self.assertTrue(matches("fitting", "ﬁtting"))
        self.assertFalse(matches("12", "21"))
        self.assertFalse(matches("-3.2", "−3.2"))
        self.assertFalse(matches("cm2", "cm²"))
        self.assertFalse(matches("9.1", "91"))

    def test_damaged_paired_groups_do_not_silently_assign_a_label(self):
        flaws = ("blank", "header", "no_rule", "missing", "cross", "tilt", "repeat", "open")
        report = self.parse(make_pdf([lambda p, f=f: paired_columns(p, f) for f in flaws]))
        self.assertTrue(all(page.get("table_regions") for page in report["pages"]))
        self.assertFalse(any(t["cells"] for t in report["tables"]))

    def test_a_missing_last_rule_cannot_silently_drop_a_complete_block(self):
        import pdfplumber
        from litsearch.document_parse import _TablePage
        from litsearch.pdf_regions import captioned_regions, grouped_grid

        raw = make_pdf([lambda p: repeated_blocks(p, "open_end")])
        with pdfplumber.open(io.BytesIO(raw)) as pdf:
            page = _TablePage(pdf.pages[0])
            region, = captioned_regions(page)
            self.assertIsNone(grouped_grid(page, region["bbox"]), "The last bar is a separator")

    def test_centered_word_alone_cannot_establish_a_shared_group(self):
        flaws = ("no_title_rule", "missing", "reordered", "offset")
        report = self.parse(make_pdf([lambda p, f=f: repeated_blocks(p, f) for f in flaws]))
        for table in report["tables"]:
            self.assertNotEqual(table.get("layout_evidence"), "caption_and_repeated_rule_groups")
            self.assertFalse(any(c["rowspan"] > 1 or c["colspan"] > 1 for c in table["cells"]))

    def test_detached_heading_part_needs_a_check_without_moving_it_or_the_readings(self):
        def fixture(p, gap):
            p.setFont("Courier", 10)
            p.drawString(60, 700, "Table 2. Instrument readings")
            for y in (681, 664, 579):
                p.line(60, y, 478, y)
            for c, name in enumerate(("Panel", "Red", "Blue", "Green", "Gold")):
                p.drawString(65 + c * 87, 668, name)
            p.drawString(170 + gap, 668, "ref")
            for i in range(5):
                y = 652 - 17 * i
                p.drawString(65, y, "Type " + chr(65 + i))
                for j in range(1, 5):
                    p.drawRightString(97 + j * 87, y, f"{30+i}.{j}5")

        data = self.parse(make_pdf([lambda p: fixture(p, 11), lambda p: fixture(p, 6)]))
        a, b = [t for t in data["tables"] if t["cells"]]
        self.assertEqual(a["raw_matrix"], b["raw_matrix"])
        self.assertEqual(a["raw_matrix"][0], ["Panel", "Red ref", "Blue", "Green", "Gold"])
        self.assertEqual(a["raw_matrix"][2], ["Type B", "31.15", "31.25", "31.35", "31.45"])
        suspect, = [c for t in (a, b) for c in t["cells"] if "check_pdf_header_gap" in c.get("review_flags", [])]
        self.assertEqual(suspect["id"], a["grid"][0][1])
        self.assertEqual(suspect["status"], "unresolved")
        self.assertEqual("".join(g["text"] for g in suspect["raw_characters"]), "Redref")

    def test_text_geometry_also_checks_gaps_inside_the_column_name(self):
        def detached(p):
            p.setFont("Courier", 8)
            p.drawString(52, 600, "Table 3. Fitted optical readings")
            for y in (581, 566.6, 494.6):
                p.line(52, y, 369, y)
            for c, name in enumerate(("Panel", "Red", "Blue", "Green", "Gold")):
                p.drawString(57 + c * 67.4, 570.6, name)
            p.drawString(153, 570.6, "etc")
            for i in range(5):
                y = 556.2 - i * 14.4
                p.drawString(57, y, "Type " + chr(65 + i))
                for j in range(1, 5):
                    p.drawRightString(81.6 + j * 67.4, y, f"{35 + i}.{j}5")

        report = self.parse(make_pdf([detached]))
        table, = [t for t in report["tables"] if t["cells"]]
        self.assertEqual(table["raw_matrix"][0][1], "Red etc")
        marked, = [c for c in table["cells"] if "check_pdf_header_gap" in c.get("review_flags", [])]
        self.assertEqual(marked["id"], table["grid"][0][1])
        self.assertEqual(marked["status"], "unresolved")

    def test_units_are_not_a_data_row_and_interleaved_glyphs_do_not_form_a_label(self):
        def fixture(p, extra=False):
            p.setFont("Helvetica", 10)
            p.drawString(42, 705, "Table 1. Instrument summary")
            for y in (680, 644, 536):
                p.line(42, y, 410, y)
            for x, label in zip((46, 137, 228, 319), ("Sample", "Red", "Blue", "Gold")):
                p.drawString(x, 667, label)
                if x > 46:
                    p.drawString(x, 649, "(nm)")
            for i in range(6):
                y = 631 - i * 18
                p.drawString(46, y, "Group " + chr(65 + i))
                if extra and i == 3:
                    p.drawString(46, y - 2, "note")
                for j in range(1, 4):
                    p.drawString(46 + 91 * j, y, f"{31+i}.{j}5")

        data = self.parse(make_pdf([fixture, lambda p: fixture(p, True)]))
        tables = [t for t in data["tables"] if t["cells"]]
        self.assertFalse(any(t["page"] == 2 for t in tables))
        self.assertEqual(data["pages"][1]["table_regions"][0]["status"], "located_only")
        self.assertEqual(len(tables), 1)
        self.assertEqual(tables[0]["raw_matrix"][0], ["Sample", "Red\n(nm)", "Blue\n(nm)", "Gold\n(nm)"])
        self.assertEqual(tables[0]["raw_matrix"][1], ["Group A", "31.15", "31.25", "31.35"])
        self.assertEqual(len(tables[0]["grid"]), 7)

    def test_empty_last_heading_can_be_recovered_only_by_repartitioning_original_letters(self):
        def fixture(p):
            p.setFont("Times-Roman", 11)
            p.drawString(62, 607, "Table 3. Filter names")
            for y in (588, 568, 388):
                p.line(62, y, 419, y)
            for i, heading in enumerate(["Panel", "Red", "Blue", "Green", "Gold"]):
                p.drawString(67 + i * 76, 574, heading)
            for row in range(9):
                y = 554 - row * 20
                p.drawString(67, y, str(row + 1))
                for column in range(1, 5):
                    p.drawRightString(103 + 76 * column, y, chr(65 + row) + str(column))

        data = self.parse(make_pdf([fixture]))
        table, = [t for t in data["tables"] if t["cells"]]
        self.assertEqual(table["raw_matrix"][0], ["Panel", "Red", "Blue", "Green", "Gold"])
        self.assertEqual(table["raw_matrix"][-1], ["9", "I1", "I2", "I3", "I4"])

    def test_duplicate_text_layer_does_not_double_letters_in_readings(self):
        def twice(p):
            horizontal(p)
            p.drawString(164, 666, "Distance")

        report = self.parse(make_pdf([twice]))
        self.assertFalse(any(t["cells"] for t in report["tables"]))
        self.assertEqual(report["pages"][0]["table_regions"][0]["status"], "located_only")

    def test_repeated_gaps_under_two_line_header_preserve_glyphs_and_signs(self):
        data = self.parse(make_pdf([horizontal]))
        tables = [t for t in data["tables"] if t["cells"]]
        self.assertEqual(len(tables), 1)
        table = tables[0]
        self.assertEqual(table["raw_matrix"], [
            ["Panel", "Distance\n(cm)", "Mass\n(mg)"],
            *[[f"Group {i}", f"{i}.2", f"-0.{i}0 [3]"] for i in range(1, 5)],
        ])
        self.assertFalse(data["pages"][0].get("table_regions"))
        self.assertEqual(table["status"], "extracted_pending_review")
        for cell in table["cells"]:
            self.assertEqual(cell["span_evidence"], "text_inferred")
            self.assertIn("check_pdf_alignment", cell["review_flags"])
            self.assertEqual("".join(c["text"] for c in cell["raw_characters"]).replace(" ", ""),
                             "".join(cell["raw_text"].split()))
        self.assertIsNone(data["human_review"])
        self.assertEqual(data["science_approval"], "none")

    def test_unassigned_words_partial_rules_or_joined_values_keep_region_only(self):
        pages = [lambda p, f=f: horizontal(p, f) for f in ("empty", "note", "joined", "bar")]
        data = self.parse(make_pdf(pages))
        self.assertFalse(any(t["cells"] for t in data["tables"]))
        for p in data["pages"]:
            self.assertEqual(p["table_regions"][0]["status"], "located_only")

    def test_separate_captions_internal_separators_and_multiple_pages(self):
        def first(pdf):
            region(pdf, 680, "Table1.Panel specifications")
            region(pdf, 470, "Table 2. Instrument summary")

        def second(pdf):
            for i in range(24):
                pdf.drawString(32, 680 - 18 * i, "Additional notes on operating conditions.")
            region(pdf, 680, "Table S3: Instrument summary", x=303)

        data = self.parse(make_pdf([first, second]))
        self.assertEqual([[f["label"] for f in p["table_regions"]] for p in data["pages"]],
                         [["Table1", "Table 2"], ["Table S3"]])
        for p in data["pages"]:
            for item in p["table_regions"]:
                self.assertEqual(item["status"], "located_only")
                self.assertNotIn("cells", item)
                self.assertEqual(item["coordinates"], "pdf_points_top_left")
        self.assertEqual(data["pages"][0]["table_regions"][0]["bbox"], [47, 60, 251, 180])
        self.assertEqual(data["pages"][1]["table_regions"][0]["bbox"], [315, 60, 519, 180])
        self.assertIsNone(data["human_review"])
        self.assertEqual(data["science_approval"], "none")

    def test_wide_bilingual_captions_locate_one_region_without_converting_its_values(self):
        from types import SimpleNamespace
        from litsearch.pdf_regions import caption_label, captioned_regions

        for title, name in (("表１ ２２种成分的线性范围", "表１"), ("表 ７ 样品回收率", "表 ７"),
                            ("Ｔａｂｌｅ１ Ｄｅｔｅｃｔｉｏｎ", "Ｔａｂｌｅ１"),
                            ("ＴＡＢＬＥ Ｓ２． Results", "ＴＡＢＬＥ Ｓ２")):
            self.assertEqual(caption_label(title), name)
        for text in ("表１ 显示样品的含量", "表２ 中的数据", "表１２ 图中标明了数值。",
                     "表２－４ 均为示意", "Ｔａｂｌｅ１．２ reports", "Ｔａｂｌｅ１ shows results."):
            self.assertFalse(caption_label(text), text)
        lines = [dict(text=t, top=y, bottom=y + 9, x0=70, x1=310)
                 for y, t in ((50, "表１ ２２种成分的含量"), (63, "Ｔａｂｌｅ１ Ｍｅａｓｕｒｅｍｅｎｔｓ"))]
        words = [dict(top=y, x0=x, x1=x + 29, text="０．２") for y in (87, 112, 137) for x in (48, 187)]
        page = SimpleNamespace(width=580, height=740, table_layout=(lines, [], None),
                               edges=[dict(x0=40, x1=350, top=y, width=310, orientation="h") for y in (80, 100, 160)],
                               extract_words=lambda: words)
        item, = captioned_regions(page)
        self.assertEqual(item["bbox"], [40, 80, 350, 160])
        self.assertEqual(item["status"], "located_only")
        self.assertTrue(all(w["text"] == "０．２" for w in words))

    def test_sentences_charts_missing_rules_and_a_distant_label_are_not_tables(self):
        def distant(pdf):
            pdf.drawString(35, 695, "Table 7. Distant title")
            region(pdf, 310, "")

        def borders(pdf):
            pdf.drawString(45, 689, "Table 8. Section")
            for y in (680, 610, 560):
                pdf.line(45, y, 267, y)

        pages = [lambda p, label=t: region(p, 655, label) for t in (
            "Table 2 shows the changes.", "Figure 3. Instrument plot", "Table1.2 reports a number",
            "Table 2–4 are below.", "For details see Table 4.", "Table of contents")]
        for p in self.parse(make_pdf([*pages, distant, borders]))["pages"]:
            self.assertFalse(p.get("table_regions"), p["page"])

    def test_long_caption_requires_contiguous_aligned_lines(self):
        def wrapped(pdf, interrupted):
            pdf.setFont("Helvetica", 10)
            pdf.drawString(35, 685, "Table 4. Optical values for panels and filters")
            for i in range(1, 9):
                if interrupted and i in (3, 4):
                    continue
                pdf.drawString(35, 685 - i * 12, "Measurements on the same two test panels")
            region(pdf, 575, "")

        report = self.parse(make_pdf([lambda p: wrapped(p, False), lambda p: wrapped(p, True)]))
        self.assertEqual(report["pages"][0]["table_regions"][0]["label"], "Table 4")
        self.assertFalse(report["pages"][1].get("table_regions"))

    @unittest.skipUnless(importlib.util.find_spec("pypdfium2"), "PDF renderer")
    def test_unreadable_grid_is_viewable_without_inventing_a_cell(self):
        raw = make_pdf([lambda p: region(p, 640)])
        report = self.parse(raw)
        original = copy.deepcopy(report)
        view = review_html(report, raw, ".pdf", 4_000_000, 4_000_000)
        doc = json.loads(re.search(rb'<script type="application/json" id="data">(.*?)</script>', view, re.S)[1])
        self.assertEqual(doc["sha256"], hashlib.sha256(raw).hexdigest())
        areas = [g for g in doc["groups"] if g.get("region")]
        self.assertEqual(len(areas), 1)
        self.assertEqual(areas[0]["cells"], [])
        self.assertTrue(areas[0]["png"])
        self.assertEqual(report, original)
        self.assertIn("未拆格", doc["pages"][0][1])

    def test_matching_complete_table_has_no_extra_region_to_check(self):
        def ruled(pdf):
            pdf.drawString(35, 695, "Table 1. Light readings")
            pdf.grid([35, 152, 250, 340], [680, 650, 620, 590, 560])
            for i, label in enumerate(["Sample", "A", "B", "C"]):
                pdf.drawString(45, 662 - i * 30, label)
                pdf.drawString(160, 662 - i * 30, "Time" if not i else f"3.{i}")
                pdf.drawString(264, 662 - i * 30, "Flux" if not i else f"4.{i}")

        report = self.parse(make_pdf([ruled]))
        self.assertEqual(len(report["tables"][0]["grid"]), 4)
        self.assertFalse(report["pages"][0].get("table_regions"))
