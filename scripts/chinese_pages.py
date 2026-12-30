"""Generate local, label-first Chinese OCR samples without shipping fonts or page images."""
from __future__ import annotations

import io
import random
from pathlib import Path

TABLES = ("plain", "signed", "missing", "units", "intervals", "boxed")
CONTROLS = ("body", "years", "contents", "references", "labels", "steps")
_NAMES = ("白色陶瓷", "青色树脂", "绿色滤片", "透明材料", "金属薄膜", "无色玻璃", "红色镜片", "抛光镜面", "蓝色滤片", "对照样片")
_TITLES = ("材料和方法", "特性分析", "测量记录", "误差分析", "比较与讨论", "参考文献")


def read_font(path: Path) -> bytes:
    """Use one explicit local font for the whole experiment, with a simple coverage check."""
    from PIL import ImageFont

    limit = 64 * 1024 * 1024
    if not path.is_file() or path.stat().st_size > limit:
        raise ValueError("Use a local font file no larger than 64 MiB")
    with path.open("rb") as source:
        raw = source.read(limit + 1)
    if not raw or len(raw) > limit:
        raise ValueError("Invalid font size")
    face = ImageFont.truetype(io.BytesIO(raw), 32)
    masks = {bytes(face.getmask(c, "L")) for c in "玻璃薄膜测量表"}
    if len(masks) != 7 or not all(any(mask) for mask in masks):
        raise ValueError("Font does not render distinct Han characters, use a Simplified Chinese font")
    return raw


def example(layout: str, seed: int, repetition: int, *, font: bytes) -> tuple[bytes, list[list[str]], int]:
    from PIL import Image, ImageDraw, ImageFont

    if layout not in TABLES + CONTROLS:
        raise ValueError(f"Unknown layout: {layout}")
    rng = random.Random(f"han-tables-v1/{seed}/{layout}/{repetition}")
    size = rng.choice((22, 26, 30, 34, 38))
    pitch = round(size * rng.uniform(1.75, 2.25))
    count = rng.randint(5, len(_NAMES))
    rows = []
    if layout in TABLES:
        rows.append(["样品编号", "材料", "长度 (cm)", "功率 (W)", "电压 (V)"])
        for i, name in enumerate(rng.sample(_NAMES, count)):
            values = [f"A{10 + i}", name]
            for j, unit in enumerate(("cm", "W", "V")):
                text = f"{rng.randint(1, 95)}.{rng.randint(0, 99):02}"
                if layout == "signed":
                    text = rng.choice(("+", "-")) + text
                if layout == "missing" and j == 1 and i == count // 2:
                    text = ""
                if layout == "units":
                    text += " " + unit
                if layout == "intervals" and j == 0:
                    text += f" ± 0.{rng.randint(1, 9)}"
                values.append(text)
            rows.append(values)

    image = Image.new("L", (51 * size, (count + 3) * pitch), 255)
    draw = ImageDraw.Draw(image)
    face = ImageFont.truetype(io.BytesIO(font), size)

    def put(x, line, text, anchor="lm"):
        draw.text((round(x * size), round((.65 + line) * pitch)), text, anchor=anchor, fill=0, font=face)

    if rows:
        put(1.5, 0, f"表 {rng.randint(1, 9)}  光学测量结果")
        cuts = (1, 9, 17, 28, 39, 50)
        if layout == "boxed":
            for i in range(count + 2):
                y = round((1.15 + i) * pitch)
                draw.line((size, y, 50 * size, y), fill=0, width=2)
            for x in cuts:
                draw.line((x * size, 1.15 * pitch, x * size, (count + 2.15) * pitch), fill=0, width=2)
        modes = ["lm", "lm", *(rng.choice(("lm", "mm", "rm")) for _ in range(3))]
        for line, row in enumerate(rows, 1):
            for col, text in enumerate(row):
                a, b = cuts[col:col + 2]
                mode = modes[col]
                put({"lm": a + .7, "mm": (a + b) / 2, "rm": b - .7}[mode], line, text, mode)
    else:
        title = {"contents": "目 录", "references": "参考文献", "labels": "图 3  光谱对比"}
        put(1.5, 0, title.get(layout, "结果与讨论"))
        for i in range(1, count + 1):
            if layout == "body":
                put(1.5, i, "本文对多种样品的光学特性进行比较。")
                put(27, i, "对于可能存在的误差，还需要进一步分析。")
            elif layout == "years":
                put(1.5, i, f"第{i}组观察到{i + 4}个反射光点。")
                put(27, i, f"另有{i * 3}次测量完成于{2000 + i}年。")
            elif layout == "contents":
                put(1.5, i, str(i))
                put(6, i, rng.choice(_TITLES))
                put(49, i, str(4 + 8 * i), "rm")
            elif layout == "references":
                put(1.5, i, f"[{i}]")
                put(6, i, "李云等. 光学薄膜的反射特性研究. 示例期刊.")
                put(49, i, str(2010 + i), "rm")
            elif layout == "steps":
                put(1.5, i, str(i))
                put(6, i, "按上文说明检查各组的仪器，核对记录是否齐全。")
            else:
                put(2, i, str((count - i) * 10))
                put(28, i, str((count - i) * 25))
    with io.BytesIO() as buffer:
        image.save(buffer, format="PNG")
        return buffer.getvalue(), rows, 200
