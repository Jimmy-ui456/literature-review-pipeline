"""Run the local test suite with both document integration tests required."""

from __future__ import annotations

import argparse
import importlib.util
import os
import shutil
import subprocess
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
DEFAULT_PDF = ROOT / "tmp" / "test-fixtures" / "document-table-regression.pdf"
PDF_ENV = "LITSEARCH_DPANTHENOL_PDF"
DOCUMENT_TESTS = {
    "tests.test_document_parse.SyntheticPDFTests.test_actual_dpanthenol_pdf_page3_table_integrity",
    "tests.test_document_parse.SyntheticPDFTests.test_real_tesseract_on_synthetic_image",
}


def find_tesseract(directory: Path | None) -> Path | None:
    executable = "tesseract.exe" if os.name == "nt" else "tesseract"
    if directory is not None:
        candidate = ROOT / directory.expanduser() / executable
        return candidate.resolve() if candidate.is_file() and os.access(candidate, os.X_OK) else None

    on_path = shutil.which(executable)
    if on_path:
        return Path(on_path).absolute()
    if os.name == "nt":
        for variable in ("ProgramW6432", "ProgramFiles", "ProgramFiles(x86)"):
            if base := os.environ.get(variable):
                candidate = Path(base) / "Tesseract-OCR" / executable
                if candidate.is_file():
                    return candidate
    return None


class LocalTestResult(unittest.TextTestResult):
    def __init__(self, stream, descriptions, verbosity):
        super().__init__(stream, descriptions, verbosity)
        self.passed_document_tests: set[str] = set()

    def addSuccess(self, test):
        super().addSuccess(test)
        if test.id() in DOCUMENT_TESTS:
            self.passed_document_tests.add(test.id())


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pdf", type=Path, help=f"Original PDF, overriding {PDF_ENV} and {DEFAULT_PDF.relative_to(ROOT)}")
    parser.add_argument("--tesseract-dir", type=Path, help="Directory containing the Tesseract executable")
    args = parser.parse_args()

    pdf = (ROOT / (args.pdf or Path(os.environ.get(PDF_ENV) or DEFAULT_PDF)).expanduser()).resolve()
    tesseract = find_tesseract(args.tesseract_dir)
    problems = []
    if not pdf.is_file():
        problems.append(f"PDF fixture missing: {pdf}. Use --pdf or place the original PDF at {DEFAULT_PDF}.")
    missing_modules = [name for name in ("pdfplumber", "reportlab", "pypdfium2", "PIL", "bibtexparser", "pylatexenc")
                       if importlib.util.find_spec(name) is None]
    if missing_modules:
        problems.append(f"Missing Python modules: {', '.join(missing_modules)}. Install the parsing and test extras.")
    if tesseract is None:
        problems.append("Tesseract executable missing. Install Tesseract or provide --tesseract-dir.")
    else:
        try:
            languages = subprocess.run([tesseract, "--list-langs"], capture_output=True, text=True,
                                       encoding="utf-8", errors="replace", timeout=10, check=True)
            if "eng" not in languages.stdout.splitlines():
                problems.append("Tesseract English language data missing. Install eng.traineddata.")
        except (OSError, subprocess.SubprocessError) as exc:
            problems.append(f"Tesseract could not list its language data: {exc}")
    if problems:
        parser.error("\n".join(problems))

    os.environ[PDF_ENV] = str(pdf)
    os.environ["PATH"] = os.pathsep.join((str(tesseract.parent), os.environ.get("PATH", "")))
    os.chdir(ROOT)
    suite = unittest.defaultTestLoader.discover("tests", top_level_dir=".")
    runner = unittest.TextTestRunner(verbosity=2, resultclass=LocalTestResult)
    result = runner.run(suite)
    missed = DOCUMENT_TESTS - result.passed_document_tests
    for test_id in sorted(missed):
        runner.stream.write(f"Required document regression did not pass: {test_id}\n")
    return 0 if result.wasSuccessful() and not missed else 1


if __name__ == "__main__":
    raise SystemExit(main())
