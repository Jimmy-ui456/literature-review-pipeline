"""Opt-in migration checks. Only counts and fixed labels may leave this module."""
from __future__ import annotations

import hashlib
import re
import unicodedata
from dataclasses import dataclass, field
from typing import Iterator

KEYWORD_GROUPING = "书目关键词（分隔待查）"


def _plain(value: str) -> str:
    return " ".join(unicodedata.normalize("NFC", value).split())


@dataclass(frozen=True, slots=True)
class _Value:
    size: int = 0
    digest: bytes = field(default=b"", repr=False)
    issue: str = ""
    split_hint: bytes = field(default=b"", repr=False, compare=False)

    def describe(self, unit: str) -> str:
        return self.issue or (f"{self.size:,} {unit}" if self.size else "未见")


def _abstract(fields: dict) -> _Value:
    if "abstract" in fields.get("_xml_checks", ()):
        return _Value(issue="无法完整读取")
    found = _Value()
    for tag in ("AB", "N2"):
        for text in fields.get(tag, ()):
            if not (value := _plain(text)):
                continue
            current = _Value(len(value), hashlib.sha256(value.encode("utf-8")).digest())
            if found.size and found != current:
                return _Value(issue="有多份不同摘要")
            found = current
    return found


def _digest(values: set[bytes]) -> bytes:
    return hashlib.sha256(b"".join(sorted(values))).digest()


def _split_hint(value: str) -> bytes:
    """A comma can also be a chemical locant or part of a controlled term.
    This alternative split can explain a discrepancy, never clear one.
    """
    if not re.search(r"[,，;；]", value):
        return b""
    parts = set()
    for entry in re.finditer(r"[^,，;；]+", value):
        if word := entry[0].strip():
            parts.add(hashlib.sha256(word.encode("utf-8")).digest())
            if len(parts) > 4096:
                return b""
    return _digest(parts) if len(parts) > 1 else b""


def _keywords(fields: dict, *, xml: bool) -> _Value:
    if fields.get("_unreadable_keyword"):
        return _Value(issue="无法完整读取")
    # XML has an explicit element per term. Text exports commonly pack
    # multiple tags into one field. Commas can be part of a single heading.
    values = set()
    single = ""
    for text in fields.get("KW", ()):
        parts = (text,) if xml else (m[0] for m in re.finditer(r"[^;；]+", text))
        for part in parts:
            if value := _plain(part):
                single = value
                values.add(hashlib.sha256(value.encode("utf-8")).digest())
                if len(values) > 4096:
                    return _Value(issue="关键词过多，需手动核对")
    if not values:
        return _Value()
    return _Value(len(values), _digest(values), split_hint=_split_hint(single) if len(values) == 1 else b"")


class SearchFields:
    """Index by file position including skipped rows, never by a title or a label."""

    def __init__(self):
        self._rows: dict[int, tuple[_Value, _Value]] = {}

    def observe(self, position: int, fields: dict, *, xml: bool) -> None:
        self._rows[position] = (_abstract(fields), _keywords(fields, xml=xml))

    def __getitem__(self, position: int) -> tuple[_Value, _Value]:
        return self._rows[position]


def _status(old: _Value, new: _Value) -> str:
    if old.issue or new.issue:
        return "uncertain"
    if old == new:
        return "same" if old.size else "empty_both"
    if not new.size:
        return "only_original"
    if not old.size:
        return "only_returned"
    if old.split_hint == new.digest or new.split_hint == old.digest:
        return "grouping"
    return "changed"


class SearchFieldAudit:
    """Compare only pairs that have passed the independent identifier check."""

    def __init__(self):
        self.original = SearchFields()
        self.returned = SearchFields()
        self.summary = {"compared_pairs": 0, "changed_pairs": 0}
        for key in ("abstract", "keywords"):
            self.summary[key] = dict.fromkeys(
                ("same", "empty_both", "only_original", "only_returned", "changed", "uncertain"), 0)
        self.summary["keywords"]["grouping"] = 0

    def differences(self, first: int, second: int) -> Iterator[tuple[str, str, str]]:
        self.summary["compared_pairs"] += 1
        changed = False
        before, after = self.original[first], self.returned[second]
        for i, (key, label, unit) in enumerate((("abstract", "摘要", "字"), ("keywords", "书目关键词", "项"))):
            old, new = before[i], after[i]
            state = _status(old, new)
            self.summary[key][state] += 1
            if state in {"same", "empty_both"}:
                continue
            changed = True
            if state == "grouping":
                label = KEYWORD_GROUPING
            prefix = "内容有变，" if state == "changed" else ""
            yield label, old.describe(unit), prefix + new.describe(unit)
        if changed:
            self.summary["changed_pairs"] += 1
