"""Locate prose or figure and table captions in a local JATS body. Reading aids only."""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from collections.abc import Collection, Iterable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from xml.etree.ElementTree import Element

from .access_checks import (
    _NOTICE_RELATIONS, READING_TYPES, _article_ids, _excluded, _text, iter_reading_paragraphs,
)
from .core import norm_doi, title_key, title_notice
from .jats_tables import MAX_JATS_BYTES, _article
from .jsonio import _redirected, read_bounded
from .models import Record


_CONTAINERS = frozenset({"body", "sec", "list", "list-item", "disp-quote", "boxed-text", "statement"})
_NON_PROSE = frozenset({
    "article", "floats-group", "ref", "table-wrap-foot", "tbody", "td", "tfoot", "th", "thead", "tr",
    "title", "label",
})
_FORMATTING = frozenset({"bold", "italic", "underline", "overline", "monospace", "sc", "roman",
                         "sans-serif", "styled-content", "named-content", "ext-link", "uri"})
_MARKERS = {"xref": "引用", "sup": "上标", "sub": "下标", "inline-formula": "公式", "disp-formula": "公式",
            "tex-math": "公式", "{http://www.w3.org/1998/Math/MathML}math": "公式", "inline-graphic": "图片"}
_SPACE = re.compile(r"\s+")
_REFERENCE_MARKERS = frozenset({"xref", "sub", "sup"})
_PREVIEW_SIZE = 560
_MAX_REFERENCES = 64
_MAX_RID = 1024


def _segments(chunks: Iterable[str | Element]) -> Iterator[str | Element]:
    """Join transparent formatting, but keep semantic markup as a search boundary."""
    words = []
    for item in chunks:
        if isinstance(item, str):
            words.append(item)
        else:
            if words:
                yield _SPACE.sub(" ", "".join(words))
                words.clear()
            yield item
    if words:
        yield _SPACE.sub(" ", "".join(words))


def _has_content(items: Iterable[str | Element]) -> bool:
    """A marker counts as content even if it has no visible text."""
    for item in items:
        if not isinstance(item, str) or not item.isspace():
            return True
    return False


@dataclass(frozen=True)
class JatsPassage:
    """The XML path and the remote reader count different kinds of siblings."""

    xml_path: str
    source_anchor: str
    node: Element
    part: int
    segments: tuple[str | Element, ...]

    @property
    def id(self) -> str | None:
        return self.node.get("id")

    @property
    def text(self) -> str:
        """Only for alignment to legacy reading.txt. Never search flattened markers."""
        raw = "".join(x if isinstance(x, str) else "".join(x.itertext()) for x in self.segments)
        return " ".join(raw.split())


@dataclass
class _Paragraph:
    xml_path: str
    source_anchor: str
    node: Element
    requested: bool = True
    chunks: list[str | Element] = field(default_factory=list)
    part: int = 0

    def add(self, text: str | None) -> None:
        if text:
            self.chunks.append(text)

    def finish_run(self, tables: _TablePage | None) -> Iterator[JatsPassage]:
        if not self.requested:
            self.chunks.clear()
            return
        selected = tables is None or tables.keep(self.chunks)
        segments = tuple(_segments(self.chunks)) if selected else ()
        # Within a requested paragraph, runs without table mentions still count towards part numbers.
        nonempty = _has_content(segments or self.chunks)
        self.chunks.clear()
        if nonempty:
            self.part += 1
        if selected and nonempty:
            yield JatsPassage(self.xml_path, self.source_anchor, self.node, self.part, segments)


def _children(element: Element, path: str, source: str) -> Iterator[tuple[Element, str, str]]:
    counts: dict[str, int] = {}
    for index, child in enumerate(element, 1):
        tag = child.tag
        if tag not in _CONTAINERS and tag != "p" and tag not in _FORMATTING:
            yield child, "", ""
            continue
        counts[tag] = counts.get(tag, 0) + 1
        yield child, f"{path}/{tag}[{counts[tag]}]", f"{source}/{tag}[{index}]"


@dataclass
class _Frame:
    children: Iterator[tuple[Element, str, str]]
    paragraph: _Paragraph | None = None
    tail: str | None = None
    closes_paragraph: bool = False


def iter_jats_passages(body: Element, *, table_mentions: bool = False,
                       positions: Collection[str] | None = None, local_paths: bool = False) -> Iterator[JatsPassage]:
    """Yield nonempty prose in document order from an unnamespaced JATS body.

    XML paths count siblings of the same tag. The remote reader's anchor
    counts all elements. Lists, quotations, statements and boxes can contain further
    paragraphs. Block children interrupt their containing paragraph, whose
    preceding and following runs have the same anchor and distinct part values.
    Titles, captions, tables and note bodies belong to separate reading paths.
    Inline text is whitespace-normalized. The XML path resolves to the original element.
    The optional table filter selects explicit markers without resolving their targets.
    Optional positions select whole paragraphs by source anchor or, with local_paths,
    by XML path. A single string is one exact position.
    """
    return _passages(body, _TablePage() if table_mentions else None, positions, local_paths)


