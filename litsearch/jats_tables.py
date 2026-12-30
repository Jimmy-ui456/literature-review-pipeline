"""Read local JATS article tables without resolving DTDs, fetching resources or loading a library."""
from __future__ import annotations

import re
from xml.etree import ElementTree as ET

from .xml_events import iter_xml_events

JATS_SUFFIXES = frozenset({".xml", ".nxml"})
MAX_JATS_BYTES = 12_000_000
_INLINE = frozenset({"bold", "italic", "underline", "monospace", "overline", "roman", "sans-serif",
                     "small-caps", "sc", "styled-content", "ext-link", "named-content", "xref",
                     "sup", "sub", "p", "break", "br", "label", "fn", "title", "fn-group"})
_SUB = str.maketrans("0123456789+-−", "₀₁₂₃₄₅₆₇₈₉₊₋₋")
_XHTML = "{http://www.w3.org/1999/xhtml}"
_MATH = "{http://www.w3.org/1998/Math/MathML}"
_REFS = {"table-fn": "脚注标识", "fn": "脚注标识", "bibr": "文献标识"}
_REF_ID = re.compile(r"[a-zA-Z_][a-zA-Z0-9_.-]{0,127}")
_GRID = {"table", "thead", "tbody", "tfoot", "col", "colgroup", "tr", "th", "td"}
_DTD_ID = r"""(?:"[^"<>\[\]]{1,1024}"|'[^'<>\[\]]{1,1024}')"""
_DOCTYPE = re.compile(rf"<!DOCTYPE\s+article(?:\s+(?:PUBLIC\s+{_DTD_ID}\s+|SYSTEM\s+){_DTD_ID})?\s*>")


def _article(raw: bytes, *, normalize_xhtml: bool = True) -> ET.Element:
    if len(raw) > MAX_JATS_BYTES:
        raise ValueError("JATS article exceeds the 12 MB XML limit")
    try:
        xml = raw.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise ValueError("JATS article must be UTF-8") from exc
    # A publisher's PUBLIC document type may identify an external JATS DTD.
    # ElementTree does not load it. Reject all internal subsets and entity
    # declarations before parsing, including text in alternate byte encodings.
    if ("\0" in xml or "<!ENTITY" in xml or "<!DOCTYPE" in _DOCTYPE.sub("", xml, count=1)
            or re.match(r"""<\?xml\s[^?>]*encoding\s*=\s*['"](?!utf-?8['"])""", xml, re.I)):
        raise ValueError("JATS requires UTF-8 without entity declarations or internal subsets")
    depth = count = 0
    root = None
    try:
        for event, node in iter_xml_events(xml, events=("start", "end", "start-ns")):
            if event == "start-ns":
                if len(node[1]) > 512:
                    raise ValueError("JATS namespace exceeds limits")
                continue
            if event == "start":
                if root is None:
                    root = node
                count += 1
                depth += 1
                if depth > 96 or count > 200_000 or len(node.attrib) > 128:
                    raise ValueError("JATS XML structure exceeds limits")
                local = node.tag.rsplit("}", 1)[-1]
                if node.tag.startswith(_XHTML) and (local in _GRID or local in _INLINE):
                    # Prose locations must preserve the original sibling names.
                    if normalize_xhtml:
                        node.tag = local
                elif local != node.tag and (local in _GRID or local in {"article", "table-wrap"}):
                    raise ValueError("Unsupported JATS namespace on article or table")
            else:
                depth -= 1
    except ET.ParseError as exc:
        raise ValueError("Invalid JATS XML") from exc
    if (root is None or root.tag != "article" or len(root.findall("front/article-meta")) != 1
            or root.find(".//article") is not None):
        raise ValueError("Expected a JATS article, not a bibliography")
    return root


# A few publishers store even single symbols as small standalone TeX
# documents. Keep the literal in the JSON and show a text-only transcription
# of simple labels. No TeX engine, macro expansion or external resources.
_TEX_NAMES = dict(zip(
    "alpha beta gamma delta epsilon zeta eta theta iota kappa lambda mu nu xi omicron pi rho "
    "sigma tau upsilon phi chi psi omega Gamma Delta Theta Lambda Xi Pi Sigma Upsilon Phi Psi Omega".split(),
    "αβγδεζηθικλμνξοπρστυφχψωΓΔΘΛΞΠΣΥΦΨΩ", strict=True))
_TEX_NAMES.update({":": " ", ",": " ", ";": " ", " ": " ", "left": "", "right": "",
                   "pm": "±", "times": "×", "cdot": "·", "%": "%"})
