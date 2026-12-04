"""Audit the structure and provenance links of locally saved review evidence."""

from __future__ import annotations

import argparse
import hashlib
import json
import re
from math import isfinite
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from .core import norm_doi


def gate(evidence_file: Path, draft_file: Path) -> dict[str, Any]:
    """Check evidence records linked by a draft and hash the bytes checked."""
    evidence_bytes, draft_bytes = evidence_file.read_bytes(), draft_file.read_bytes()
    records = json.loads(evidence_bytes.decode("utf-8-sig"))["evidence"]
    if not isinstance(records, list):
        raise ValueError("Expected a list of evidence records")
    evidence = {}
    for card in records:
        if not isinstance(card, dict):
            raise ValueError("Expected an object for each evidence record")
        key = card.get("id")
        if not isinstance(key, str) or not re.fullmatch(r"E\d+", key) or key in evidence:
            raise ValueError(f"Invalid or duplicate evidence ID: {key}")
        evidence[key] = card

    draft = draft_bytes.decode("utf-8-sig")
    references = set(re.findall(r"\[(E\d+)\]", draft))
    if not references:
        raise ValueError("No evidence IDs in draft; use [E01] after a supported claim")
    faults = []
    for key in sorted(references):
        card = evidence.get(key)
        if not card:
            faults.append(f"{key}: missing evidence")
            continue
        if card.get("level") != "primary_full_text" or card.get("check") != "matched":
            faults.append(f"{key}: primary full-text evidence and a source match are required")
        source = urlsplit(str(card.get("url", "")))
        if not norm_doi(card.get("doi")) or source.scheme != "https" or not source.hostname:
            faults.append(f"{key}: missing DOI or HTTPS source")
        if not all(isinstance(card.get(field), str) and card[field].strip() for field in ("locator", "note")):
            faults.append(f"{key}: missing locator or evidence note")
        if card.get("kind") == "quantitative":
            for field in ("metric", "value", "unit", "conditions", "baseline"):
                value = card.get(field)
                present = isinstance(value, str) and bool(value.strip())
                if field == "value":
                    present = present or type(value) is int or (isinstance(value, float) and isfinite(value))
                if not present:
                    faults.append(f"{key}: missing {field}")
        if card.get("method") in ("ocr", "image_table", "figure_readout"):
            visual_check = card.get("visual_check")
            if isinstance(visual_check, str):
                visual_check = visual_check.strip().casefold() not in {
                    "", "0", "false", "no", "none", "null", "n/a", "pending", "unchecked", "not checked",
                }
            if visual_check is not True:
                faults.append(f"{key}: extraction requires a recorded visual check")

    return {
        "status": "fail" if faults else "structural_pass",
        "evidence_sha256": hashlib.sha256(evidence_bytes).hexdigest(),
        "draft_sha256": hashlib.sha256(draft_bytes).hexdigest(),
        "linked_evidence": len(references),
        "issues": faults,
    }


