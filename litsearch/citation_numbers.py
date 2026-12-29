"""Citation marker syntax shared by plain-text and Word readers.

Recognising a display does not establish that it is a citation or identify
the source. Callers still need a bibliography, DOI map or field metadata.
"""
from __future__ import annotations

import re
from collections.abc import Container, Iterable, Iterator

from .core import DOI_CONTRIBUTION, norm_doi

_SPACE = r"[^\S\r\n]*"
_DASH = r"[-–—]"
_SEPARATORS = ",，、;；"
_OTHER = rf"{_SEPARATORS}–—\- \t\u00a0\u202f\u3000"
_BODY = rf"(?=[{_OTHER}]*\d)[\d{_OTHER}]+"
# Include visibly unfinished groups at the end of a line so the caller can
# report them instead of silently converting a valid subset of the document.
_GROUP = rf"[\[［]{_BODY}(?:[\]］]|(?=[.。!?！？]?(?:\r?\n|$)))"
_MISMATCHED = re.compile(rf"\[{_BODY}］|［{_BODY}\]")
_BARE_END = rf"{_SPACE}{_DASH}{_SPACE}\d+[\]］]?(?![\dA-Za-z_%％]|\.\d)"
# Preserve the whole span, including separators, when replacing a Word
# citation. Never join runs across a field/paragraph boundary (a newline).
NUMERIC_GROUPS = re.compile(rf"{_GROUP}(?:{_SPACE}(?:[,，]|{_DASH}){_SPACE}{_GROUP})*(?:{_BARE_END})?")
BRACKETS = re.compile(rf"{NUMERIC_GROUPS.pattern}|\[[^\[\]\r\n\x00]+\]")
_LINK_BODY = rf"(?:[^\s<>。！？\x00]|{DOI_CONTRIBUTION})+(?=\s|[>。！？\x00]|$)"
URL_RE = re.compile(r"(?i:https?://)" + _LINK_BODY)
DOI_RE = re.compile(r"(?<![A-Za-z0-9])(?ai:https?://(?:dx\.)?doi\.org/)?10\.[0-9]{4,9}(?:/|%2[fF])" + _LINK_BODY)
BIBLIOGRAPHY_TOKEN = re.compile(rf"{URL_RE.pattern}|{DOI_RE.pattern}")
_INLINE = re.compile(rf"{BIBLIOGRAPHY_TOKEN.pattern}|(?P<bracket>{BRACKETS.pattern})")
_PART = re.compile(rf"\s*(\d{{1,9}})(?:\s*{_DASH}\s*(\d{{1,9}}))?\s*")
_NEXT = re.compile(rf"(?<=\]){_SPACE}[,，]{_SPACE}(?=\[)")
_PAIR = re.compile(rf"\[\s*(\d{{1,9}})\s*\]{_SPACE}{_DASH}{_SPACE}\[\s*(\d{{1,9}})\s*\]")
_LABEL_BODY = rf"{_SPACE}\d{{1,9}}{_SPACE}"
REFERENCE_LABEL = re.compile(rf"(?:\[(?={_LABEL_BODY}\])|［(?={_LABEL_BODY}］)){_SPACE}(\d{{1,9}}){_SPACE}[\]］]")
_MAX_SPAN = 500
_MAX_ITEMS = 4096

_W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
_WORD_CONTROLS = {_W + "tab": "\t", _W + "ptab": "\t", _W + "br": "\n", _W + "cr": "\n",
                  _W + "noBreakHyphen": "\u2011"}


def word_piece(node) -> str:
    """Read visible text in document order with either ElementTree or lxml."""
    if node.tag == _W + "t":
        return node.text or ""
    if node.tag == _W + "tab" and (_W + "pos" in node.attrib or _W + "val" in node.attrib):
        # A paragraph tab-stop definition does not insert a character.
        return ""
    # Formatting changes and cached lastRenderedPageBreak markers are invisible.
    return _WORD_CONTROLS.get(node.tag, "")