_TEX_SETUP = re.compile(
    r"\\(?:documentclass(?:\[[a-zA-Z0-9.,-]{1,60}\])?\{[A-Za-z0-9-]{1,60}\}|"
    r"usepackage\{[a-zA-Z0-9,-]{1,100}\}|setlength\{\\[a-zA-Z]{1,48}\}\{[-+.\d]{1,16}[a-z]{2}\})")


def _tex_label(node, *, isolated=False):
    literal = (node.text or "").strip()
    if len(node) or not literal or len(literal) > 4096:
        raise ValueError
    expr = literal
    if r"\begin{document}" in expr:
        prefix, expr = expr.split(r"\begin{document}", 1)
        if ("".join(_TEX_SETUP.sub("", prefix).split()) or not expr.endswith(r"\end{document}")):
            raise ValueError
        expr = expr.removesuffix(r"\end{document}").strip()
    if expr.startswith("$$") and expr.endswith("$$"):
        expr = expr[2:-2].strip()
    if not expr or len(expr) > 256:
        raise ValueError
    if isolated and not (node.attrib.keys() - {"id"}):
        if expr == r"\checkmark":
            return "", r"〔TeX \checkmark〕", "check_jats_content"
        if expr == r"\times":
            return "", r"〔TeX \times〕", "check_jats_content"

    def symbol(match):
        if match[1] not in _TEX_NAMES:
            raise ValueError
        return _TEX_NAMES[match[1]]

    value = " ".join(re.sub(r"\\([A-Za-z]+|.)", symbol, expr).split())
    if (not re.fullmatch(r"[ A-Za-z0-9α-ωΑ-Ω^_{}()+.,%/±×·−-]+", value) or not any(c.isalnum() for c in value)
            or re.search(r"[_^](?!\{)|\{\s*\}", value)):
        raise ValueError
    stack = []
    for char in value:
        if char in "{(":
            stack.append(char)
        if char in "})" and (not stack or stack.pop() != ("{" if char == "}" else "(")):
            raise ValueError
    if stack:
        raise ValueError
    return literal, f"〔TeX {value}〕", "check_jats_tex"


def _only_child(node):
    return len(node) == 1 and not (node.text or "").strip() and not (node[0].tail or "").strip()


_FORMULAS = frozenset(("inline-formula", "disp-formula"))
_CELL_FORMULAS = _FORMULAS | {_MATH + "math"}
_UNKNOWN = "〔原文含未能展开的内容，请核对原表〕"


def _math_mark(root):
    """Only copy a single original MathML glyph. Its meaning is left for review."""
    if root.attrib.keys() - {"id", "display"} or not _only_child(root):
        return None
    row = root[0]
    if row.tag != _MATH + "mrow" or row.attrib or not _only_child(row):
        return None
    token = row[0]
    if token.tag in (_MATH + "mo", _MATH + "mi") and not token.attrib and not len(token):
        if token.text == "×":
            return "〔MathML ×〕"
        if token.text == "✓":
            return "〔MathML ✓〕"
    return None


def _math_text(formula):
    """Represent an explicit MathML symbol with scripts as inert text. Do not evaluate or infer it."""
    if not _only_child(formula):
        raise ValueError
    root = formula[0]
    if root.tag == "alternatives":
        if (root.text or "").strip() or any((part.tail or "").strip() or part.tag not in
                                             ("graphic", "inline-graphic", _MATH + "math") for part in root):
            raise ValueError
        root, = root.findall(_MATH + "math")
    if root.tag != _MATH + "math" or sum(1 for _ in root.iter()) > 128:
        raise ValueError

    def render(node):
        tag = node.tag.removeprefix(_MATH)
        if not node.tag.startswith(_MATH):
            raise ValueError
        if tag in {"mi", "mn", "mo"} and not len(node):
            value = (node.text or "").strip()
            if not value or len(value) > 64 or re.search(r"[_^{}\\]", value):
                raise ValueError
            return value
        if not len(node) or (node.text or "").strip() or any((c.tail or "").strip() for c in node):
            raise ValueError
        if tag in {"math", "mrow"}:
            return "".join(render(child) for child in node)
        if (tag in {"msub", "msup"} and len(node) == 2) or (tag == "msubsup" and len(node) == 3):
            base = render(node[0])
            if node[0].tag not in {_MATH + "mi", _MATH + "mn", _MATH + "mo"}:
                base = "{" + base + "}"
            if tag == "msubsup":
                return base + "_{" + render(node[1]) + "}^{" + render(node[2]) + "}"
            return base + ("_{" if tag == "msub" else "^{") + render(node[1]) + "}"
        raise ValueError

    try:
        return "".join(root.itertext()), render(root)
    finally:
        del render  # Release the recursive callback without waiting for cyclic GC.


