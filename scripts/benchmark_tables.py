"""Offline, reproducible table checks. Run with python -m scripts.benchmark_tables."""
from __future__ import annotations

import argparse
import hashlib
import io
import json
import random
import re
import sys
from collections import Counter
from collections.abc import Sequence
from functools import partial
from importlib.metadata import version
from pathlib import Path

from litsearch.document_parse import DocumentBytes, Options, parse_document

TABLES = ("two_columns", "signed", "missing", "units", "comma", "intervals", "boxed", "broken_rules")
CONTROLS = ("body", "years", "contents", "references")


def example(layout: str, seed: int, repetition: int) -> tuple[bytes, list[list[str]], int]:
    """Create the labelled text first. Never use parser output to generate labels."""
    from reportlab.pdfgen.canvas import Canvas

    rng = random.Random(f"tables-v1/{seed}/{layout}/{repetition}")
    dpi = rng.choice((125, 150, 180, 200, 240, 300))
    point = rng.choice((9, 10, 11, 12, 13))
    font = rng.choice(("Helvetica", "Times-Roman", "Courier", "Helvetica-Bold", "Times-Italic"))
    pitch = rng.choice((20, 22, 25, 27))
    count = rng.randint(6, 11)
    buffer = io.BytesIO()
    canvas = Canvas(buffer, pagesize=(700, 440), invariant=1)
    canvas.setFont(font, point)
    rows = []
    if layout in TABLES:
        columns = 2 if layout == "two_columns" else 3 if layout == "intervals" else 4
        rows.append(["Sample", "Length (cm)", "Power (W)", "Angle"][:columns])
        for i in range(count):
            row = [f"Run{i + 10}"]
            for col in range(1, columns):
                value = f"{rng.randint(1, 80)}.{rng.randint(0, 99):02}"
                if layout == "signed":
                    value = rng.choice(("+", "-")) + value
                if layout == "comma":
                    value = value.replace(".", ",")
                if layout == "missing" and i == count // 2 and col == 1:
                    value = ""
                if layout == "units" and col == 2:
                    value += " W"
                if layout == "intervals" and col == 1:
                    value += f" ± 0.{rng.randint(1, 9)}"
                row.append(value)
            rows.append(row)
        canvas.drawString(28, 410, "Table 2. Optical measurements")
        width = 640 / columns
        if layout in ("boxed", "broken_rules"):
            bottom = 390 - pitch * len(rows)
            for j in range(columns + 1):
                x = 26 + width * j
                canvas.line(x, 390, x, bottom + (pitch * .65 if layout == "broken_rules" else 0))
            for i in range(len(rows) + 1):
                canvas.line(26, 390 - pitch * i, 666, 390 - pitch * i)
        alignment = [0] + [rng.randrange(3) for _ in range(columns - 1)]
        for i, row in enumerate(rows):
            for col, text in enumerate(row):
                if not text:
                    continue
                mode = alignment[col]
                draw = (canvas.drawString, canvas.drawCentredString, canvas.drawRightString)[mode]
                draw(26 + width * col + (8, width / 2, width - 8)[mode], 390 - pitch * (i + .68), text)
    elif layout in CONTROLS:
        for i in range(count):
            y = 380 - pitch * i
            if layout == "body":
                canvas.drawString(26, y, "We compared the samples separately.")
                canvas.drawString(362, y, "The results appear on the next page.")
            elif layout == "years":
                canvas.drawString(26, y, f"Group {i + 1} had {rng.randint(2, 45)} records")
                canvas.drawString(362, y, f"{rng.randint(2, 32)} were collected in {1992 + i}")
            elif layout == "contents":
                canvas.drawString(26, y, rng.choice(("Optical signals", "Tests of light", "Refraction")))
                canvas.drawRightString(642, y, str(16 + 3 * i))
            else:
                canvas.drawString(26, y, f"[{i + 1}]")
                canvas.drawString(90, y, "Lee and Gray. Tests of a glass surface.")
                canvas.drawString(570, y, str(1985 + i))
    else:
        raise ValueError(f"Unknown layout: {layout}")
    canvas.save()
    return buffer.getvalue(), rows, dpi


