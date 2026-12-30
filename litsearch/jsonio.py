"""Bounded file reads and strict JSON decoding at untrusted file and registry boundaries."""
from __future__ import annotations

import json
import math
import os
import re
import stat
from pathlib import Path
from typing import Any

MAX_INPUT_JSON_BYTES = 200 * 1024 * 1024
_MAX_DEPTH = 128
_SURROGATE = re.compile(r"[\ud800-\udfff]")


def _redirected(path: Path) -> bool:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 1024))


def read_bounded(path: Path, limit: int, too_large: str, *,
                 changed: str = "JSON input size changed while reading",
                 limit_error: type[ValueError] = ValueError) -> bytes:
    """Use the opened file's size for allocation and the caller's limit for admission."""
    with path.open("rb") as source:
        size = os.fstat(source.fileno()).st_size
        if size > limit:
            raise limit_error(too_large)
        raw = source.read(size + 1)
    if len(raw) != size:
        raise ValueError(changed)
    return raw


class _DuplicateKey(ValueError):
    """Defer the diagnostic until the caller's permitted field names are known."""

    def __init__(self, key: str):
        self.key = key
        super().__init__("JSON 包含重复字段 (duplicate JSON key)")


def _unique_object(pairs: list[tuple[str, Any]]) -> dict:
    result = dict(pairs)
    if len(result) != len(pairs):
        seen = set()
        for key, _ in pairs:
            if key in seen:
                raise _DuplicateKey(key)
            seen.add(key)
    return result


def _finite(token: str) -> float:
    number = float(token)
    if not math.isfinite(number):
        raise ValueError("JSON 包含非有限数字")
    return number


def _check_surrogates(value: str) -> None:
    # Do not allocate a second, encoded copy of a large string.
    if _SURROGATE.search(value):
        raise ValueError("invalid JSON input")


def _validate_tree(value: Any, check_text: bool, depth: int = 0) -> None:
    """Limit nesting and reject strings that cannot be serialized to UTF-8."""
    if type(value) is dict:
        if check_text:
            for key in value:
                if not key.isascii():
                    _check_surrogates(key)
        children = value.values()
    elif type(value) is list:
        children = value
    else:
        if check_text and type(value) is str and not value.isascii():
            _check_surrogates(value)
        return
    if depth >= _MAX_DEPTH:
        raise ValueError(f"JSON nesting exceeds {_MAX_DEPTH} levels")
    for child in children:
        # The decoder and _unique_object produce only built-in types.
        kind = type(child)
        if kind is list or kind is dict:
            # Even an empty container counts at the nesting boundary.
            if child or depth + 1 == _MAX_DEPTH:
                _validate_tree(child, check_text, depth + 1)
        elif check_text and kind is str and not child.isascii():
            _check_surrogates(child)


class JSONReader:
    """Reuse the strict decoder for one operation. Give each worker its own reader."""

    __slots__ = ("_decoder",)

    def __init__(self) -> None:
        self._decoder = json.JSONDecoder(object_pairs_hook=_unique_object, parse_constant=_finite, parse_float=_finite)

    def loads(self, source: bytes | str, *, diagnostic_keys: frozenset[str] | None = None) -> Any:
        try:
            text = source.decode("utf-8-sig") if isinstance(source, bytes) else source
            value = self._decoder.decode(text)
            # UTF-8 decoding excludes literal surrogates, direct str input does not.
            check_text = ((isinstance(source, str) and not text.isascii())
                          or bool(re.search(r"\\u[dD][89a-fA-F]", text)))
            if check_text or text.count("{") + text.count("[") > _MAX_DEPTH:
                _validate_tree(value, check_text)
            return value
        except _DuplicateKey as exc:
            key = exc.key
            name = f" {key[:80]!r}" if diagnostic_keys is None or key in diagnostic_keys else ""
            raise ValueError(f"JSON 包含重复字段{name} (duplicate JSON key)") from None
        except (UnicodeError, json.JSONDecodeError, RecursionError) as exc:
            raise ValueError("invalid JSON input") from exc


def loads(source: bytes | str, *, diagnostic_keys: frozenset[str] | None = None) -> Any:
    return JSONReader().loads(source, diagnostic_keys=diagnostic_keys)