def _passages(body: Element, tables: _TablePage | None, positions: Collection[str] | None = None,
              local_paths: bool = False) -> Iterator[JatsPassage]:
    if body.tag != "body":
        raise ValueError("Expected a JATS body element")
    if isinstance(positions, str):
        positions = (positions,)
    stack = [_Frame(_children(body, "body", "body"))]
    while stack:
        frame = stack[-1]
        paragraph = frame.paragraph
        child = next(frame.children, None)
        if child is None:
            if frame.closes_paragraph and paragraph is not None:
                yield from paragraph.finish_run(tables)
            stack.pop()
            if stack and (parent := stack[-1].paragraph) is not None:
                parent.add(frame.tail)
            continue

        element, path, source = child
        tag = element.tag
        if not isinstance(tag, str):
            if paragraph is not None:
                paragraph.add(element.tail)
            continue
        excluded = tag in _NON_PROSE or _excluded(element)
        if excluded or tag in _CONTAINERS or tag == "p":
            if paragraph is not None:
                yield from paragraph.finish_run(tables)
            if excluded:
                if paragraph is not None:
                    paragraph.add(element.tail)
            elif tag == "p":
                # A skipped paragraph can contain a requested one. Keep walking its children.
                requested = positions is None or (path if local_paths else source) in positions
                scoped = _Paragraph(path, source, element, requested)
                scoped.add(element.text)
                stack.append(_Frame(_children(element, path, source), scoped, element.tail, True))
            else:
                stack.append(_Frame(_children(element, path, source), tail=element.tail))
        elif paragraph is not None and tag in _FORMATTING:
            paragraph.add(element.text)
            stack.append(_Frame(_children(element, path, source), paragraph, element.tail))
        elif paragraph is not None:
            paragraph.chunks.append(element)
            paragraph.add(element.tail)


def _checked_article(raw: bytes, doi: str) -> Element:
    root = _article(raw, normalize_xhtml=False)
    if (root.get("article-type") not in READING_TYPES | {"methods-article"}
            or len(root.findall("front")) != 1 or len(root.findall("body")) != 1):
        raise ValueError("请提供单篇出版文章的完整 JATS XML")
    meta = root.find("front/article-meta")
    titles = meta.findall("title-group/article-title")
    translated = meta.findall("title-group/trans-title-group/trans-title")
    if (len(titles) != 1 or any(len(_text(t)) > 16_384 or title_notice(_text(t)) for t in titles + translated)
            or not title_key(_text(titles[0]))
            or any(_NOTICE_RELATIONS.search(node.get("related-article-type", ""))
                   for node in meta.iter("related-article"))):
        raise ValueError("题名不完整或含出版变动提示，请先核对原文")
    _article_ids(meta, Record(title=_text(titles[0]), doi=doi), "", "", 1)
    return root


@dataclass
class _Alignment:
    text: str
    lines: dict[Element, tuple[int, str]]

    def line(self, passage: JatsPassage) -> int | None:
        if passage.node not in self.lines:
            return None
        number, line = self.lines[passage.node]
        text = passage.text
        if not text or text not in line or self.text.find(text) != self.text.rfind(text):
            return None
        return number


def _align(body: Element, reading: bytes) -> _Alignment | None:
    try:
        text = reading.decode("utf-8-sig").replace("\r\n", "\n").removesuffix("\n")
    except UnicodeDecodeError:
        return None
    lines = {}
    pos = 0
    for i, (node, paragraph) in enumerate(iter_reading_paragraphs(body)):
        if i:
            if not text.startswith("\n\n", pos):
                return None
            pos += 2
        if not text.startswith(paragraph, pos):
            return None
        pos += len(paragraph)
        # A nested list and its enclosing paragraph can share one reading line.
        for child in node.iter("p"):
            lines[child] = 2 * i + 1, paragraph
    return _Alignment(text, lines) if pos == len(text) else None


def _marker(element: Element) -> str:
    label = _MARKERS.get(element.tag, "嵌入内容")
    if element.tag in _REFERENCE_MARKERS and not len(element):
        value = " ".join((element.text or "").split())
        if value and len(value) <= 48:
            return f"〔{label} {value}〕"
    return f"〔{label}〕"


def _needles(terms: Iterable[str]) -> dict[str, str]:
    needles = {}
    for term in terms:
        if not isinstance(term, str) or not term.strip() or len(term) > 200:
            raise ValueError("检索词不能为空或超过 200 个字符")
        text = " ".join(term.split())
        needles.setdefault(text.casefold(), text)
    return needles


def _preview_terms(near_text: str | None, context_terms: list[str] | None) -> dict[str, str] | None:
    if context_terms is None:
        return _needles([near_text]) if near_text is not None else None
    if near_text is not None:
        raise ValueError("--context-terms 和 --near-text 不能同时使用")
    if not isinstance(context_terms, list) or not 2 <= len(context_terms) <= 16:
        raise ValueError("--context-terms 需要 2 至 16 个不同的文字片段")
    terms = _needles(context_terms)
    if len(terms) != len(context_terms):
        raise ValueError("--context-terms 合并空白并忽略大小写后有重复项")
    return terms


def _match(passage: JatsPassage, terms: dict[str, str]) -> tuple[list[str], tuple[int, int] | None]:
    found = set()
    first = None
    for i, segment in enumerate(passage.segments):
        if not isinstance(segment, str):
            continue
        folded = segment.casefold()
        for term in terms:
            if (pos := folded.find(term)) >= 0:
                found.add(term)
                if first is None or (i, pos) < first:
                    first = (i, pos)
    return [terms[t] for t in terms if t in found], first