def _clean_lines(text: str) -> str:
    rows = text.splitlines()
    if len(rows) <= 1:
        return " ".join(rows[0].split()) if rows else ""
    lines = (" ".join(line.split()) for line in rows)
    return "\n".join(line for line in lines if line)


def _display(text: str) -> str:
    return re.sub(r" +(?=〔上标 )", "", text) if "〔上标 " in text else text


def _content(node: ET.Element) -> tuple[str, str, list[str]]:
    """Keep raw text separate from visual annotations. Never join across missing content."""
    if not len(node) and node.tag in ("td", "th"):
        value = _clean_lines(node.text or "")
        return value, _display(value), []
    if len(node) == 1 and node[0].tag in _CELL_FORMULAS and node.tag in ("td", "th") and _only_child(node):
        formula = node[0]
        if formula.tag == _MATH + "math":
            return "", _math_mark(formula) or _UNKNOWN, ["check_jats_content"]
        if _only_child(formula) and formula[0].tag == "tex-math":
            try:
                literal, label, flag = _tex_label(formula[0], isolated=not (formula.attrib.keys() - {"id"}))
            except ValueError:
                return "", _UNKNOWN, ["check_jats_content"]
            return _clean_lines(literal), label, [flag]

    flags = []
    raw, view = [], []

    def walk(part):
        tag = part.tag
        if tag in _FORMULAS:
            if _only_child(part) and part[0].tag == "tex-math":
                literal, label, flag = _tex_label(part[0])
                raw.append(literal)
                view.append(label)
                flags.append(flag)
                return
            literal, markup = _math_text(part)
            raw.append(literal)
            view.append(f"〔公式 {markup}〕")
            flags.append("check_jats_formula")
            return
        if tag == "xref" and not len(part) and not (part.text or "").strip():
            kind = _REFS.get(part.get("ref-type"))
            rid = part.get("rid", "")
            if not kind or not _REF_ID.fullmatch(rid):
                raise ValueError
            # The XML identifier is not a printed number. Keep a boundary
            # between neighboring digits even when the reference has no text.
            raw.append(None)
            view.append(f"〔{kind} {rid}〕")
            flags.append("check_jats_reference")
            return
        if part is not node and (tag not in _INLINE or (tag in {"xref", "ext-link"} and
                                                        not "".join(part.itertext()).strip())):
            raise ValueError
        if tag in {"p", "fn", "br", "break"}:
            raw.append("\n")
            view.append("\n")
        if tag == "xref":
            if (len(part) == 1 and part[0].tag == "sup" and not (part.text or "").strip()
                    and not (part[0].tail or "").strip()):
                walk(part[0])
                return
            if any(e.tag not in _INLINE or e.tag in {"sup", "sub", "xref"} for e in part.iter() if e is not part):
                raise ValueError
            value = " ".join("".join(part.itertext()).split())
            raw.append(value)
            view.append(f"〔引用 {value}〕")
            flags.append("check_jats_reference")
            return
        if tag in ("sup", "sub"):
            value = " ".join("".join(part.itertext()).split())
            if not value or any(e.tag not in _INLINE or e.tag in ("sup", "sub", "br", "break")
                                or (e.tag in ("xref", "ext-link") and not "".join(e.itertext()).strip())
                                for e in part.iter() if e is not part):
                raise ValueError
            raw.append(value)
            if tag == "sup":
                view.append(f"〔上标 {value}〕")
                flags.append("check_jats_superscript")
            elif re.fullmatch(r"[+\-−0-9]+", value):
                view.append(value.translate(_SUB))
            else:
                view.append(f"〔下标 {value}〕")
            return
        raw.append(part.text or "")
        view.append(part.text or "")
        for child in part:
            walk(child)
            raw.append(child.tail or "")
            view.append(child.tail or "")
        if tag in {"p", "fn"}:
            raw.append("\n")
            view.append("\n")

    try:
        walk(node)
    except ValueError:
        return "", _UNKNOWN, ["check_jats_content"]
    finally:
        del walk  # Otherwise this closure can keep a source cell and both readings alive.

    def clean(parts):
        chunks, gap = [], False
        for item in parts:
            if item is None:
                gap = True
            elif item:
                if gap and (item[0].isalnum() or item[0] in ".,，．٫"):
                    chunks.append(" ")
                chunks.append(item)
                gap = False
        return _clean_lines("".join(chunks))

    literal = clean(raw)
    return literal, _display(literal if raw == view else clean(view)), list(dict.fromkeys(flags))


