"""Bounded numeric citation syntax shared by plain-text and Word readers.

Recognising a display does not establish that it is a citation or identify
the source. Callers still need a bibliography, DOI map or field metadata.
"""
from __future__ import annotations

import re

_SPACE = r"[^\S\r\n]*"
_DASH = r"[-–—]"
_GROUP = r"\[(?=[,，–—\- \t\u00a0\u202f\u3000]*\d)[\d,，–—\- \t\u00a0\u202f\u3000]+\]"
# Preserve the whole span, including separators, when replacing a Word
# citation. Never join runs across a field/paragraph boundary (a newline).
NUMERIC_GROUPS = re.compile(rf"{_GROUP}(?:{_SPACE}(?:[,，]|{_DASH}){_SPACE}{_GROUP})*")
BRACKETS = re.compile(rf"{NUMERIC_GROUPS.pattern}|\[[^\[\]\r\n]+\]")
_PART = re.compile(rf"\s*(\d{{1,9}})(?:\s*{_DASH}\s*(\d{{1,9}}))?\s*")
_NEXT = re.compile(rf"(?<=\]){_SPACE}[,，]{_SPACE}(?=\[)")
_PAIR = re.compile(rf"\[\s*(\d{{1,9}})\s*\]{_SPACE}{_DASH}{_SPACE}\[\s*(\d{{1,9}})\s*\]")
REFERENCE_LABEL = re.compile(rf"\[{_SPACE}(\d{{1,9}}){_SPACE}\]")
_MAX_SPAN = 500
_MAX_ITEMS = 4096


def numeric_refs(text: str) -> list[str]:
    """Parse a single bracket. Reject malformed groups before using any IDs."""
    if not re.fullmatch(_GROUP, text):
        return []
    numbers: list[str] = []
    for part in re.split(r"[,，]", text[1:-1]):
        match = _PART.fullmatch(part)
        if not match:
            raise ValueError("Invalid numeric citation syntax")
        first = int(match[1])
        last = int(match[2] or match[1])
        if not 0 < first <= last <= first + _MAX_SPAN or len(numbers) + last - first + 1 > _MAX_ITEMS:
            raise ValueError("Invalid or oversized citation range")
        numbers.extend(map(str, range(first, last + 1)))
    if len(numbers) != len(set(numbers)):
        raise ValueError("Duplicate reference numbers in citation")
    return numbers


def rendered_numbers(text: str) -> list[str]:
    """Read one displayed cluster, including IEEE's separate bracket pairs."""
    text = text.strip()
    if not NUMERIC_GROUPS.fullmatch(text):
        return []
    numbers: list[str] = []
    for group in _NEXT.split(text):
        if pair := _PAIR.fullmatch(group):
            group = f"[{pair[1]}–{pair[2]}]"
        elif "]" in group[:-1]:
            raise ValueError("Separate range endpoints must each contain one reference")
        numbers.extend(numeric_refs(group))
        if len(numbers) > _MAX_ITEMS:
            raise ValueError("Oversized citation cluster")
    if len(numbers) != len(set(numbers)):
        raise ValueError("Duplicate reference numbers in citation")
    return numbers