def verify_round(round_dir: Path) -> dict[str, Any]:
    """Recheck a saved review package and its optional correction."""
    root = round_dir.resolve()

    def confined(base, relative):
        if not isinstance(relative, str) or not relative.strip():
            raise ValueError("Missing round-relative path")
        path = Path(relative)
        if path.anchor or ".." in path.parts:
            raise ValueError(f"Path must stay within the round: {relative}")
        resolved = (base / path).resolve()
        if not resolved.is_relative_to(root):
            raise ValueError(f"Path must stay within the round: {relative}")
        return resolved

    def read_json(path):
        data = json.loads(path.read_text(encoding="utf-8-sig"))
        if not isinstance(data, dict):
            raise ValueError(f"Expected a JSON object: {path.name}")
        return data

    def check_verdict(path, expected):
        lines = path.read_text(encoding="utf-8-sig").splitlines()
        opening = next(
            (line.strip() for line in lines if line.strip() and not line.lstrip().startswith("#")), "",
        )
        if not re.match(rf"(?:\*\*)?{expected}(?=\s|[。.,，:：!*]|$)", opening):
            raise ValueError(f"Opening verdict must be {expected}: {path.relative_to(root)}")

    def check_version(directory, hashes):
        if not isinstance(hashes, dict):
            raise ValueError(f"Missing SHA256 map: {directory.relative_to(root)}")
        files = {
            key: confined(directory, name)
            for key, name in (
                ("evidence", "evidence.json"), ("baseline", "baseline.md"), ("revised", "revised.md"),
            )
        }
        for draft in ("baseline", "revised"):
            computed = gate(files["evidence"], files[draft])
            for key, digest in (("evidence", computed["evidence_sha256"]), (draft, computed["draft_sha256"])):
                if digest != str(hashes.get(key, "")).lower():
                    raise ValueError(f"SHA256 mismatch: {files[key].relative_to(root)}")
            if computed["status"] != "structural_pass":
                raise ValueError(f"Recomputed gate failed: {files[draft].relative_to(root)}")
            names = (f"{draft}-gate.json", f"gate-{draft}.json")
            receipts = [confined(directory, name) for name in names if (directory / name).exists()]
            if not receipts:
                raise ValueError(f"Missing gate receipt: {directory.relative_to(root)} / {draft}")
            for receipt in receipts:
                if read_json(receipt) != computed:
                    raise ValueError(f"Gate receipt mismatch or conflict: {receipt.relative_to(root)}")
        return files

    try:
        run = read_json(confined(root, "run.json"))
        if run.get("stage") != "validated":
            raise ValueError("Round stage must be validated")
        review = confined(root, run.get("independent_review"))
        check_verdict(review, "PASS")
        check_version(root, run.get("sha256"))
        correction = run.get("correction")
        if correction is not None or review.parent != root:
            if not isinstance(correction, dict) or correction.get("status") != "passed" or review.parent == root:
                raise ValueError("A correction requires passed status and a PASS review in its subdirectory")
            for key in ("directory", "path"):
                if key in correction and confined(root, correction[key]) != review.parent:
                    raise ValueError(f"Correction {key} disagrees with the independent review directory")
            initial_review = confined(root, correction.get("initial_review", "independent-review.md"))
            if initial_review.parent != root:
                raise ValueError("Original REWORK review must be in the round root")
            check_verdict(initial_review, "REWORK")
            corrected_hashes = correction.get("sha256")
            corrected_files = check_version(review.parent, corrected_hashes)
            for key, expected in corrected_files.items():
                if key in correction and confined(root, correction[key]) != expected:
                    raise ValueError(f"Correction {key} does not match the reviewed file")
            manifest = review.parent / "sha256.json"
            if manifest.exists() or manifest.is_symlink():
                recorded = read_json(confined(review.parent, manifest.name))
                for key in corrected_files:
                    if str(recorded.get(key, "")).lower() != str(corrected_hashes[key]).lower():
                        raise ValueError(f"Correction SHA256 manifest disagrees with run.json: {key}")
        for field in ("original_fulltext_files", "original_pdf_files_retained", "pdf_originals_archived"):
            if field in run and (type(run[field]) is not int or run[field] != 0):
                raise ValueError(f"Reported original archive count is not zero: {field}")
        pdfs = [path.relative_to(root).as_posix() for path in root.rglob("*")
                if path.suffix.lower() == ".pdf" and (path.is_file() or path.is_symlink())]
        if pdfs:
            raise ValueError("PDF files are present: " + ", ".join(sorted(pdfs)))
    except (OSError, ValueError, KeyError, TypeError, RuntimeError) as exc:
        return {"status": "fail", "issues": [str(exc)]}
    return {"status": "verified", "independent_review": review.relative_to(root).as_posix(), "issues": []}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    gate_command = commands.add_parser("gate", help="Check evidence links in a draft")
    gate_command.add_argument("--evidence", type=Path, required=True)
    gate_command.add_argument("--draft", type=Path, required=True)
    verify_command = commands.add_parser("verify-round", help="Recheck a saved evidence audit package")
    verify_command.add_argument("--round-dir", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        if args.command == "gate":
            result = gate(args.evidence, args.draft)
        else:
            result = verify_round(args.round_dir)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        result = {"status": "fail", "issues": [str(exc)]}
    print(json.dumps(result, indent=2))
    return 2 if result["status"] == "fail" else 0


if __name__ == "__main__":
    raise SystemExit(main())
