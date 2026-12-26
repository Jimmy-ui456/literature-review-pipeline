"""Bounded file reads and strict JSON decoding at untrusted file and registry boundaries."""
from __future__ import annotations

import json
import math
import os
import re
from pathlib import Path
from typing import Any

MAX_INPUT_JSON_BYTES = 200 * 1024 * 1024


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


def _unique_object(pairs: list[tuple[str, Any]]) -> dict:
    result = dict(pairs)
    if len(result) != len(pairs):
        seen = set()
        for key, _ in pairs:
            if key in seen:
                raise ValueError(f"JSON 包含重复字段 {key[:80]!r} (duplicate JSON key)")
            seen.add(key)
    return result


def _finite(token: str) -> float:
    number = float(token)
    if not math.isfinite(number):
        raise ValueError("JSON 包含非有限数字")
    return number


def _validate_tree(value: Any, check_text: bool, depth: int = 0) -> None:
    """Limit nesting and reject strings that cannot be serialized to UTF-8."""
    if isinstance(value, dict):
        if check_text:
            for key in value:
                key.encode("utf-8")
        children = value.values()
    elif isinstance(value, list):
        children = value
    else:
        if check_text and isinstance(value, str):
            value.encode("utf-8")
        return
    if depth >= 128:
        raise ValueError("JSON nesting exceeds 128 levels")
    for child in children:
        if check_text or isinstance(child, (list, dict)):
            _validate_tree(child, check_text, depth + 1)


def loads(source: bytes | str) -> Any:
    try:
        text = source.decode("utf-8-sig") if isinstance(source, bytes) else source
        value = json.loads(text, object_pairs_hook=_unique_object, parse_constant=_finite, parse_float=_finite)
        check_text = bool(re.search(r"\\u[dD][89a-fA-F]", text))
        if check_text or text.count("{") + text.count("[") > 128:
            _validate_tree(value, check_text)
        return value
    except (UnicodeError, json.JSONDecodeError, RecursionError) as exc:
        raise ValueError("invalid JSON input") from exc