def word_text(element) -> str:
    """Use the same coordinate system for scans, replacement and verification."""
    return "".join(word_piece(node) for node in element.iter())


_PAGE_CODE = re.compile(r"^\s*(?:PAGE|PAGEREF|NUMPAGES|SECTIONPAGES)\b", re.I | re.ASCII)


def ordinary_field_text_nodes(root, *, page_numbers: set | None = None) -> set:
    """Find text in simple or non-Zotero fields, including nested and multi-paragraph results."""
    ordinary = set()
    stack = []
    for el in root.iter():
        if el.tag == _W + "fldSimple":
            ordinary.update(el.iter(_W + "t"))
            if page_numbers is not None and _PAGE_CODE.match(el.get(_W + "instr", "")):
                page_numbers.update(el.iter(_W + "t"))
        elif el.tag == _W + "fldChar":
            kind = el.get(_W + "fldCharType")
            if kind == "begin":
                stack.append("")
            elif kind == "end" and stack:
                stack.pop()
        elif el.tag == _W + "instrText" and stack and len(stack[-1]) < 32:
            # The full payload is checked separately by the Zotero verifier.
            stack[-1] = (stack[-1] + (el.text or "")).lstrip()[:32]
        elif el.tag == _W + "t" and stack and any(not code.startswith("ADDIN ZOTERO_") for code in stack):
            ordinary.add(el)
            if page_numbers is not None and any(_PAGE_CODE.match(code) for code in stack):
                page_numbers.add(el)
    return ordinary


def word_field_mask(paragraph, ordinary: set, *, strip_zero_width: bool = False) -> bytes:
    """One byte per visible character, using the caller's text coordinates."""
    mask = bytearray()
    for el in paragraph.iter():
        piece = word_piece(el)
        if strip_zero_width:
            piece = piece.replace("\u200b", "")
        if piece:
            mask.extend((b"\x01" if el in ordinary else b"\x00") * len(piece))
    return bytes(mask)


_FENCE = re.compile(r" {0,3}(`{3,}|~{3,})(.*)")
_MD_TICKS = re.compile(r"`+")
_INLINE_START = re.compile(r"`+|<")
# Only complete tags and URI autolinks. A comparison sign is ordinary text.
_INLINE_TAG = re.compile(
    r"<(?:[A-Za-z][A-Za-z0-9+.-]{1,31}:[^<>\x00-\x20]*"
    r"|[A-Za-z][A-Za-z0-9-]*(?:[ \t]+[A-Za-z_:][A-Za-z0-9_.:-]*"
    r"""(?:[ \t]*=[ \t]*(?:"[^"]*"|'[^']*'|[^\s"'=<>`]+))?)*[ \t]*/?)>"""
)


def markdown_content(lines: list[str], *, skipped: list[str] | None = None) -> tuple[list[str], bool]:
    """Exclude fenced examples before looking for a bibliography or its labels."""
    kept = []
    fence = ""
    for line in lines:
        marker = _FENCE.fullmatch(line)
        if fence:
            if marker and marker[1].startswith(fence) and not marker[2].strip():
                fence = ""
        elif marker:
            fence = marker[1]
        else:
            kept.append(line)
            continue
        if skipped is not None:
            skipped.append(line)
    return kept, bool(fence)


def _citation_label(label: str) -> bool:
    return bool(NUMERIC_GROUPS.fullmatch(label) or norm_doi(label[1:-1])
                or re.fullmatch(r"(?ai:\[PMID\s*[:：]?\s*[0-9]+\])", label))