def _marker_refs(item: Element) -> Iterable[Element]:
    """Use the same reference scope for selection and for display."""
    if not len(item):
        return (item,) if item.tag == "xref" else ()
    return item.iter("xref") if item.tag in _REFERENCE_MARKERS else ()


def _has_target(rid: str, wanted: str) -> bool:
    """Match one IDREF without splitting the whole list or folding non-XML whitespace."""
    if rid == wanted:
        return True
    if wanted not in rid:
        return False
    value = rid.replace("\t", " ").replace("\n", " ").replace("\r", " ")
    return f" {wanted} " in f" {value} "


def _table_target(chunks: list[str | Element], wanted: str | None) -> tuple[bool, Element | None]:
    """Keep a table marker unless its targets rule it out. Never resolve table IDs."""
    count = 0
    uncertain = False
    for item in chunks:
        if isinstance(item, str):
            continue
        for ref in _marker_refs(item):
            count += 1
            if ref.get("ref-type") != "table":
                continue
            if wanted is None or count > _MAX_REFERENCES:
                return True, None
            rid = ref.get("rid", "")
            if len(rid) > _MAX_RID or not rid.strip(" \t\r\n"):
                uncertain = True
            elif _has_target(rid, wanted):
                return True, item
    return uncertain, None


@dataclass(slots=True)
class _TablePage:
    """Count eligible runs before formatting. Keep the current hit for its preview."""
    wanted: str | None = None
    offset: int = 0
    limit: int | None = None
    matches: int = 0
    unresolved: int = 0
    marker: Element | None = None

    def keep(self, chunks: list[str | Element]) -> bool:
        selected, self.marker = _table_target(chunks, self.wanted)
        if not selected:
            return False
        self.matches += 1
        if self.wanted is not None and self.marker is None:
            self.unresolved += 1
        return self.limit is None or self.offset < self.matches <= self.offset + self.limit


def _original_offset(text: str, pos: int) -> int:
    if pos and len(text.casefold()) != len(text):
        for i, ch in enumerate(text):
            pos -= len(ch.casefold())
            if pos < 0:
                return i
    return pos


@dataclass(slots=True)
class _ReferenceSpan:
    kind: str
    target: str
    start: int
    stop: int


def _positioned_refs(spans: list[_ReferenceSpan], first: int, end: int, shift: int) -> Iterator[dict]:
    """Convert half-open passage offsets to inclusive, one-based preview columns."""
    for span in spans:
        ref = {"type": span.kind, "target": span.target, "preview_columns": None}
        if first <= span.start and span.stop <= end:
            ref["preview_columns"] = [span.start + shift + 1, span.stop + shift]
        elif span.start < end and span.stop > first:
            ref["clipped"] = True
        yield ref


def _expand_positions(rows: list[dict]) -> None:
    # Expand compact spans only after releasing the XML tree.
    for row in rows:
        if row["references"]:
            row["references"] = list(row["references"])


def _term_columns(passage: JatsPassage, parts: list[str], terms: list[str],
                  first: int, end: int, shift: int) -> list[int | None]:
    """Start column of each first fully visible match in prose, excluding rendered markers."""
    columns: list[int | None] = [None] * len(terms)
    words = [term.casefold() for term in terms]
    cursor = 0
    for segment, rendered in zip(passage.segments, parts, strict=True):
        stop = cursor + len(rendered)
        if stop > first and isinstance(segment, str):
            start = max(first, cursor)
            text = segment[start - cursor:end - cursor]
            folded = text.casefold()
            # A fold can expand one character into several. Map this bounded
            # slice once for all terms, without retaining a map of the paragraph.
            offsets = None
            if len(folded) != len(text):
                offsets = [k for k, char in enumerate(text) for _ in char.casefold()]
            for i, word in enumerate(words):
                if columns[i] is None and (pos := folded.find(word)) >= 0:
                    columns[i] = start + shift + 1 + (pos if offsets is None else offsets[pos])
        if stop >= end:
            break
        cursor = stop
    return columns


def _check_passage_id(passage: JatsPassage) -> None:
    if len(passage.id or "") > 1024:
        raise ValueError("段落标识过长，请查阅原件")