_READING = re.compile(
    r"([+−-]?[0-9]+(?:[.,][0-9]+)?)"
    r"(?:[ \u00a0\u202f]*±[ \u00a0\u202f]*([0-9]+(?:[.,][0-9]+)?))?"
    r"(?:[ \u00a0\u202f]*([a-zA-Zµμ°%/]{1,12}))?"
)


def _spacing_only(expected: str, actual: str) -> bool:
    """Separate unit/± spacing in mismatches. Keep digits, signs, case and precision literal."""
    gold, observed = _READING.fullmatch(expected), _READING.fullmatch(actual)
    return bool(gold and observed and gold.groups() == observed.groups())


def score(expected: list[list[str]], candidates: list[dict], *, include_comparison: bool = True) -> Counter:
    """Score coordinates, not a bag of values or the best of several predictions."""
    tables = [t for t in candidates if t["cells"]]
    result = Counter(withheld_grids=len(candidates) - len(tables))
    if not expected:
        result.update(negative_pages=1, false_positive_pages=int(bool(tables)))
        return result
    predictions = [[[str(v or "").strip() for v in row] for row in t["raw_matrix"]] for t in tables]
    dimensions_ok = len(predictions) == 1 and list(map(len, predictions[0])) == list(map(len, expected))
    result.update(positive_pages=1, detected_pages=int(bool(tables)), exact_pages=int(predictions == [expected]),
                  dimensions_ok=int(dimensions_ok), extra_tables=max(0, len(tables) - 1))
    actual = predictions[0] if predictions else []
    ignored = set() if include_comparison else {"check_ocr_difference", "check_ocr_alignment", "check_ocr_warning"}
    cells = tables[0]["cells"] if tables else ()
    flagged = {(c["row"], c["column"]) for c in cells if any(f not in ignored for f in c.get("review_flags", ()))}
    for i, row in enumerate(expected):
        for j, gold in enumerate(row):
            observed = actual[i][j] if i < len(actual) and j < len(actual[i]) else ""
            if not gold:
                continue
            result["cells"] += 1
            result["correct_cells"] += int(observed == gold)
            if i and not j:
                result["row_labels"] += 1
                result["row_labels_correct"] += int(observed == gold)
                result["row_labels_missing"] += int(not observed)
                wrong_label = bool(observed) and observed != gold
                result["row_labels_wrong"] += int(wrong_label)
                result["row_labels_wrong_flagged"] += int(wrong_label and (i, j) in flagged)
                result["row_labels_correct_flagged"] += int(observed == gold and (i, j) in flagged)
            if re.search(r"[\u3400-\u4dbf\u4e00-\u9fff]", gold):
                result["han_cells"] += 1
                result["han_correct"] += int(observed == gold)
            if i and j and re.search(r"\d", gold):
                result["numeric_cells"] += 1
                result["numeric_correct"] += int(observed == gold)
                result["numeric_missing"] += int(not observed)
                wrong = bool(observed) and observed != gold
                result["numeric_wrong"] += int(wrong)
                spacing = wrong and _spacing_only(gold, observed)
                result["numeric_spacing_only"] += int(spacing)
                result["numeric_spacing_only_flagged"] += int(spacing and (i, j) in flagged)
                result["numeric_flagged"] += int((i, j) in flagged)
                result["numeric_wrong_flagged"] += int(wrong and (i, j) in flagged)
                result["numeric_correct_flagged"] += int(observed == gold and (i, j) in flagged)
    result["extra_filled_cells"] += sum(
        1 for k, matrix in enumerate(predictions) for i, row in enumerate(matrix)
        for j, value in enumerate(row) if value and (
            k or i >= len(expected) or j >= len(expected[i]) or not expected[i][j])
    )
    return result