def _span(cell, name, limit):
    text = cell.get(name, "1")
    if not re.fullmatch("[1-9][0-9]{0,5}", text) or int(text) > limit:
        raise ValueError(f"Invalid JATS {name} or exceeds max_span")
    return int(text)


def _unique_footnotes(root, wrappers):
    """Count only prospective targets, but check uniqueness across the entire article."""
    counts = {key: 0 for wrapper in wrappers for node in wrapper.iterfind("table-wrap-foot//fn")
              if (key := node.get("id")) and _REF_ID.fullmatch(key)}
    if counts:
        for node in root.iter():
            for attr in ("id", "{http://www.w3.org/XML/1998/namespace}id"):
                if (key := node.get(attr)) in counts:
                    counts[key] += 1
    return {key for key, count in counts.items() if count == 1}


def _footnote_lines(wrapper, notes, unique):
    """One-based ranges in the existing newline-joined table notes. Never match by label."""
    lines = {}
    start = 1
    for foot, note in zip(wrapper.findall("table-wrap-foot"), notes, strict=True):
        text = note["raw_text"]
        offset = start
        start += text.count("\n") + 1
        if not unique or (foot.text or "").strip():
            continue
        if len(foot) == 1 and foot[0].tag == "fn-group" and not (foot[0].tail or "").strip():
            foot = foot[0]
        if ((foot.text or "").strip() or any(fn.tag != "fn" or (fn.tail or "").strip()
                                            or fn.find(".//fn") is not None for fn in foot)):
            continue
        parts = [_content(fn) for fn in foot]
        # Require the exact original rendering. Mixed or unsupported markup
        # must never shift a link to a neighboring note.
        if "\n".join(view for _, view, _ in parts if view) != text:
            continue
        for fn, (_, view, flags) in zip(foot, parts, strict=True):
            if not view:
                continue
            last = offset + view.count("\n")
            key = fn.get("id")
            if (key in unique and "check_jats_content" not in flags
                    and ((fn.text or "").strip() or any("".join(p.itertext()).strip() for p in fn.findall("p")))):
                lines[key] = [offset, last]
            offset = last + 1
    return lines


def _rows(table, max_span, note_lines):
    rows, groups = [], []
    seen = set()
    footer_after_body = False
    if (table.text or "").strip():
        raise ValueError("Unexpected text outside JATS rows")
    for number, section in enumerate(table, 1):
        if (section.tail or "").strip():
            raise ValueError("Unexpected text outside JATS row groups")
        if section.tag in ("colgroup", "col"):
            if (seen or (section.text or "").strip() or
                    any(c.tag != "col" or len(c) or (c.text or "").strip() or (c.tail or "").strip()
                        for c in section)):
                raise ValueError("Invalid JATS column declarations")
            continue
        if section.tag == "tr":
            group, sequence, kind = 0, [section], "body"
        elif section.tag in ("thead", "tbody", "tfoot"):
            if (not len(section) or (section.text or "").strip() or
                    (section.tag == "thead" and seen) or (section.tag == "tfoot" and "tfoot" in seen) or
                    (section.tag == "tbody" and footer_after_body)):
                raise ValueError("Invalid JATS row groups")
            # A publisher can place the foot before all bodies or after
            # them, but not between bodies. Preserve source order either way.
            if section.tag == "tfoot" and "tbody" in seen:
                footer_after_body = True
            group, sequence, kind = number, section, section.tag
        else:
            raise ValueError("Unsupported JATS table structure")
        seen.add(section.tag)
        if "tr" in seen and len(seen) != 1:
            raise ValueError("Mixed JATS row groups")
        for tr in sequence:
            if tr.tag != "tr" or not len(tr) or (tr.text or "").strip() or (tr.tail or "").strip():
                raise ValueError("Invalid JATS table row")
            row = []
            for child in tr:
                if child.tag not in ("td", "th") or (child.tail or "").strip():
                    raise ValueError("Expected only JATS table cells")
                for name in child.attrib:
                    if name not in ("rowspan", "colspan") and name.rsplit("}", 1)[-1].lower() in ("rowspan", "colspan"):
                        raise ValueError("Unrecognized JATS span attributes")
                raw, view, flags = _content(child)
                cell = {"kind": child.tag, "attributes": dict(child.attrib), "section": kind,
                        "raw_text": raw, "rowspan": _span(child, "rowspan", max_span),
                        "colspan": _span(child, "colspan", max_span),
                        "status": "unresolved" if flags else "pending_review"}
                if view != raw:
                    cell["review_text"] = view
                if flags:
                    cell["review_flags"] = flags
                if len(child):
                    refs = {}
                    for xref in child.iter("xref"):
                        if xref.get("ref-type") not in ("table-fn", "fn"):
                            continue
                        rid = xref.get("rid", "")
                        key = rid if _REF_ID.fullmatch(rid) else ""
                        refs[key] = {"rid": key}
                        if key in note_lines and "check_jats_content" not in flags:
                            refs[key]["lines"] = note_lines[key]
                    if refs:
                        cell["footnote_refs"] = list(refs.values())
                row.append(cell)
            rows.append(row)
            groups.append(group)
    if not rows:
        raise ValueError("No JATS table rows")
    return rows, groups