def _details(passage: JatsPassage, match: tuple[int, int] | None, *,
             reference_positions: bool = False, tables: _TablePage | None = None,
             context: list[str] | None = None) -> dict:
    refs = []
    parts = []
    cursor = 0
    start = 0
    first_table = None
    target_end = 0
    last_reference = 0
    count = 0
    _check_passage_id(passage)
    for i, item in enumerate(passage.segments):
        if isinstance(item, str):
            if match and i == match[0]:
                start = cursor + _original_offset(item, match[1])
            parts.append(item)
            cursor += len(item)
            continue
        marker = _marker(item)
        parts.append(marker)
        marker_start = cursor
        cursor += len(marker)
        if tables is not None and item is tables.marker:
            target_end = cursor
        for ref in _marker_refs(item):
            count += 1
            last_reference = cursor
            if tables is not None and first_table is None and ref.get("ref-type") == "table":
                first_table = marker_start
            if len(refs) == _MAX_REFERENCES:
                continue
            kind, target = ref.get("ref-type", ""), ref.get("rid", "")
            if len(kind) <= 64 and len(target) <= _MAX_RID:
                if reference_positions:
                    refs.append(_ReferenceSpan(kind, target, marker_start, cursor))
                else:
                    refs.append({"type": kind, "target": target})
    text = "".join(parts)
    if first_table is not None:
        # Leave context before the first table mention. Include later references
        # when possible and reclaim unused space at the end of the paragraph.
        margin = 80
        end = min(len(text), last_reference + margin)
        left = max(0, min(first_table - margin, end - _PREVIEW_SIZE))
        # Keep the existing context whenever the selected marker already fits.
        if target_end > left + _PREVIEW_SIZE:
            left = min(len(text), target_end + margin) - _PREVIEW_SIZE
    else:
        left = max(0, start - 160)
    right = left + _PREVIEW_SIZE
    window = text[left:right]
    visible = window.strip()
    prefix = "…" if left else ""
    preview = prefix + visible + ("…" if len(text) > right else "")
    complete = len(refs) == count
    result = {"preview": preview, "references": refs, "reference_count": count,
              "references_complete": complete}
    if (reference_positions and refs) or context is not None:
        first = left + len(window) - len(window.lstrip())
        end, shift = first + len(visible), len(prefix) - first
        if reference_positions and refs:
            result["references"] = _positioned_refs(refs, first, end, shift)
        if context is not None:
            result["term_columns"] = _term_columns(passage, parts, context, first, end, shift) if context else []
    return result


def _source(raw: bytes, doi: str, reading: bytes | None) -> tuple[str, Element, _Alignment | None, str]:
    article = _checked_article(raw, doi)
    body = article.find("body")
    aligned = None if reading is None else _align(body, reading)
    status = "not_supplied" if reading is None else "verified" if aligned else "different_text"
    return article.get("article-type"), body, aligned, status


def _input_digest(raw: bytes, reading: bytes | None, offset: int, limit: int) -> str:
    if type(offset) is not int or offset < 0 or type(limit) is not int or not 1 <= limit <= 100:
        raise ValueError("请指定非负起始序号，每次返回 1 至 100 条")
    if len(raw) > MAX_JATS_BYTES or (reading is not None and len(reading) > MAX_JATS_BYTES):
        raise ValueError("输入文件超过 12 MB")
    return hashlib.sha256(raw).hexdigest()


def _check_position(position: str, local: bool, expected: str, checksum: str) -> None:
    if not isinstance(position, str) or len(position) > 4096 or not re.fullmatch(
            r"body/(?:[\w-]+\[[1-9][0-9]{0,5}\]/)*p\[[1-9][0-9]{0,5}\]", position):
        raise ValueError("请单独提供正文段落的 xml_path" if local else "请单独提供远程解析结果中正文段落的 anchor")
    if expected != checksum:
        if local:
            raise ValueError("请提供与本地原件一致的 source_sha256")
        raise ValueError("请提供远程解析结果的 source_sha256，且必须与本地原件一致")


def _location(passage: JatsPassage, aligned: _Alignment | None, found: list[str],
              match: tuple[int, int] | None, *, reference_positions: bool, tables: _TablePage | None = None,
              focus: dict[str, str] | None = None) -> dict:
    # Adjust only the preview of an already selected part. Never filter or renumber it.
    if focus:
        found, match = _match(passage, focus)
    result = {"xml_path": passage.xml_path, "source_anchor": passage.source_anchor,
              "part": passage.part, "id": passage.id, "terms": found,
              "reading_line": aligned.line(passage) if aligned else None,
              **_details(passage, match, reference_positions=reference_positions, tables=tables,
                         context=found if focus and len(focus) > 1 else None)}
    if focus:
        result["focus_matched"] = bool(found)
    if tables is not None and tables.wanted is not None:
        result["rid_status"] = "matched" if tables.marker is not None else "unresolved"
    return result


def _caption_chunks(field: Element) -> Iterator[str | Element]:
    """Keep semantic elements opaque even inside nested font changes."""
    if field.text:
        yield field.text
    for child in field:
        if child.tag in _FORMATTING:
            yield from _caption_chunks(child)
        else:
            yield child
        if child.tail:
            yield child.tail


def _caption_blocks(node: Element, path: str) -> Iterator[JatsPassage]:
    # Some publishers put text directly in the caption. A title, paragraph
    # or list interrupts that text and has its own path for separate matches.
    if (node.tag in ("p", "title") or (node.text or "").strip()
            or any(c.tag in _FORMATTING or (c.tail or "").strip() for c in node)):
        yield JatsPassage(path, "", node, 1, tuple(_segments(_caption_chunks(node))))
    counts: dict[str, int] = {}
    for child in node:
        if child.tag in ("title", "p", "list", "list-item", "disp-quote"):
            counts[child.tag] = counts.get(child.tag, 0) + 1
            yield from _caption_blocks(child, f"{path}/{child.tag}[{counts[child.tag]}]")


