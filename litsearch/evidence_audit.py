"""Audit the structure and provenance links of locally saved review evidence."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
from math import isfinite
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from .core import norm_doi
from .jsonio import JSONReader, _unique_object

_ID = re.compile(r"E\d+")
_SOURCE_SHA256 = re.compile(r"[0-9a-fA-F]{64}")

# Consume the entire number and trailing whitespace before testing a separator.
# Avoid retrying shorter prefixes in prose. Python 3.10 lacks possessive quantifiers.
if sys.version_info >= (3, 11):
    _DIGITS = r"\d++"
    _GROUP_NUMBER = r"\d++\s*+"
else:
    _DIGITS = r"\d+"
    _GROUP_NUMBER = r"(?=(?P<number>\d+\s*))(?P=number)"

# Quickly skip prose such as [E02 to E03 title]. Then require a second ID
# and, for a range leading a list, only further IDs and separators.
_RANGE_SIGNS = "‥~～〜至到−‐‑‒﹣－"
_RANGE_OP = r"(?:(?i:to)|[" + _RANGE_SIGNS + r"]|\.{2,3}|…{1,2})"
_RANGE_CHARS = rf"(?=[\s\dE.,、，;；/{_RANGE_SIGNS}…–—tToO-]+\])"
# Broken separators must not hide a range. Keep adjacent codes like E03E04 intact.
_RANGE_TOKEN = rf"(?:[,，、;；/–—-]|(?<!\d)E\d+|{_RANGE_OP}\s*E\d+)"
_RANGE = rf"{_RANGE_CHARS}{_RANGE_OP}\s*E\d+(?:\s*{_RANGE_TOKEN})*\s*\]"

# Only [E01] takes the direct path. The explicit-list check rereads every
# other group from its opening bracket and never expands a range.
_LEADING = r"(?:\s+(?:[,，、;；]\s*)?|[,，、;；]\s*)"
_MARKER = re.compile(
    rf"\[(E{_DIGITS})\]|\[(?:E|{_LEADING}E){_GROUP_NUMBER}"
    rf"(?:[\[\],，、;；/–—-]|E\d|\Z|{_RANGE})"
)
_GROUP_ITEM = re.compile(r"\s*(E\d+)\s*([,，、;；\]])")
# Count CRLF once, at its LF. A lone CR also ends a line.
_PARAGRAPH_BREAK = re.compile(r"(?:\n|\r(?!\n))[^\S\r\n]*[\r\n]")


def _evidence_index(path: Path, *, expected: str | None = None,
                    root: Path | None = None) -> tuple[dict[str, dict], str]:
    raw = path.read_bytes()
    digest = hashlib.sha256(raw).hexdigest()
    if expected is not None and digest != expected:
        raise ValueError(f"SHA256 mismatch: {path.relative_to(root) if root else path.name}")
    text = raw.decode("utf-8-sig")
    del raw
    # Preserve per-card diagnostics for nonfinite readings. Never take the last duplicate field.
    try:
        records = json.JSONDecoder(object_pairs_hook=_unique_object, parse_constant=float).decode(text)["evidence"]
    except RecursionError as exc:
        raise ValueError("Evidence JSON nesting is too deep") from exc
    if not isinstance(records, list):
        raise ValueError("Expected a list of evidence records")
    evidence = {}
    for card in records:
        if not isinstance(card, dict):
            raise ValueError("Expected an object for each evidence record")
        key = card.get("id")
        if not isinstance(key, str) or not _ID.fullmatch(key) or key in evidence:
            raise ValueError(f"Invalid or duplicate evidence ID: {key}")
        evidence[key] = card
    return evidence, digest


def _line_breaks(text: str, start: int, end: int) -> int:
    count = text.count("\n", start, end)
    if cr := text.count("\r", start, end):
        count += cr - text.count("\r\n", start, end)
    return count


class _DraftLines:
    """Count uses on each line while the gate is already scanning the draft."""

    def __init__(self) -> None:
        self.by_id: dict[str, dict[str, int]] = {}
        self.line = 1
        self.line_key = "1"
        self.start = 0

    def record(self, draft: str, key: str, offset: int) -> None:
        # Reuse the JSON key across all citations on the same physical line.
        if breaks := _line_breaks(draft, self.start, offset):
            self.line += breaks
            self.line_key = str(self.line)
        self.start = offset
        counts = self.by_id.setdefault(key, {})
        counts[self.line_key] = counts.get(self.line_key, 0) + 1


class _DraftColumns:
    """Collect 1-based code point positions only when explicitly requested."""

    def __init__(self) -> None:
        self.by_id: dict[str, dict[str, list[int]]] = {}
        self.line = 1
        self.line_key = "1"
        self.start = 0
        self.last_break = -1

    def record(self, draft: str, key: str, offset: int) -> None:
        if breaks := _line_breaks(draft, self.start, offset):
            self.line += breaks
            self.line_key = str(self.line)
            # Search only the interval since the previous use, including a lone CR.
            self.last_break = max(draft.rfind("\n", self.start, offset),
                                  draft.rfind("\r", self.start, offset))
        self.start = offset
        uses = self.by_id.setdefault(key, {})
        columns = uses.get(self.line_key)
        if columns is None:
            uses[self.line_key] = [offset - self.last_break]
        else:
            columns.append(offset - self.last_break)


def _references(draft: str, lines: _DraftLines | _DraftColumns | None = None) -> set[str]:
    """Count explicit IDs, never infer a range or silently discard a malformed group."""
    references = set()
    for match in _MARKER.finditer(draft):
        if single := match[1]:
            references.add(single)
            if lines is not None:
                lines.record(draft, single, match.start(1))
            continue
        start = position = match.start() + 1
        while item := _GROUP_ITEM.match(draft, position):
            references.add(item[1])
            if lines is not None:
                lines.record(draft, item[1], item.start(1))
            position = item.end()
            if item[2] == "]":
                break
        if item is None or _PARAGRAPH_BREAK.search(draft, start, position):
            line = _line_breaks(draft, 0, start) + 1
            raise ValueError(f"List each evidence ID explicitly on line {line}, e.g. [E01, E02]")
    if not references:
        raise ValueError("No evidence IDs in draft; use [E01] after a supported claim")
    return references


def gate(evidence_file: Path, draft_file: Path) -> dict[str, Any]:
    """Check evidence records linked by a draft and hash the bytes checked."""
    draft = draft_file.read_bytes()
    evidence, digest = _evidence_index(evidence_file)
    return _gate(evidence, digest, draft)


def _gate(evidence: dict[str, dict], digest: str, draft_bytes: bytes, checked: set[str] | None = None, *,
          lines: _DraftLines | _DraftColumns | None = None) -> dict[str, Any]:
    text = draft_bytes.decode("utf-8-sig")
    draft_hash = hashlib.sha256(draft_bytes).hexdigest()
    del draft_bytes
    references = _references(text, lines)
    del text
    faults = []
    last_doi = last_url = None
    for key in sorted(references):
        if checked is not None and key in checked:
            continue
        card = evidence.get(key)
        if not card:
            faults.append(f"{key}: missing evidence")
            continue
        if card.get("level") != "primary_full_text" or card.get("check") != "matched":
            faults.append(f"{key}: primary full-text evidence and a source match are required")
        # Only reuse the format check for exactly the same identifiers.
        doi, url = card.get("doi"), card.get("url", "")
        if last_doi is None or doi != last_doi or url != last_url:
            source = urlsplit(str(url))
            if not norm_doi(doi) or source.scheme != "https" or not source.hostname:
                faults.append(f"{key}: missing DOI or HTTPS source")
            else:
                last_doi, last_url = doi, url
        locator, note = card.get("locator"), card.get("note")
        if not (isinstance(locator, str) and locator.strip() and isinstance(note, str) and note.strip()):
            faults.append(f"{key}: missing locator or evidence note")
        kind = card.get("kind")
        if isinstance(kind, str) and kind.strip().casefold() == "quantitative":
            for field in ("metric", "value", "unit", "conditions", "baseline"):
                value = card.get(field)
                if isinstance(value, str) and value.strip():
                    continue
                if field == "value" and (type(value) is int or (isinstance(value, float) and isfinite(value))):
                    continue
                faults.append(f"{key}: missing {field}")
        method = card.get("method")
        if isinstance(method, str) and method.strip().casefold() in ("ocr", "image_table", "figure_readout"):
            visual_check = card.get("visual_check")
            if isinstance(visual_check, str):
                label = visual_check.strip().casefold()
                visual_check = label not in {
                    "", "0", "false", "no", "none", "null", "n/a", "pending", "unchecked",
                } and not re.fullmatch(r"not\s+checked", label)
            if visual_check is not True:
                faults.append(f"{key}: extraction requires a recorded visual check")

    if checked is not None and not faults:
        checked.update(references)
    return {
        "status": "fail" if faults else "structural_pass",
        "evidence_sha256": digest,
        "draft_sha256": draft_hash,
        "linked_evidence": len(references),
        "issues": faults,
    }


def _source_version(card: dict) -> tuple[str | None, str | None]:
    version = card.get("source_sha256")
    if isinstance(version, str) and _SOURCE_SHA256.fullmatch(version):
        return version.lower(), None
    return None, "invalid_source_sha256" if "source_sha256" in card else "missing_source_sha256"


def review_map(evidence_file: Path, draft_file: Path, *, columns: bool = False) -> dict[str, Any]:
    """Order manual checks by declared document version. Never infer an XML numbering scheme."""
    # Finish indexing cards before loading a potentially large draft. Let the gate
    # release the original bytes before collecting per-use coordinates.
    evidence, digest = _evidence_index(evidence_file)
    lines = _DraftColumns() if columns else _DraftLines()
    location = "draft_columns" if columns else "draft_lines"
    report = _gate(evidence, digest, draft_file.read_bytes(), lines=lines)
    if report["status"] != "structural_pass":
        return {"status": "fail", "gate": report, location: lines.by_id, "science_approval": "none"}

    groups = {}
    unbound = []
    for key, uses in lines.by_id.items():
        card = evidence.pop(key)
        entry = {"id": key, location: uses, "url": card["url"], "locator": card["locator"]}
        doi = card["doi"]
        version, reason = _source_version(card)
        if reason:
            unbound.append({**entry, "doi": doi, "reason": reason})
            continue
        identity = doi, version
        if identity not in groups:
            groups[identity] = {"doi": doi, "source_sha256": version, "cards": []}
        groups[identity]["cards"].append(entry)
    return {"status": "pending_review", "gate": report, "science_approval": "none",
            "sources": list(groups.values()), "unbound": unbound}


def _shared_locators(locators: dict[str, str], separator: str | None) -> list[dict]:
    """Index exact matches across cards. Each original stays intact in card_locators."""
    by_text: dict[str, str | list[str]] = {}
    for key, original in locators.items():
        # Bound expansion before allocating a group per piece. Never truncate.
        parts = original.split(separator, 64) if separator is not None else (original,)
        if len(parts) > 64:
            raise ValueError(f"{key}: more than 64 locator parts. Omit or refine --locator-separator")
        for number, part in enumerate(parts, 1):
            if not part.strip():
                raise ValueError(f"{key}: empty locator part {number}. Check --locator-separator")
            # Allocate a list only for a second card, never a repeat on the same card.
            seen = by_text.get(part)
            if seen is None:
                by_text[part] = key
            elif isinstance(seen, str):
                if key != seen:
                    by_text[part] = [seen, key]
            elif seen[-1] != key:
                seen.append(key)
    # Several locations may need the very same set of cards side by side.
    shared: dict[tuple[str, ...], list[str]] = {}
    for part, cards in by_text.items():
        if isinstance(cards, list):
            shared.setdefault(tuple(cards), []).append(part)
    return [{"locators": parts, "cards": list(keys)} for keys, parts in shared.items()]


def review_pair(evidence_file: Path, baseline_file: Path, draft_file: Path, *,
                columns: bool = False, locator_separator: str | None = None) -> dict[str, Any]:
    """Map both drafts to one evidence snapshot. Never transfer a review verdict."""
    if locator_separator == "":
        raise ValueError("Expected a non-empty --locator-separator")
    evidence, digest = _evidence_index(evidence_file)
    capture = _DraftColumns if columns else _DraftLines
    previous, current = capture(), capture()
    checked: set[str] = set()

    def scan(path: Path, role: str, lines: _DraftLines | _DraftColumns) -> dict[str, Any]:
        try:
            return _gate(evidence, digest, path.read_bytes(), checked, lines=lines)
        except ValueError as exc:
            raise ValueError(f"{role}: {exc}") from exc

    baseline = scan(baseline_file, "--baseline", previous)
    report = scan(draft_file, "--draft", current)
    del checked
    suffix = "_columns" if columns else "_lines"
    result = {"status": "fail", "science_approval": "none", "baseline_gate": baseline, "gate": report,
              "baseline" + suffix: previous.by_id, "draft" + suffix: current.by_id}
    if baseline["status"] != "structural_pass" or report["status"] != "structural_pass":
        return result

    groups = {}
    unbound = []
    # Visit the current draft first, then any cards used only in the baseline.
    for key in current.by_id | previous.by_id:
        card = evidence.pop(key)
        doi, url, locator = card["doi"], card["url"], card["locator"]
        version, reason = _source_version(card)
        if reason:
            unbound.append({"id": key, "doi": doi, "url": url, "locator": locator, "reason": reason})
            continue
        identity = doi, version, url
        if identity not in groups:
            groups[identity] = {"doi": doi, "source_sha256": version, "url": url, "card_locators": {}}
        groups[identity]["card_locators"][key] = locator
    del evidence
    for source in groups.values():
        source["shared"] = _shared_locators(source["card_locators"], locator_separator)
    result.update(status="pending_review", sources=list(groups.values()), unbound=unbound,
                  locator_separator=locator_separator)
    return result


def _review_digest(relative: Path, declared: str, additional: dict, *, legacy_role=False) -> str | None:
    if not additional:
        return None
    names = {relative, Path(declared)}
    if legacy_role:
        names.add(Path("source_review"))  # Early manifests used a role name.
    # Match only the review being read. Do not open paths supplied in the hash map.
    digest = None
    for name, value in additional.items():
        if Path(name.rstrip(" .")) not in names:
            continue
        if name != name.rstrip(" .") or not isinstance(value, str) or not re.fullmatch(r"[0-9a-fA-F]{64}", value):
            raise ValueError(f"Invalid review SHA256 entry: {relative}")
        if digest is not None:
            raise ValueError(f"Duplicate review SHA256: {relative}")
        digest = value.lower()
    return digest


def _check_verdict(root: Path, path: Path, expected: str, digest: str | None, checks: dict) -> None:
    relative = path.relative_to(root)
    raw = path.read_bytes()
    if digest is not None and hashlib.sha256(raw).hexdigest() != digest:
        raise ValueError(f"SHA256 mismatch: {relative}")
    text = raw.decode("utf-8-sig")
    del raw
    opening = next(
        (line.strip() for line in text.splitlines() if line.strip() and not line.lstrip().startswith("#")), "",
    )
    if not re.match(rf"(?:\*\*)?{expected}(?=\s|[。.,，:：!*]|$)", opening):
        raise ValueError(f"Opening verdict must be {expected}: {relative}")
    checks[relative.as_posix()] = "sha256_and_verdict" if digest is not None else "verdict_only"


def _check_reader_copy(path: Path, expected: str) -> None:
    """Read just the caller's file, once, bounded by the size at open."""
    if not path.is_file():
        raise ValueError("Expected a regular file for the review.md copy")
    digest = hashlib.sha256()
    with path.open("rb") as source:
        remaining = os.fstat(source.fileno()).st_size
        while remaining:
            block = source.read(min(remaining, 8192))
            if not block:
                raise ValueError("review.md copy changed while reading")
            digest.update(block)
            remaining -= len(block)
        if source.read(1) or digest.hexdigest() != expected:
            raise ValueError("SHA256 mismatch: review.md copy")