def _raster(pdf: bytes, dpi: int):
    import pypdfium2 as pdfium

    with pdfium.PdfDocument(pdf) as doc:
        page = doc[0]
        try:
            bitmap = page.render(scale=dpi / 72)
            try:
                return bitmap.to_pil().convert("L")
            finally:
                bitmap.close()
        finally:
            page.close()


def mixed_page(layout: str, seed: int, repetition: int) -> tuple[bytes, list[list[str]], int]:
    """Searchable paragraphs and title, raster-only measurements or a non-table control."""
    from reportlab.lib.utils import ImageReader
    from reportlab.pdfgen.canvas import Canvas

    pdf, expected, dpi = example(layout, seed, repetition)
    rng = random.Random(f"mixed-v1/{layout}/{seed}/{repetition}")
    with _raster(pdf, dpi) as whole:
        # The source table begins 50 points below the top. Exclude its original title.
        image = whole.crop((0, round(45 * dpi / 72), whole.width, whole.height))
    width = rng.choice((435, 480, 520))
    height = width * image.height / image.width
    x, other = rng.sample((24, width + 56), 2)
    buf = io.BytesIO()
    page = Canvas(buf, pagesize=(2 * width + 80, 610), invariant=1)
    page.setFont("Helvetica-Bold", 12)
    page.drawString(x, 515, "Table 2. Optical measurements")
    page.drawImage(ImageReader(image), x, 515 - rng.randint(5, 17) - height, width, height)
    image.close()
    page.setFont("Times-Roman", 11)
    for y in range(575, 48, -16):
        page.drawString(other, y, "Most readings were obtained in the afternoon under stable conditions.")
        if y > 535 or y < 470 - height:
            page.drawString(x, y, "All measurements on this page were recorded by the same observer.")
    page.save()
    return buf.getvalue(), expected, rng.choice((180, 200, 220, 240))


def _scan_image(pdf: bytes, dpi: int, angle: float, seed: int, layout: str, repetition: int):
    """Drop all native text. Pair angles by keeping the other scan artifacts fixed."""
    from PIL import Image, ImageEnhance, ImageFilter

    gray = _raster(pdf, dpi)
    rng = random.Random(f"paired-print-v1/{layout}/{seed}/{repetition}")
    rotation = rng.choice((-1, 1)) * angle
    if rotation:
        gray = gray.rotate(rotation, resample=Image.Resampling.BICUBIC, fillcolor=255)
    gray = gray.filter(ImageFilter.GaussianBlur(radius=rng.uniform(.3, .65)))
    gray = ImageEnhance.Contrast(gray).enhance(rng.uniform(.72, .95))
    jpeg, png = io.BytesIO(), io.BytesIO()
    gray.save(jpeg, format="JPEG", quality=rng.randint(55, 85))
    jpeg.seek(0)
    with Image.open(jpeg) as scan:
        pixels = hashlib.sha256(scan.tobytes()).hexdigest()
        scan.save(png, format="PNG")
    return png.getvalue(), {"rotation_degrees_ccw": rotation, "grayscale_sha256": pixels}