def _caption_fields(parent: Element, path: str) -> Iterator[tuple[Element, str, JatsPassage]]:
    # The remote reader stops at the figure or table. Only local paths can
    # identify individual caption fields. Count even excluded sibling sections.
    counts: dict[str, int] = {}
    for obj in parent:
        tag = obj.tag
        if tag not in _CONTAINERS and tag not in ("p", "fig", "table-wrap", "fig-group", "table-wrap-group"):
            continue
        counts[tag] = counts.get(tag, 0) + 1
        here = f"{path}/{tag}[{counts[tag]}]"
        if tag not in ("fig", "table-wrap"):
            if tag in ("fig-group", "table-wrap-group") or not _excluded(obj):
                yield from _caption_fields(obj, here)
            continue
        for i, caption in enumerate(obj.iterfind("caption"), 1):
            for field in _caption_blocks(caption, f"{here}/caption[{i}]"):
                yield obj, here, field


def _caption_label(obj: Element) -> str | None:
    labels = obj.iterfind("label")
    first = next(labels, None)
    if first is None or len(first) or next(labels, None) is not None:
        return None
    text = first.text or ""
    return (text.strip() or None) if len(text) <= 128 else None


def _duplicate_ids(article: Element, identifiers: Iterable[str | None]) -> set[str]:
    # Count just the displayed identifiers, including collisions outside this page.
    counts = {key: 0 for key in identifiers if key}
    if counts:
        for node in article.iter():
            if (key := node.get("id")) in counts:
                counts[key] += 1
    return {key for key, count in counts.items() if count > 1}


def _check_object_id(obj: Element) -> None:
    if len(obj.get("id", "")) > _MAX_RID:
        raise ValueError("图表标识过长，请查阅原件")


def _caption_location(obj: Element, path: str, label: str | None, passage: JatsPassage, found: list[str],
                      match: tuple[int, int] | None, reference_positions: bool) -> dict:
    return {"kind": obj.tag, "object_path": path, "object_id": obj.get("id") or None,
            "label": label, "xml_path": passage.xml_path, "terms": found,
            **_details(passage, match, reference_positions=reference_positions,
                       context=found if reference_positions else None)}


def locate_captions(raw: bytes, doi: str, terms: list[str], *, source_sha256: str = "",
                    offset: int = 0, limit: int = 20, reference_positions: bool = False) -> dict:
    """Find caption titles and paragraphs, without reading graphics or assigning their values."""
    checksum = _input_digest(raw, None, offset, limit)
    if source_sha256 not in ("", checksum):
        raise ValueError("请提供与本地原件一致的 source_sha256")
    if not isinstance(terms, list) or not 1 <= len(terms) <= 16:
        raise ValueError("请提供 1 至 16 个图表说明检索词")
    needles = _needles(terms)
    article = _checked_article(raw, doi)
    article_type = article.get("article-type")
    matches, rows = 0, []
    last_object = label = None
    for obj, path, field in _caption_fields(article.find("body"), "body"):
        found, match = _match(field, needles)
        if not found:
            continue
        matches += 1
        if not offset < matches <= offset + limit:
            continue
        if obj is not last_object:
            _check_object_id(obj)
            label = _caption_label(obj)
            last_object = obj
        rows.append(_caption_location(obj, path, label, field, found, match, reference_positions))
    duplicates = _duplicate_ids(article, (row["object_id"] for row in rows))
    for row in rows:
        if row["object_id"] in duplicates:
            row.update(object_id=None, object_id_ambiguous=True)
    if reference_positions:
        del article, last_object
        _expand_positions(rows)
    return {"status": "pending_review" if matches else "no_matching_captions",
            "science_approval": "none", "visual_check_required": True, "scope": "body_captions",
            "doi": norm_doi(doi), "article_type": article_type,
            "source_sha256": checksum, "source_bytes": len(raw),
            "matches": matches, "offset": offset, "locations": rows, "more": matches > offset + limit}


def _joint_fields(body: Element, captions: bool) -> Iterator[tuple[Element | None, str, JatsPassage]]:
    if captions:
        yield from _caption_fields(body, "body")
    else:
        for passage in iter_jats_passages(body):
            yield None, "", passage


def _count_terms(passage: JatsPassage, counts: dict[str, int]) -> bool:
    """Count a term at most once in this field. Only displayed rows need the first match position."""
    found = set()
    for segment in passage.segments:
        if isinstance(segment, str):
            folded = segment.casefold()
            for term in counts:
                if term in folded:
                    found.add(term)
            if len(found) == len(counts):
                break
    for term in found:
        counts[term] += 1
    return bool(found)


def _joint_page(body: Element, needles: dict[str, str], offset: int, limit: int, *,
                object_ids: set[str] | None = None) -> tuple[dict, list[int]]:
    # Validate the whole displayed page before printing anything. Keep ordinals only,
    # not normalized paragraphs, marker trees or two pages of rendered previews.
    counts = dict.fromkeys(needles, 0)
    matches = 0
    selected = []
    for i, (obj, _, passage) in enumerate(_joint_fields(body, object_ids is not None)):
        if not _count_terms(passage, counts):
            continue
        matches += 1
        if offset < matches <= offset + limit:
            _check_passage_id(passage)
            if obj is not None and object_ids is not None:
                _check_object_id(obj)
                if key := obj.get("id"):
                    object_ids.add(key)
            selected.append(i)
    return {"matches": matches, "more": matches > offset + limit, "term_counts": list(counts.values())}, selected