def markdown_literal_spans(text: str) -> Iterator[tuple[int, int]]:
    """Yield single-line code, comments, tags and autolinks in source order."""
    # Look ahead once so stray openers cannot swallow the remaining references.
    last = {t.end() - t.start(): t.start() for t in _MD_TICKS.finditer(text)}
    last_comment = text.rfind("-->")
    pending = None
    skip = 0
    for t in _INLINE_START.finditer(text):
        if t.start() < skip:
            continue
        if pending is not None:
            # Inside code a backslash cannot escape the closing delimiter.
            start, width = pending
            if text[t.start()] == "`" and t.end() - t.start() == width:
                yield start, t.end()
                pending = None
            continue
        before = t.start()
        while before and text[before - 1] == "\\":
            before -= 1
        # An odd number of backslashes escapes only the first character.
        start = t.start() + (t.start() - before) % 2
        if start == t.end():
            continue
        if text[start] == "<":
            if start + 2 <= last_comment and text.startswith("<!--", start):
                skip = text.index("-->", start + 2) + 3
            elif tag := _INLINE_TAG.match(text, start):
                skip = tag.end()
            else:
                continue
            yield start, skip
            continue
        width = t.end() - start
        if last.get(width, -1) > t.start():
            pending = start, width


def markdown_comment_views(lines: list[str]) -> dict[int, str]:
    """Build a second view of only lines with genuine single-line HTML comments."""
    views = {}
    for index, line in enumerate(lines):
        if "<!--" not in line:
            continue
        parts, cursor = [], 0
        for start, end in markdown_literal_spans(line):
            if line.startswith("<!--", start):
                # Preserve the boundary. A space could complete a preceding DOI
                # or turn a following [1] into a new bibliography label.
                parts.extend((line[cursor:start], "<>"))
                cursor = end
        if cursor:
            views[index] = "".join(parts) + line[cursor:]
    return views


def markdown_citation_mask(text: str, *, numeric_links: dict[int, int] | None = None,
                           literals: Iterable[tuple[int, int]] | None = None) -> bytes:
    """Exclude inline code and link labels without changing the paragraph or its coordinates."""
    if "[" not in text and "［" not in text:
        return b""
    if not ("`" in text or "<" in text or "](" in text or "][" in text):
        return b""
    mask = bytearray(len(text))
    if literals is None:
        literals = markdown_literal_spans(text)
    for start, end in literals:
        end = min(end, len(text))
        if start < end:
            mask[start:end] = b"\x01" * (end - start)
    # Pair delimiters once. Both the label and the destination may nest.
    openings = {"[": [], "(": []}
    closing = {"]": "[", ")": "("}
    ends = {}
    for mark in re.finditer(r"[][()]", text):
        if mask[mark.start()]:
            continue
        if mark[0] in openings:
            openings[mark[0]].append(mark.start())
        elif stack := openings[closing[mark[0]]]:
            ends[stack.pop()] = mark.end()
    for label in re.finditer(r"\[", text):
        start = label.start()
        middle = ends.get(start)
        end = ends.get(middle)
        if mask[start] or end is None:
            continue
        if (text[middle] == "[" and _citation_label(text[start:middle])
                and _citation_label(text[middle:end])):
            # Adjacent numeric markers such as [1][2] are citations.
            continue
        mask[start:end] = b"\x01" * (end - start)
        if numeric_links is not None and NUMERIC_GROUPS.fullmatch(text[start:middle]):
            numeric_links[start] = end
    return bytes(mask) if 1 in mask else b""


def bracket_matches(text: str, *, excluded: bytes = b""):
    """Return original offsets, excluding brackets embedded in URLs or DOI names."""
    if excluded and ("/" in text or "%" in text):
        # A link destination or code sample must not swallow the adjacent
        # citation. Break its URL and DOI prefixes only in the scan view.
        # Use a valid path character so a surrounding URL is never split.
        text = "".join("_" if flag and c in "/%" else c for c, flag in zip(text, excluded, strict=True))
    for match in _INLINE.finditer(text):
        if match.lastgroup == "bracket" and (not excluded or excluded.find(b"\x01", match.start(), match.end()) < 0):
            yield match