def _description(node, tag):
    items = node.findall(tag)
    if len(items) > 1:
        raise ValueError("Several JATS labels or captions for one object")
    return _content(items[0])[1] if items else ""


def read_article(raw: bytes, *, max_span: int, max_cells: int):
    """Return article identifiers as printed and each explicit table with its own context."""
    root = _article(raw)
    metadata = root.find("front/article-meta")
    info = {"title": _description(metadata, "title-group/article-title")}
    for ident in metadata.findall("article-id"):
        kind = ident.get("pub-id-type", "")
        if kind in {"pmid", "doi", "pmcid", "pmcid-ver"}:
            value = " ".join("".join(ident.itertext()).split())
            if not value or len(value) > 1024:
                raise ValueError("Invalid JATS article identifier")
            if kind in info and info[kind] != value:
                raise ValueError("Conflicting JATS article identifiers")
            info[kind] = value
    if not any(info.values()) or len(info["title"]) > 16_384:
        raise ValueError("Missing or excessive JATS article metadata")
    if declared := root.get("article-type"):
        if len(declared) > 256:
            raise ValueError("Excessive JATS article type")
        info["article_type"] = declared
    wrappers = root.findall(".//table-wrap")
    if not wrappers:
        raise ValueError("No JATS table-wrap in this article")
    if len(wrappers) > 512 or sum(node.tag in ("td", "th") for node in root.iter()) > max_cells:
        raise ValueError("JATS table count or max_cells exceeded")
    if (root.find(".//table-wrap//table-wrap") is not None or root.find(".//sub-article//table-wrap") is not None
            or root.find(".//response//table-wrap") is not None):
        raise ValueError("Nested JATS tables or separate article contexts need manual review")
    separate = {wrapper for tag in ("supplementary-material", "app", "ref-list")
                for wrapper in root.findall(f".//{tag}//table-wrap")}
    used = set()
    tables = []
    unique_notes = _unique_footnotes(root, wrappers)
    for wrapper in wrappers:
        source_id = wrapper.get("id", "")
        if source_id and source_id in used:
            raise ValueError("Duplicate JATS table identifier")
        used.add(source_id)
        fields = {"source_id": source_id, "source_label": _description(wrapper, "label")}
        if wrapper in separate:
            fields["separate_context"] = True
        if len(source_id) > 512 or len(fields["source_label"]) > 512:
            raise ValueError("JATS table identifier or label exceeds limits")
        if caption := _description(wrapper, "caption"):
            fields["caption"] = {"raw_text": caption, "association": "explicit_jats_caption"}
        fields["notes"] = [{"raw_text": _content(note)[1], "association": "explicit_jats_foot"}
                           for note in wrapper.findall("table-wrap-foot")]
        candidates = wrapper.findall("table") + wrapper.findall("alternatives/table")
        if len(candidates) > 1 or len(candidates) != len(wrapper.findall(".//table")):
            raise ValueError("Ambiguous or nested JATS table")
        if not candidates:
            fields.update({"status": "untrusted", "failure_reason": "jats_no_grid"})
            tables.append((fields, [], []))
        else:
            rows, groups = _rows(candidates[0], max_span, _footnote_lines(wrapper, fields["notes"], unique_notes))
            tables.append((fields, rows, groups))
    if sum(bool(rows) for _, rows, _ in tables) != len(root.findall(".//table")):
        raise ValueError("JATS table without an enclosing table-wrap")
    return info, tables