def _joint_rows(body: Element, needles: dict[str, str], selected: list[int], reference_positions: bool,
                duplicates: set[str] | None = None) -> Iterator[dict]:
    # Revisit only through the last requested item in the same, unchanged tree.
    if not selected:
        return
    indices = iter(selected)
    wanted = next(indices)
    last_object = label = None
    for i, (obj, path, passage) in enumerate(_joint_fields(body, duplicates is not None)):
        if i != wanted:
            continue
        found, match = _match(passage, needles)
        if obj is None:
            row = _location(passage, None, found, match, reference_positions=reference_positions)
        else:
            if obj is not last_object:
                label = _caption_label(obj)
                last_object = obj
            row = _caption_location(obj, path, label, passage, found, match, reference_positions)
            if duplicates and row["object_id"] in duplicates:
                row.update(object_id=None, object_id_ambiguous=True)
        if reference_positions:
            _expand_positions([row])
        yield row
        del row
        wanted = next(indices, None)
        if wanted is None:
            return


def locate_both(raw: bytes, doi: str, terms: list[str], *, source_sha256: str = "",
                offset: int = 0, limit: int = 20,
                reference_positions: bool = False) -> tuple[dict, Iterator[dict], Iterator[dict]]:
    """Return a checked summary and two independent preview streams. Counts follow input term order."""
    checksum = _input_digest(raw, None, offset, limit)
    if source_sha256 not in ("", checksum):
        raise ValueError("请提供与本地原件一致的 source_sha256")
    if limit > 50:
        raise ValueError("合查时正文和说明各返回最多 50 条，请调小 --limit")
    if not isinstance(terms, list) or not 1 <= len(terms) <= 16:
        raise ValueError("请提供 1 至 16 个合查检索词")
    needles = _needles(terms)
    if len(needles) != len(terms):
        raise ValueError("合查检索词合并空白并忽略大小写后有重复项")

    article = _checked_article(raw, doi)
    article_type = article.get("article-type")
    body = article.find("body")
    object_ids: set[str] = set()
    captions, fields = _joint_page(body, needles, offset, limit, object_ids=object_ids)
    duplicates = _duplicate_ids(article, object_ids)
    del article
    prose, parts = _joint_page(body, needles, offset, limit)
    summary = {"status": "pending_review" if prose["matches"] or captions["matches"] else "no_matching_text",
               "science_approval": "none", "visual_check_required": True,
               "doi": norm_doi(doi), "article_type": article_type, "source_sha256": checksum,
               "source_bytes": len(raw), "offset": offset, "prose": prose, "captions": captions}
    return (summary, _joint_rows(body, needles, parts, reference_positions),
            _joint_rows(body, needles, fields, reference_positions, duplicates))


def _write_joint(summary: dict, prose: Iterator[dict], captions: Iterator[dict]) -> None:
    """Encode one bounded preview at a time. No user or article text enters JSON unescaped."""
    encoder = json.JSONEncoder(ensure_ascii=False, separators=(",", ":"))
    write = sys.stdout.write
    write('{"body_search":')
    write(encoder.encode(summary))
    for name, items in (("prose", prose), ("captions", captions)):
        write(',"' + name + '":[')
        separator = ""
        for row in items:
            write(separator)
            # A short preview can still have 64 independently long target strings.
            # Stream large reference payloads instead of joining them into a second copy.
            if sum(len(ref["target"]) for ref in row["references"]) > _MAX_RID:
                for chunk in encoder.iterencode(row):
                    write(chunk)
            else:
                write(encoder.encode(row))
            del row
            separator = ","
        write("]")
    write("}\n")