def _has_entry(path: Path) -> bool:
    """A dangling link is present, and must not be treated as a missing receipt."""
    try:
        path.lstat()
    except FileNotFoundError:
        return False
    return True


def verify_round(round_dir: Path, *, reader_copy: Path | None = None) -> dict[str, Any]:
    """Recheck a saved review package and its optional correction."""
    root = round_dir.resolve()
    review_checks = {}
    reader = JSONReader()

    def confined(base, relative):
        if not isinstance(relative, str) or not relative.strip():
            raise ValueError("Missing round-relative path")
        path = Path(relative)
        if path.anchor or ".." in path.parts:
            raise ValueError(f"Path must stay within the round: {relative}")
        # These entries must exist. Fail on resolution errors before opening them.
        resolved = (base / path).resolve(strict=True)
        if not resolved.is_relative_to(root):
            raise ValueError(f"Path must stay within the round: {relative}")
        return resolved

    def read_json(path):
        try:
            data = reader.loads(path.read_bytes(), diagnostic_keys=frozenset())
        except ValueError as exc:
            raise ValueError(f"{path.relative_to(root)}: {exc}") from exc
        if not isinstance(data, dict):
            raise ValueError(f"Expected a JSON object: {path.name}")
        return data

    def check_receipts(directory, draft, computed):
        names = (f"{draft}-gate.json", f"gate-{draft}.json")
        found = False
        for name in names:
            # Resolving the required entry already checks existence. Probe only
            # the optional second name or a failed resolution for a dangling link.
            if found and not _has_entry(directory / name):
                continue
            try:
                receipt = confined(directory, name)
            except FileNotFoundError:
                if found or _has_entry(directory / name):
                    raise
                continue
            saved = read_json(receipt)
            if type(saved.get("linked_evidence")) is not int or saved != computed:
                raise ValueError(f"Gate receipt mismatch or conflict: {receipt.relative_to(root)}")
            found = True
        if not found:
            raise ValueError(f"Missing gate receipt: {directory.relative_to(root)} / {draft}")

    def check_version(directory, hashes):
        if not isinstance(hashes, dict):
            raise ValueError(f"Missing SHA256 map: {directory.relative_to(root)}")
        source = confined(directory, "evidence.json")
        files = {"evidence": source}
        evidence, digest = _evidence_index(source, expected=str(hashes.get("evidence", "")).lower(), root=root)
        checked = set()
        for draft in ("baseline", "revised"):
            # Decode once per version. Still check for a replaced file between drafts.
            if draft == "revised" and hashlib.sha256(source.read_bytes()).hexdigest() != digest:
                raise ValueError(f"SHA256 mismatch: {source.relative_to(root)}")
            files[draft] = confined(directory, f"{draft}.md")
            computed = _gate(evidence, digest, files[draft].read_bytes(), checked)
            if computed["draft_sha256"] != str(hashes.get(draft, "")).lower():
                raise ValueError(f"SHA256 mismatch: {files[draft].relative_to(root)}")
            if computed["status"] != "structural_pass":
                raise ValueError(f"Recomputed gate failed: {files[draft].relative_to(root)}")
            if draft == "baseline":
                # Their IDs suffice after a pass. Keep the cards unique to the next draft.
                for key in checked:
                    del evidence[key]
            check_receipts(directory, draft, computed)
        return files

    try:
        run = read_json(confined(root, "run.json"))
        if run.get("stage") != "validated":
            raise ValueError("Round stage must be validated")
        additional = run.get("additional", {})
        if not isinstance(additional, dict):
            raise ValueError("Expected an additional SHA256 map")
        review = confined(root, run.get("independent_review"))
        digest = _review_digest(review.relative_to(root), run["independent_review"], additional, legacy_role=True)
        _check_verdict(root, review, "PASS", digest, review_checks)
        hashes = run.get("sha256")
        correction = run.get("correction")
        if correction is not None or review.parent != root:
            if not isinstance(correction, dict) or correction.get("status") != "passed" or review.parent == root:
                raise ValueError("A correction requires passed status and a PASS review in its subdirectory")
            for key in ("directory", "path"):
                if key in correction and confined(root, correction[key]) != review.parent:
                    raise ValueError(f"Correction {key} disagrees with the independent review directory")
            original = correction.get("initial_review", "independent-review.md")
            initial_review = confined(root, original)
            if initial_review.parent != root:
                raise ValueError("Original REWORK review must be in the round root")
            initial_digest = _review_digest(initial_review.relative_to(root), original, additional)
        # The manifest identifies the archived role, never the file to open.
        if reader_copy is not None:
            name = Path("review.md")
            if (name in (review.relative_to(root), Path(run["independent_review"]))
                    or (correction is not None and name in (initial_review.relative_to(root), Path(original)))):
                raise ValueError("review.md is already used as a verdict")
            reader_digest = _review_digest(name, "review.md", additional)
            if "review.md" not in additional or reader_digest is None:
                raise ValueError("Missing reader copy SHA256 in additional: review.md")
            del name
        for field in ("original_fulltext_files", "original_pdf_files_retained", "pdf_originals_archived"):
            if field in run and (type(run[field]) is not int or run[field] != 0):
                raise ValueError(f"Reported original archive count is not zero: {field}")
        # Do not keep unrelated attachment entries alive while decoding the evidence.
        del run, additional, digest
        check_version(root, hashes)
        if correction is not None:
            _check_verdict(root, initial_review, "REWORK", initial_digest, review_checks)
            corrected_hashes = correction.get("sha256")
            corrected_files = check_version(review.parent, corrected_hashes)
            for key, expected in corrected_files.items():
                if key in correction and confined(root, correction[key]) != expected:
                    raise ValueError(f"Correction {key} does not match the reviewed file")
            manifest = review.parent / "sha256.json"
            if _has_entry(manifest):
                recorded = read_json(confined(review.parent, manifest.name))
                for key in corrected_files:
                    if str(recorded.get(key, "")).lower() != str(corrected_hashes[key]).lower():
                        raise ValueError(f"Correction SHA256 manifest disagrees with run.json: {key}")
        pdfs = [path.relative_to(root).as_posix() for path in root.rglob("*")
                if path.suffix.lower() == ".pdf" and (path.is_file() or path.is_symlink())]
        if pdfs:
            raise ValueError("PDF files are present: " + ", ".join(sorted(pdfs)))
        if reader_copy is not None:
            _check_reader_copy(reader_copy, reader_digest)
    except (OSError, ValueError, KeyError, TypeError, RuntimeError) as exc:
        return {"status": "fail", "issues": [str(exc)]}
    return {"status": "verified", "independent_review": review.relative_to(root).as_posix(),
            "review_checks": review_checks,
            "reader_copy": "not_checked" if reader_copy is None else "sha256_matched", "issues": []}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    gate_command = commands.add_parser("gate", help="Check evidence links in a draft")
    map_command = commands.add_parser("review-map", help="Locate every use of a card and group checks by source")
    pair_command = commands.add_parser("review-pair", help="Map two drafts using one evidence file")
    pair_command.add_argument("--baseline", type=Path, required=True)
    pair_command.add_argument("--locator-separator", help="Split locators only on this literal text for shared checks")
    for command in (map_command, pair_command):
        command.add_argument("--columns", action="store_true",
                             help="List 1-based Unicode columns of each E identifier instead of line counts")
    for command in (gate_command, map_command, pair_command):
        command.add_argument("--evidence", type=Path, required=True)
        command.add_argument("--draft", type=Path, required=True)
    verify_command = commands.add_parser("verify-round", help="Recheck a saved evidence audit package")
    verify_command.add_argument("--round-dir", type=Path, required=True)
    verify_command.add_argument("--reader-copy", type=Path, metavar="FILE",
                                help="Compare these exact bytes with the archived additional['review.md'] SHA256")
    args = parser.parse_args(argv)
    try:
        if args.command == "gate":
            result = gate(args.evidence, args.draft)
        elif args.command == "review-map":
            result = review_map(args.evidence, args.draft, columns=args.columns)
        elif args.command == "review-pair":
            result = review_pair(args.evidence, args.baseline, args.draft, columns=args.columns,
                                 locator_separator=args.locator_separator)
        else:
            result = verify_round(args.round_dir, reader_copy=args.reader_copy)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        result = {"status": "fail", "issues": [str(exc)]}
    if args.command in ("review-map", "review-pair"):
        compact = args.columns or args.command == "review-pair"
        layout = {"separators": (",", ":")} if compact else {"indent": 1}
        try:
            print(json.dumps(result, ensure_ascii=False, **layout))
        except UnicodeEncodeError:
            print(json.dumps(result, **layout))
    else:
        print(json.dumps(result, indent=2))
    return 2 if result["status"] == "fail" else 0


if __name__ == "__main__":
    raise SystemExit(main())
