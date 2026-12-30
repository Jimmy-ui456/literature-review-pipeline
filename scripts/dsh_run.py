"""Run a literature CLI from this checkout, keeping the caller's working directory."""
from __future__ import annotations

import importlib
import json
import os
from pathlib import Path
import shutil
import sys

ROOT = Path(__file__).resolve().parents[1]
ENTRYPOINTS = (
    "litsearch", "litsearch.discovery", "litsearch.discovery_bridge", "litsearch.engineering", "litsearch.synthesis",
    "litsearch.document_parse", "litsearch.screening_benchmark", "litsearch.service_probe",
    "litsearch.claim_links",
    "litsearch_zotero.dynamic_citations", "litsearch_zotero.word_plugin",
)


def load_entry(name: str):
    module = "litsearch.cli" if name == "litsearch" else name
    expected = ROOT.joinpath(*module.split(".")).with_suffix(".py")
    if not expected.is_file():
        raise ImportError(f"Missing source module: {expected}")
    loaded = importlib.import_module(module)
    if Path(loaded.__file__).resolve() != expected:
        raise ImportError(f"Unexpected module location: {loaded.__file__}")
    return loaded.main


def probe() -> dict:
    for name in ENTRYPOINTS:
        load_entry(name)
    for required in ("openpyxl", "pypdf", "lxml.etree"):
        importlib.import_module(required)
    optional = ["pdfplumber", "pypdfium2", "PIL.Image", "docx"]
    if os.name == "nt":
        optional.append("win32com.client")
    missing = []
    for name in optional:
        try:
            importlib.import_module(name)
        except (ImportError, OSError):
            missing.append(name)
    return {"source": str(ROOT), "missing_optional": missing, "tesseract": shutil.which("tesseract")}


def main(argv: list[str]) -> int:
    # The interpreter supplies dependencies only. Never fall back to an older installed wheel.
    sys.path.insert(0, str(ROOT))
    for package in ("litsearch", "litsearch_zotero"):
        if not (ROOT / package / "__init__.py").is_file():
            raise ImportError(f"Missing {package} in {ROOT}")
    if os.name == "nt" and not shutil.which("tesseract"):
        for key in ("ProgramW6432", "ProgramFiles", "ProgramFiles(x86)"):
            if base := os.environ.get(key):
                folder = Path(base) / "Tesseract-OCR"
                if (folder / "tesseract.exe").is_file():
                    os.environ["PATH"] = os.pathsep.join((str(folder), os.environ.get("PATH", "")))
                    break
    if argv == ["--probe"]:
        print(json.dumps(probe(), ensure_ascii=False))
        return 0
    if len(argv) < 2 or argv[0] != "-m" or argv[1] not in ENTRYPOINTS:
        print("Usage: dsh_run.py -m MODULE [args]  (" + ", ".join(ENTRYPOINTS) + ")", file=sys.stderr)
        return 2
    return load_entry(argv[1])(argv[2:])


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