def locate(raw: bytes, doi: str, terms: list[str], *, reading: bytes | None = None,
           source_anchor: str = "", xml_path: str = "", source_sha256: str = "",
           offset: int = 0, limit: int = 20, reference_positions: bool = False,
           table_mentions: bool = False, near_text: str | None = None, match_rid: str | None = None,
           context_terms: list[str] | None = None) -> dict:
    """Find phrases, table markers or a numbered location. No evidence or approval is produced."""
    checksum = _input_digest(raw, reading, offset, limit)
    if source_anchor and xml_path:
        raise ValueError("远程编号和 XML 路径计数方式不同，请只提供一种")
    position = xml_path or source_anchor
    if near_text is not None and not position:
        raise ValueError("--near-text 只能与正文位置一起使用")
    if context_terms is not None and not position:
        raise ValueError("--context-terms 只能与正文位置一起使用")
    if match_rid is not None and (not table_mentions or not isinstance(match_rid, str)
                                  or not 1 <= len(match_rid) <= _MAX_RID or not match_rid.isprintable()
                                  or " " in match_rid):
        raise ValueError("--match-rid 需与 --table-mentions 一起提供一个无空白的表格标识，最多 1024 个字符")
    if table_mentions:
        if position or terms or source_sha256 != checksum:
            raise ValueError("请单独查找正文中的表格引用，并提供同一原件的 source_sha256")
        selection = "table_rid" if match_rid is not None else "table_mentions"
    elif position:
        if terms:
            raise ValueError("请单独提供正文段落的 xml_path" if xml_path else "请单独提供远程解析结果中正文段落的 anchor")
        _check_position(position, bool(xml_path), source_sha256, checksum)
        selection = "xml_path" if xml_path else "source_anchor"
    else:
        if source_sha256 or not 1 <= len(terms) <= 16:
            raise ValueError("请提供 1 至 16 个检索词，或同时提供远程段落编号和文件校验值")
        selection = "text"
    needles = _needles(terms) if terms else None
    focus = _preview_terms(near_text, context_terms)
    article_type, body, aligned, status = _source(raw, doi, reading)
    matches, rows = 0, []
    if table_mentions:
        tables = _TablePage(match_rid, offset, limit)
        for passage in _passages(body, tables):
            rows.append(_location(passage, aligned, [], None,
                                  reference_positions=reference_positions, tables=tables))
        matches = tables.matches
    else:
        for passage in iter_jats_passages(body, positions=position or None, local_paths=bool(xml_path)):
            found, match = _match(passage, needles) if needles else ([], None)
            if needles and not found:
                continue
            matches += 1
            if offset < matches <= offset + limit:
                rows.append(_location(passage, aligned, found, match, reference_positions=reference_positions,
                                      focus=focus))
    if reference_positions:
        del body, aligned
        _expand_positions(rows)
    result = {"status": "pending_review" if matches else "no_matching_passages",
              "science_approval": "none", "doi": norm_doi(doi), "article_type": article_type,
              "source_bytes": len(raw), "scope": "body_prose",
              "selection": selection,
              "source_sha256": checksum, "reading_status": status,
              "matches": matches, "offset": offset, "locations": rows, "more": matches > offset + limit}
    if match_rid is not None:
        result.update(match_rid=match_rid, rid_matches=matches - tables.unresolved,
                      rid_unresolved=tables.unresolved)
    if context_terms is not None:
        result["context_terms"] = list(focus.values())
    return result