def evaluate(seed: int, repeat: int, layouts: Sequence[str], tesseract: str, *,
             compare_ocr: bool = False, corpus: str = "standard", scan_angle: float | None = None,
             cjk_font: Path | None = None, language: str | None = None, tessdata_dir: str | None = None) -> dict:
    metadata = {}
    if cjk_font is not None and corpus != "chinese":
        raise ValueError("--cjk-font applies only to the Chinese corpus")
    if language is not None and not layouts:
        raise ValueError("--language requires --ocr-layout")
    if tessdata_dir is not None and not layouts:
        raise ValueError("--tessdata-dir requires --ocr-layout")
    if language is None:
        language = "chi_sim+eng" if corpus == "chinese" else "eng"
    if layouts:
        metadata["language"] = language
    if corpus == "two-column":
        from scripts import two_column_pages
        samples = two_column_pages.TABLES + two_column_pages.CONTROLS
        render = two_column_pages.example
    elif corpus == "standard":
        samples, render = TABLES + CONTROLS, example
    elif corpus == "mixed":
        if not layouts or scan_angle is not None:
            raise ValueError("Mixed PDF pages need --ocr-layout without --scan-angle")
        samples, render = TABLES + CONTROLS, mixed_page
    elif corpus == "chinese":
        from scripts import chinese_pages
        if not layouts or cjk_font is None or scan_angle is not None or compare_ocr:
            raise ValueError("Chinese images require --cjk-font and single-pass --ocr-layout")
        font = chinese_pages.read_font(cjk_font)
        samples = chinese_pages.TABLES + chinese_pages.CONTROLS
        render = partial(chinese_pages.example, font=font)
        metadata.update(font_sha256=hashlib.sha256(font).hexdigest(), pillow=version("Pillow"))
    else:
        raise ValueError(f"Unknown corpus: {corpus}")
    scanning = scan_angle is not None
    if scanning and (not 0 <= scan_angle <= 2 or not layouts or compare_ocr):
        raise ValueError("Simulated scans need --ocr-layout, one reading and an angle from 0 to 2")
    image_only = scanning or corpus == "chinese"
    layers = list(layouts) if image_only else ["native", *layouts]
    if compare_ocr:
        layers.extend(f"{mode}_checked" for mode in layouts)
    totals = {name: Counter() for name in layers}
    cases = []
    digest = hashlib.sha256()
    for repetition in range(repeat):
        for layout in samples:
            data, expected, dpi = render(layout, seed, repetition)
            case = {"layout": layout, "iteration": repetition, "dpi": dpi, "metrics": {}}
            if scanning:
                data, details = _scan_image(data, dpi, scan_angle, seed, layout, repetition)
                case.update(details)
            digest.update(hashlib.sha256(data).digest())
            digest.update(hashlib.sha256(json.dumps(expected).encode()).digest())
            if compare_ocr:
                case["check_dpi"] = max(300, dpi + 100)
            for mode in layouts or ("off",):
                policy = "auto" if corpus == "mixed" else "always"
                opts = Options(ocr="off" if mode == "off" else policy, dpi=dpi, language=language,
                               tessdata_dir=tessdata_dir,
                               ocr_check_dpi=case.get("check_dpi"),
                               ocr_layout="auto" if mode == "off" else mode, tesseract=tesseract)
                source = DocumentBytes(data, ".png" if image_only else ".pdf", keep_pdf_characters=False)
                report = parse_document(source, opts)
                page, = report["pages"]
                # Image failures live on the document, PDF failures on each page.
                errors = report["errors"] if image_only else page["errors"]
                if not image_only and (not page["native"] or any(e["layer"] == "native" for e in errors)):
                    raise RuntimeError(f"Native extraction failed at {layout}/{repetition}: {errors}")
                if not image_only and "native" not in case["metrics"]:
                    native = [t for t in report["tables"] if t["method"].startswith("pdfplumber")]
                    case["metrics"]["native"] = score(expected, native)
                if mode != "off":
                    if corpus == "mixed" and not page["ocr"] and not any(
                            error["layer"] in {"ocr", "ocr_focus"} for error in errors):
                        # Count automatic skips as empty predictions, never drop the page.
                        stats = score(expected, [])
                        stats["skipped_pages"] = 1
                        case["metrics"][mode] = stats
                        if compare_ocr:
                            case["metrics"][f"{mode}_checked"] = stats.copy()
                        continue
                    if not page["ocr"] or any(error["layer"] == "ocr" for error in errors):
                        raise RuntimeError(f"OCR failed at {layout}/{repetition}: {errors}")
                    candidates = page["ocr"]["table_candidates"]
                    stats = score(expected, candidates, include_comparison=False)
                    stats["noisy_pages"] += int(page["ocr"]["quality"] == "noisy_or_empty")
                    case["metrics"][mode] = stats
                    if compare_ocr:
                        if not page.get("ocr_check") or any(e["layer"] == "ocr_check" for e in errors):
                            raise RuntimeError(f"OCR comparison failed at {layout}/{repetition}: {errors}")
                        checked = score(expected, candidates)
                        checked["noisy_pages"] = stats["noisy_pages"]
                        case["metrics"][f"{mode}_checked"] = checked
            for name, values in case["metrics"].items():
                totals[name].update(values)
            cases.append(case)
    if corpus != "chinese":
        metadata.update(reportlab=version("reportlab"), pdfplumber=version("pdfplumber"))
    if scanning or corpus == "mixed":
        metadata.update(scan_angle=scan_angle, pillow=version("Pillow"), pypdfium2=version("pypdfium2"))
    return {"schema": "synthetic-tables/1", "synthetic": True, "seed": seed, "repeat": repeat, **metadata,
            "pages": len(cases), "corpus": corpus, "corpus_sha256": digest.hexdigest(),
            "totals": totals, "cases": cases}


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--corpus", choices=("standard", "two-column", "mixed", "chinese"), default="standard",
                        help="Standard (8+4), two columns (6+6), mixed PDFs (8+4) or Chinese images (6+6)")
    parser.add_argument("--cjk-font", type=Path, help="Local Simplified Chinese font file for --corpus chinese")
    parser.add_argument("--language", help="Tesseract language codes, default chi_sim+eng on Chinese images, eng otherwise")
    parser.add_argument("--repeat", type=int, default=1, help="Number of sets of twelve pages")
    parser.add_argument("--ocr-layout", choices=("auto", "column"), action="append", default=[])
    parser.add_argument("--scan-angle", type=float, metavar="DEGREES",
                        help="Render image-only pages with blur, JPEG and a paired ±0 to 2 degree tilt")
    parser.add_argument("--compare-ocr", action="store_true",
                        help="Measure additional flags after a second reading at max(300, dpi + 100)")
    parser.add_argument("--tesseract", default="tesseract")
    parser.add_argument("--tessdata-dir", help="Local folder of Tesseract language files for this run")
    parser.add_argument("--output", type=Path, help="New JSON file for per-page details; never overwritten")
    args = parser.parse_args(argv)
    if not 1 <= args.repeat <= 1000:
        parser.error("--repeat expects an integer in [1, 1000]")
    if args.compare_ocr and not args.ocr_layout:
        parser.error("--compare-ocr requires --ocr-layout")
    if args.language is not None and not args.ocr_layout:
        parser.error("--language requires --ocr-layout")
    if args.tessdata_dir is not None and not args.ocr_layout:
        parser.error("--tessdata-dir requires --ocr-layout")
    if args.corpus == "chinese":
        if not args.cjk_font or not args.ocr_layout or args.compare_ocr or args.scan_angle is not None:
            parser.error("--corpus chinese requires --cjk-font and single-pass --ocr-layout")
    elif args.cjk_font is not None:
        parser.error("--cjk-font requires --corpus chinese")
    if args.corpus == "mixed" and (not args.ocr_layout or args.scan_angle is not None):
        parser.error("--corpus mixed requires --ocr-layout without --scan-angle")
    if args.scan_angle is not None and (not 0 <= args.scan_angle <= 2 or not args.ocr_layout or args.compare_ocr):
        parser.error("--scan-angle must be in [0, 2] and requires --ocr-layout without --compare-ocr")
    if args.output and args.output.exists():
        parser.error("--output must be a new file")
    try:
        report = evaluate(args.seed, args.repeat, list(dict.fromkeys(args.ocr_layout)), args.tesseract,
                          compare_ocr=args.compare_ocr, corpus=args.corpus, scan_angle=args.scan_angle,
                          cjk_font=args.cjk_font, language=args.language, tessdata_dir=args.tessdata_dir)
        if args.output:
            with args.output.open("x", encoding="utf-8") as dest:
                json.dump(report, dest, indent=2)
                dest.write("\n")
        print(json.dumps({key: value for key, value in report.items() if key != "cases"}, indent=2))
    except (OSError, ImportError, RuntimeError, ValueError) as exc:
        print(f"benchmark_tables: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
