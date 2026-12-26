"""Versioned research protocols: vocabulary is data, never a global mutable switch."""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import asdict, dataclass
from functools import cached_property
from pathlib import Path
from typing import Any, Iterable

from .jsonio import loads


def europepmc_query(terms: Iterable[str]) -> str:
    return "(" + " OR ".join(f'TITLE_ABS:"{term}"' for term in dict.fromkeys(terms)) + ")"


def validate_aliases(values: Any) -> list[str]:
    """Literal queries shared by the keyword-only and expansion modes."""
    if not isinstance(values, list) or len(values) > 100:
        raise ValueError("aliases must be an array of at most 100 phrases")
    result = []
    for value in values:
        if (not isinstance(value, str) or not value.strip() or len(value) > 120
                or re.search(r'["\\\[\]{}:()*?~^\x00-\x1f\x7f]', value)
                or value.strip().upper() in {"AND", "OR", "NOT"}):
            raise ValueError("alias must be a literal phrase without query syntax")
        value = value.strip().casefold()
        if value not in result:
            result.append(value)
    return result


@dataclass(frozen=True)
class Topic:
    id: str
    name: str
    question: str
    products: tuple[str, ...]
    pathway_terms: tuple[str, ...]
    hosts: tuple[str, ...]
    interventions: tuple[str, ...]
    exclusions: tuple[str, ...]
    schema_version: int = 1

    def __post_init__(self) -> None:
        # A cached protocol fingerprint must never outlive a mutable word list.
        for name in ("products", "pathway_terms", "hosts", "interventions", "exclusions"):
            object.__setattr__(self, name, tuple(getattr(self, name)))

    def to_dict(self) -> dict:
        return asdict(self)

    @cached_property
    def fingerprint(self) -> str:
        return hashlib.sha256(json.dumps(self.to_dict(), sort_keys=True, ensure_ascii=False).encode()).hexdigest()

    def query(self, source: str) -> str:
        # Retrieve broadly; title/abstract screening comes later. Do not AND hosts:
        # doing so silently loses papers whose organism is only in the full text.
        terms = (*self.products, *self.pathway_terms)
        if source == "pubmed":
            return "(" + " OR ".join(f'"{term}"[Title/Abstract]' for term in dict.fromkeys(terms)) + ")"
        if source == "europepmc":
            return europepmc_query(terms)
        return " OR ".join(f'"{term}"' for term in self.products)


class KeywordTopic(Topic):
    """A reproducible search-only protocol with no host or engineering assumptions."""

    def to_dict(self) -> dict:
        return {"schema_version": self.schema_version, "domain": "keywords", "terms": list(self.products)}


def keyword_topic(values: list[str]) -> KeywordTopic:
    terms = tuple(validate_aliases(values))
    if not terms:
        raise ValueError("独立检索至少需要一个关键词")
    name = terms[0] if len(terms) == 1 else f"{terms[0]} 等 {len(terms)} 个关键词"
    return KeywordTopic(id="keywords", name=name, question="题名或摘要是否包含指定关键词？",
                        products=terms, pathway_terms=(), hosts=(), interventions=(), exclusions=())


def _topic_path(path_or_name: str, invalid_name: str) -> Path:
    path = Path(path_or_name)
    if not path.is_file():
        if not re.fullmatch(r"[a-z][a-z0-9_-]{0,63}", path_or_name):
            raise ValueError(invalid_name)
        path = Path(__file__).with_name("profiles") / f"{path_or_name}.json"
    return path


def load_topic(path_or_name: str = "pantothenate") -> Topic:
    path = _topic_path(path_or_name, "课题配置文件不存在")
    return _parse_topic(loads(path.read_text(encoding="utf-8-sig")))


def _parse_topic(data: dict) -> Topic:
    if isinstance(data, dict) and data.get("domain") == "keywords":
        if (set(data) != {"schema_version", "domain", "terms"} or type(data["schema_version"]) is not int
                or data["schema_version"] != 1):
            raise ValueError("无效的独立关键词配置")
        return keyword_topic(data["terms"])
    allowed = set(Topic.__dataclass_fields__)
    if not isinstance(data, dict) or set(data) != allowed:
        raise ValueError(f"课题配置必须且只能包含：{', '.join(sorted(allowed))}")
    if type(data["schema_version"]) is not int or data["schema_version"] != 1:
        raise ValueError("不支持的课题 schema_version")
    for key in ("id", "name", "question"):
        if not isinstance(data[key], str) or not data[key].strip():
            raise ValueError(f"topic.{key} 必须是非空文本")
    if not re.fullmatch(r"[a-z][a-z0-9_-]{0,63}", data["id"]):
        raise ValueError("topic.id 只能使用小写字母、数字、下划线或连字符")
    for key in ("products", "pathway_terms", "hosts", "interventions", "exclusions"):
        values = data[key]
        if not isinstance(values, list) or len(values) > 100:
            raise ValueError(f"topic.{key} 必须是最多100项的文本数组")
        if key in {"products", "hosts", "interventions"} and not values:
            raise ValueError(f"topic.{key} 不能为空")
        for term in values:
            if not isinstance(term, str) or not term.strip() or len(term) > 120:
                raise ValueError(f"topic.{key} 包含空值或无效术语")
            if re.search(r'["\\\r\n\[\]{}:]', term):
                raise ValueError("术语不能包含检索语法；每项仅填写一个词或短语")
        data[key] = tuple(dict.fromkeys(term.strip().casefold() for term in values))
    return Topic(**data)