def locate_batch(raw: bytes, doi: str, *, source_sha256: str, reading: bytes | None = None,
                 source_anchors: list[str] | None = None, xml_paths: list[str] | None = None,
                 offset: int = 0, limit: int | None = None, reference_positions: bool = False,
                 near_text: str | None = None, context_terms: list[str] | None = None) -> dict:
    """Replay distinct positions of one numbering system in one traversal, in caller order."""
    if (xml_paths is None) == (source_anchors is None):
        raise ValueError("请只选一种正文位置，不能混用远程编号和 XML 路径")
    local = xml_paths is not None
    positions = xml_paths if local else source_anchors
    if not isinstance(positions, list) or not 2 <= len(positions) <= 16:
        raise ValueError("批量定位需要同一篇文章的 2 至 16 个不同位置")
    if limit is None:
        limit = min(20, 100 // len(positions))
    checksum = _input_digest(raw, reading, offset, limit)
    if limit * len(positions) > 100:
        raise ValueError("各位置的返回条数上限合计不能超过 100，请减少位置数或调小 --limit")
    groups = {}
    for position in positions:
        _check_position(position, local, source_sha256, checksum)
        if position in groups:
            raise ValueError("正文位置重复，请每个位置只提供一次")
        groups[position] = None

    # Validate positions first, but keep result buffers out of the XML parsing peak.
    focus = _preview_terms(near_text, context_terms)
    article_type, body, aligned, status = _source(raw, doi, reading)
    for position in groups:
        groups[position] = {"requested": position, "matches": 0, "locations": []}
    for passage in iter_jats_passages(body, positions=groups, local_paths=local):
        group = groups[passage.xml_path if local else passage.source_anchor]
        group["matches"] += 1
        if offset < group["matches"] <= offset + limit:
            group["locations"].append(_location(passage, aligned, [], None, reference_positions=reference_positions,
                                                focus=focus))
    del body, aligned
    for group in groups.values():
        if reference_positions:
            _expand_positions(group["locations"])
        group["status"] = "pending_review" if group["matches"] else "no_matching_passages"
        group["more"] = group["matches"] > offset + limit
    result = {"science_approval": "none", "doi": norm_doi(doi), "article_type": article_type,
              "source_bytes": len(raw), "scope": "body_prose", "selection": "xml_path" if local else "source_anchor",
              "source_sha256": checksum, "reading_status": status,
              "offset": offset, "limit": limit, "results": list(groups.values())}
    if context_terms is not None:
        result["context_terms"] = list(focus.values())
    return result


def _read(path: Path) -> bytes:
    path = path.absolute()
    if (path.drive.startswith("\\\\") or str(path).startswith("//")
            or any(_redirected(p) for p in (*reversed(path.parents), path)) or not path.is_file()):
        raise ValueError("请直接指定本地原始文件")
    return read_bounded(path, MAX_JATS_BYTES, "输入文件超过 12 MB", changed="读取期间文件大小已改变")


class _SingleSourceValue(argparse.Action):
    """Do not silently discard a source or locator when a command is pasted twice."""

    def __call__(self, parser, namespace, values, option_string=None):
        if getattr(namespace, self.dest) is not None or values == "":
            parser.error(f"请仅提供一个非空的 {option_string}")
        setattr(namespace, self.dest, values)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="在本地 JATS 正文定位待核对的段落。只读，结果需人工复核。")
    parser.add_argument("article", type=Path, help="本地 article.xml 路径")
    parser.add_argument("--doi", required=True, action=_SingleSourceValue, help="待核对文献的 DOI")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--find", action="append", default=[], help="文字片段，可重复，命中任一个即可")
    mode.add_argument("--caption", action="append", help="查图表说明的标题和段落，可重复。读数须回原图表核对")
    mode.add_argument("--both", action="append", help="同时查正文和图表说明，可重复。分开计数和分页")
    mode.add_argument("--table-mentions", action="store_true", help="列出正文中带表格引用标记的片段，需提供原件校验值")
    mode.add_argument("--source-anchor", action=_SingleSourceValue, help="literature-parse-remote 输出的正文段落 anchor")
    mode.add_argument("--xml-path", action=_SingleSourceValue, help="正文段落的 xml_path，同名元素从 1 开始计数")
    mode.add_argument("--batch-source-anchors", nargs="+", action=_SingleSourceValue, metavar="ANCHOR",
                      help="同一原件的 2 至 16 个远程段落编号，按输入顺序返回")
    mode.add_argument("--batch-xml-paths", nargs="+", action=_SingleSourceValue, metavar="PATH",
                      help="同一原件的 2 至 16 个 XML 正文路径，按输入顺序返回")
    parser.add_argument("--source-sha256", action=_SingleSourceValue, help="按编号、路径或表格引用定位时必填，来自同一报告的 source_sha256")
    parser.add_argument("--reading", type=Path, action=_SingleSourceValue, help="可选。核对同一篇文章的 reading.txt 行号")
    parser.add_argument("--match-rid", action=_SingleSourceValue, metavar="ID",
                        help="配合 --table-mentions 只保留涉及指定表格标识或无法判定的片段")
    parser.add_argument("--near-text", action=_SingleSourceValue, metavar="TEXT",
                        help="在指定位置的每个返回片段内预览首处匹配。未找到时保留原预览，输出紧凑 JSON")
    parser.add_argument("--context-terms", action=_SingleSourceValue, nargs="+", metavar="TEXT",
                        help="在指定段落核对 2 至 16 个不同的文字片段，列出命中词及其预览列号")
    parser.add_argument("--preview-columns", action="store_true", help="标注交叉引用所在标记在预览中的列号，输出紧凑 JSON")
    parser.add_argument("--offset", type=int, default=0, help="跳过前几条匹配")
    parser.add_argument("--limit", type=int, help="默认最多 20 条，批量按位置分页，合查每类最多 50 条，总上限 100 条")
    args = parser.parse_args(argv)
    batch = args.batch_xml_paths is not None or args.batch_source_anchors is not None
    bound = batch or args.source_anchor or args.xml_path
    if args.near_text is not None and not bound:
        parser.error("--near-text 只能与正文位置一起使用")
    if args.context_terms is not None and (args.near_text is not None or not bound):
        parser.error("--context-terms 只能与正文位置一起使用，不能同时使用 --near-text")
    if args.match_rid is not None and not args.table_mentions:
        parser.error("--match-rid 只能与 --table-mentions 一起使用")
    if (args.caption or args.both) and args.reading:
        parser.error("图表说明不对应 reading.txt 行号，请去掉 --reading")
    try:
        raw = _read(args.article)
        reading = _read(args.reading) if args.reading else None
        if args.both or args.caption:
            lookup = locate_both if args.both else locate_captions
            data = lookup(raw, args.doi, args.both or args.caption, source_sha256=args.source_sha256 or "",
                          offset=args.offset, limit=20 if args.limit is None else args.limit,
                          reference_positions=args.preview_columns)
        elif batch:
            data = locate_batch(raw, args.doi, source_sha256=args.source_sha256 or "", reading=reading,
                                source_anchors=args.batch_source_anchors, xml_paths=args.batch_xml_paths,
                                offset=args.offset, limit=args.limit, reference_positions=args.preview_columns,
                                near_text=args.near_text, context_terms=args.context_terms)
        else:
            data = locate(raw, args.doi, args.find, offset=args.offset, limit=20 if args.limit is None else args.limit,
                          source_anchor=args.source_anchor or "", source_sha256=args.source_sha256 or "",
                          xml_path=args.xml_path or "", reading=reading, reference_positions=args.preview_columns,
                          table_mentions=args.table_mentions, near_text=args.near_text,
                          match_rid=args.match_rid, context_terms=args.context_terms)
        del raw, reading
    except (OSError, ValueError) as exc:
        task = "正文和图表说明" if args.both else "图表说明" if args.caption else "正文"
        print(f"无法定位{task}。{exc}", file=sys.stderr)
        return 1
    if args.both:
        _write_joint(*data)
    elif args.context_terms is not None or args.caption:
        # A dense page can include 100 parts and 16 matches per part.
        json.dump(data, sys.stdout, ensure_ascii=False, separators=(",", ":"))
        print()
    elif args.preview_columns or args.near_text is not None or args.match_rid is not None:
        print(json.dumps(data, ensure_ascii=False, separators=(",", ":")))
    else:
        print(json.dumps(data, ensure_ascii=False, indent=1 if batch else 2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