_FIELD_TYPES = (("ZOTERO_", "zotero"), ("EN.CITE", "endnote"))
_FIELD_MARKER = re.compile(r"(?<!\S)(?:ZOTERO_|EN\.CITE)", re.ASCII | re.I)


def word_citation_types(codes: str) -> list[str]:
    """Detect field markers after joining runs. Never rewrite a field payload."""
    # Keep the existing conservative check for literal uppercase markers.
    # Match mixed case at a token boundary so a link such as open.cite is inert.
    markers = {match[0].upper() for match in _FIELD_MARKER.finditer(codes)}
    return [kind for token, kind in _FIELD_TYPES if token in codes or token in markers]


def trim_doi_punctuation(value: str) -> str:
    """Remove prose wrappers from a citation token. Preserve balanced DOI suffixes."""
    text = value.rstrip(".,;。；，")
    for opening, closing in (("[", "]"), ("［", "］"), ("(", ")"), ("（", "）")):
        if not text.endswith(closing):
            continue
        excess = text.count(closing) - text.count(opening)
        if excess > 0:
            text = text[:max(len(text.rstrip(closing)), len(text) - excess)]
    return text


def bibliography_doi_forms(token: str) -> tuple[str, set[str]]:
    """Return the prose reading and all possible normalized DOI spellings."""
    if URL_RE.match(token) and not DOI_RE.fullmatch(token):
        # Publisher URLs can embed a DOI in the path. Do not borrow one from
        # the host, a link to a related item in the query, or a fragment.
        # Leave explicit resolver links intact for norm_doi's single decode.
        address = token.partition("#")[0].partition("?")[0]
        path = address.partition("://")[2].partition("/")[2]
        if not (match := DOI_RE.search(path)):
            return "", set()
        token = match[0]
    prose = norm_doi(trim_doi_punctuation(token))
    possibilities = {norm_doi(token), prose}
    if token.endswith((".", "。")):
        # A real trailing dot may be followed by the bibliography's full stop.
        possibilities.add(norm_doi(token[:-1]))
    return prose, possibilities


def bibliography_dois(token: str, known: Container[str]) -> set[str]:
    """Resolve prose punctuation only if it does not create two known identities."""
    prose, possibilities = bibliography_doi_forms(token)
    if not possibilities:
        return set()
    return {doi for doi in possibilities if doi and doi in known} or {prose}


_REFERENCE_HEADING = re.compile(
    r"(?:#+\s*)?(?:附录\s*[A-Z一二三0-9]+\s*[|｜:：、]?\s*)?"
    r"(?:参考文献(?:与(?:来源|可核验原始来源))?|References|Bibliography)", re.I)


def bibliography_heading(text: str) -> re.Match[str] | None:
    """Find a heading on a visible line, preserving the original paragraph offsets."""
    for line in re.finditer(r"[^\r\n]+", text):
        if _REFERENCE_HEADING.fullmatch(line[0].replace("\u200b", "").strip()):
            return line
    return None


def numeric_refs(text: str) -> list[str]:
    """Parse a single bracket. Reject malformed groups before using any IDs."""
    if not re.fullmatch(_GROUP, text):
        return []
    if _MISMATCHED.search(text):
        raise ValueError("Mismatched numeric citation brackets")
    if text[-1] not in "]］":
        raise ValueError("Unclosed numeric citation")
    if sum(text.count(s) for s in _SEPARATORS) >= _MAX_ITEMS:
        raise ValueError("Oversized citation cluster")
    numbers: list[str] = []
    for part in re.split(rf"[{_SEPARATORS}]", text[1:-1]):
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
    if _MISMATCHED.search(text):
        raise ValueError("Mismatched numeric citation brackets")
    if text[-1] not in "]］":
        raise ValueError("Unclosed numeric citation")
    text = text.replace("［", "[").replace("］", "]")
    if text.count("[") > _MAX_ITEMS:
        raise ValueError("Oversized citation cluster")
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
