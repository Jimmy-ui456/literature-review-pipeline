"""Offline, one-way ingestion of bibliography exports into untrusted candidates."""
from __future__ import annotations

import hashlib
import io
import re
import unicodedata
import xml.etree.ElementTree as ET
from collections import Counter, defaultdict
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import TypeVar

from .article_ids import valid_pmcid
from .core import article_number, doi_url, keyword_hits, known_locator, norm_doi, standard_numbers
from .jsonio import read_bounded
from .models import BibliographyRow, Record
from .pubmed_text import pubmed_identifiers, pubmed_text
from .quantities import superscript_digits
from .reference_export import read_escaped_text, split_page_range
from .reference_types import BY_TYPE, MASTER, PHD, REFERENCE_TYPES, THESIS, thesis_degrees
from .search_fields import SearchFields
from .source_notices import RELATED_WORK
from .xml_events import iter_xml_events

MAX_LIBRARY_BYTES = 64 * 1024 * 1024
MAX_ENTRIES = 100_000
_RIS_TYPES = {entry.ris: entry.name for entry in REFERENCE_TYPES}
_RIS_TYPES.update(JFULL="Journal Article", EJOUR="Journal Article", EBOOK="Book")
_XML_TYPES = {entry.number: entry.name for entry in REFERENCE_TYPES}
_XML_TYPES.update({"43": "Electronic Article", "44": "Electronic Book"})
_RIS_TAG = re.compile(r"^([A-Z][A-Z0-9]) {1,2}-(?:[ \t](.*)|$)")
# A wrapped field can contain prose, but never consume another export's
# record delimiter or a misplaced private note or attachment field as prose.
_MISPLACED_TAG = re.compile(
    r"(?:\ufeff|PMID- |%[Z><~]|%[0KUL+](?:\s|$)"
    # Require a separator on at least one side. N1-methyl and L1-regularized
    # can start lines of ordinary prose, unlike a damaged private RIS field.
    r"|(?ai:TY|ER|L[1-4]|N1|UR|KW|RN|U[1-5])(?:\s+-|-(?:\s|$))"
    r"|<\?xml\b|<(?:xml|records?|database)(?:\s|>)|@[A-Za-z]+\s*[{(])")
_RIS_FIELDS = frozenset("TY TI T1 JO JF JA T2 AU A1 VL IS PY Y1 DA SP EP DO AN DB UR AB N2 PB SN C7 M3".split())
# Some RIS exports repeat the publication field for the editorial history.
_RIS_EDITORIAL_DATE = re.compile(
    r"[12][0-9]{3}/[0-9]{1,2}/[0-9]{1,2}/(?:submitted|received|revised|accepted)", re.I | re.ASCII)
_PMID = re.compile(r"(?:PMID|MEDLINE)\s*:?\s*([1-9][0-9]{0,8})", re.I | re.ASCII)
_PMID_SOURCES = frozenset({"pubmed", "medline"})
# A PubMed article path carries a single ID. Never infer one from a search,
# a query parameter, an attachment path or an arbitrary NCBI database.
_PUBMED_LINK = re.compile(
    r"https?://(?:pubmed\.ncbi\.nlm\.nih\.gov|www\.ncbi\.nlm\.nih\.gov/pubmed)"
    r"/([1-9][0-9]{0,8})/?(?:[?#]\S*)?", re.I | re.ASCII)
Fields = dict[str, list[str]]
_Row = TypeVar("_Row", Record, BibliographyRow)

FIELD_CHECKS = (
    ("xml_review_rows", "abstract", "XML 摘要", "摘要含无法识别的嵌套字段，已忽略摘要，请核对原始书目"),
    ("xml_review_rows", "journal", "XML 刊名", "full-title 与 secondary-title 写法不同"),
    ("xml_review_rows", "year", "XML 年份写法", "year 字段中有范围、附注或其他内容，请核对原始年份"),
    ("xml_review_rows", "type_code", "XML 文献类型编号", "类型名称与 EndNote 编号不一致"),
    ("xml_review_rows", "unknown_type", "XML 文献类型缺失或未知", "未给出类型名称，无法根据编号和导出软件确认类型"),
    ("ris_review_rows", "authors", "RIS 作者", "AU 与 A1 的作者或顺序不同"),
    ("ris_review_rows", "end_only", "RIS 页码", "只有结束页 EP，缺少有效的起始页 SP，请核对原始题录"),
    ("ris_review_rows", "page_conflict", "RIS 页码", "起始页 SP 与结束页 EP 无法可靠合并，请核对原始题录"),
    ("bibtex_review_rows", "issue", "BibTeX 期号", "number 与 issue 不同，请在原始书目中核对期号"),
    ("identifier_review_rows", "accession", "PMID 来源", "数据库来源不一致或编号格式异常，未将可疑登录号当作 PMID"),
    ("keyword_review_rows", "unreadable", "书目关键词", "有关键词字段无法按普通文本读取，仅跳过该字段"),
)


@dataclass
class LibraryKeywordHints:
    """Transient lookup. Retain only terms supplied by the user, never the library's tags."""
    terms: tuple[str, ...]
    checked: int = 0
    by_entry: dict[tuple[int, int], tuple[str, ...]] = field(default_factory=dict)

    def observe(self, file_no: int, number: int, values: list[str]) -> None:
        if not any(v.strip() for v in values):
            return
        # Treat separate tags as separate fields. Batch unusually long lists
        # without allowing a phrase to span two tags.
        hits = set()
        for start in range(0, len(values), 64):
            hits.update(keyword_hits(self.terms, *values[start:start + 64]))
            if len(hits) == len(self.terms):
                break
        self.checked += 1
        if hits:
            self.by_entry[file_no, number] = tuple(t for t in self.terms if t in hits)


def _check_continuation(line: str, number: int) -> None:
    if _MISPLACED_TAG.match(line.lstrip()):
        raise ValueError(f"第 {number} 行疑似混入其他书目格式或标签错位，请按格式分开导出。")


def _ris(text: str, *, keywords: bool = False) -> Iterator[Fields]:
    fields = None
    previous = ""
    fragments = []
    for number, line in enumerate(io.StringIO(text, newline=None), 1):
        line = line.rstrip("\r\n")
        if not line.strip():
            continue
        match = _RIS_TAG.match(line)
        if not match:
            if fields is None or not previous:
                raise ValueError(f"RIS 第 {number} 行不在有效条目中")
            _check_continuation(line, number)
            if keywords and previous == "KW":
                fields["KW"].append(line.strip())
            elif previous in _RIS_FIELDS:
                fragments.append(line.strip())
            continue
        if fields is not None and previous in _RIS_FIELDS:
            entry = " ".join(fragments).strip()
            if previous not in ("PY", "Y1", "DA") or not _RIS_EDITORIAL_DATE.fullmatch(entry):
                fields[previous].append(entry)
        tag, value = match[1], (match[2] or "").strip()
        if tag == "TY":
            if fields is not None or not value:
                raise ValueError(f"RIS 第 {number} 行开始标记异常，请检查 TY 和 ER 是否成对")
            fields = defaultdict(list)
        elif fields is None:
            raise ValueError(f"RIS 第 {number} 行缺少条目开始标记 TY")
        if tag == "ER":
            if value:
                raise ValueError(f"RIS 第 {number} 行结束标记异常")
            yield fields
            fields = None
        elif keywords and tag == "KW":
            fields["KW"].append(value)
        previous, fragments = tag, [value]
    if fields is not None:
        raise ValueError("RIS 最后一条缺少 ER 结束标记，请重新导出")


_ENW_FIELDS = {
    "0": "type", "A": "AU", "B": "T2", "D": "PY", "J": "JO", "M": "AN",
    "N": "IS", "P": "SP", "R": "DO", "T": "TI", "U": "UR", "V": "VL",
    "X": "AB", "8": "DA", "~": "DB",
    "I": "PB", "@": "SN", "]": "C7",
}


def _endnote_tagged(text: str, *, keywords: bool = False) -> Iterator[Fields]:
    """EndNote Import / Refer. Unknown tags and their continuations stay private."""
    fields = None
    tag = None
    fragments = []
    for number, line in enumerate(io.StringIO(text, newline=None), 1):
        line = line.strip()
        if line and not line.startswith("%"):
            if fields is None:
                raise ValueError(f"EndNote 第 {number} 行缺少 %0 文献类型")
            _check_continuation(line, number)
            if tag == "KW":
                fields[tag].append(line)
            elif tag:
                fragments.append(line)
            continue
        if fields is not None and tag and fragments:
            fields[tag].append(" ".join(fragments).strip())
        tag, fragments = None, []
        if not line or line.startswith("%0"):
            if fields is not None:
                yield fields
                fields = None
            if not line:
                continue
        if len(line) < 2 or line[1].isspace() or (len(line) > 2 and not line[2].isspace()):
            raise ValueError(f"EndNote 第 {number} 行标签格式异常，请检查百分号和空格")
        code = line[1]
        if code == "0" and line[2:].strip():
            fields = defaultdict(list)
        if fields is None:
            raise ValueError(f"EndNote 第 {number} 行缺少 %0 文献类型")
        tag = "KW" if keywords and code == "K" else _ENW_FIELDS.get(code)
        if tag == "KW":
            fields[tag].append(line[2:].strip())
        elif tag:
            fragments.append(line[2:].strip())
    if fields is not None:
        if tag and fragments:
            fields[tag].append(" ".join(fragments).strip())
        yield fields


_TO_SUB = str.maketrans("0123456789+-−", "₀₁₂₃₄₅₆₇₈₉₊₋₋")


def _rich_text(node: ET.Element) -> str:
    def parts(el):
        if el.tag in {"br", "p"}:
            yield " "
        style = re.split(r"[,\s]+", el.get("face", "").casefold())
        raised = el.tag == "sup" or "superscript" in style
        if raised or el.tag == "sub" or "subscript" in style:
            digits = "".join(el.itertext())
            if re.fullmatch(r"\s*[+\-−]?[0-9]+\s*", digits):
                yield superscript_digits(digits) if raised else digits.strip().translate(_TO_SUB)
                return
        if el.text:
            yield el.text
        for child in el:
            yield from parts(child)
            if child.tail:
                yield child.tail
        if el.tag == "p":
            yield " "

    return " ".join("".join(parts(node)).split())


_XML_FIELDS = {
    "titles/title": "TI", "titles/secondary-title": "T2", "periodical/full-title": "JF",
    "contributors/authors/author": "AU", "dates/year": "PY", "volume": "VL", "number": "IS",
    "issue": "IS", "pages": "SP", "electronic-resource-num": "DO", "accession-num": "AN",
    "remote-database-name": "DB", "abstract": "AB", "urls/web-urls/url": "UR",
    # JabRef can export the serial number separately from EndNote's shared field.
    "publisher": "PB", "isbn": "SN", "issn": "ISSN", "custom7": "C7", "work-type": "M3",
}
_XML_INLINE = frozenset({"style", "sub", "sup", "b", "i", "u", "strong", "em", "italic", "bold", "underline",
                         "p", "span", "br"})


def _inline_only(node: ET.Element) -> bool:
    """Do not flatten notes, attachments or unknown structures into a public field."""
    for child in node.iter():
        if child is node:
            continue
        if child.tag not in _XML_INLINE or (child.tag == "br" and (len(child) or (child.text or "").strip())):
            return False
    return True


def _endnote_number(node: ET.Element, sources: set[str], library: dict[str, str]) -> tuple[str, str]:
    """Keep valid digits for duplicate detection even when their provenance conflicts."""
    nums = node.findall("rec-number")
    number = (nums[0].text or "").strip() if len(nums) == 1 and not len(nums[0]) else ""
    valid = re.fullmatch(r"[1-9][0-9]{0,9}", number)
    if sources - {"endnote"}:
        return (number if valid else ""), "producer"
    if not nums:
        return "", "missing"
    if len(nums) != 1:
        return "", "multiple"
    if not valid:
        return "", "invalid" if number or len(nums[0]) else "missing"
    # A library identifier is only a consistency check, never a source of record numbers.
    def consistent(field: str, value: str) -> bool:
        return not value or library.setdefault(field, value) == value

    for database in node.findall("database"):
        path = database.get("path", "").strip().replace("\\", "/")
        if (not consistent("path", path) or not consistent("name", database.get("name", "").strip())
                or not consistent("database", _rich_text(database))):
            return number, "library"
    for key in node.findall("foreign-keys/key"):
        if key.get("app", "").strip().casefold() != "en":
            continue
        if len(key) or (key.text or "").strip() != number:
            return number, "key"
        if not consistent("db-id", key.get("db-id", "").strip()):
            return number, "library"
    return number, ""


def _xml_types_and_checks(node: ET.Element, sources: set[str], fields: Fields) -> list[str]:
    """Read the type and flag any inconsistent XML fields for reconciliation."""
    checks = []
    # The four digits used for screening can hide a qualification or a
    # shortened range. EndNote has a dedicated year field, unlike RIS dates.
    if any(value and not re.fullmatch(r"[12][0-9]{3}", value) for value in fields["PY"]):
        checks.append("year")
    refs = node.findall("ref-type")
    if not refs:
        checks.append("unknown_type")
    # Other producers can reuse a number for an unrelated work type.
    codes = {} if sources - {"endnote"} else _XML_TYPES
    check_code = sources == {"endnote"} or (not sources and node.find("rec-number") is not None)
    for ref in refs:
        name, code = ref.get("name", "").strip(), _rich_text(ref)
        if not name and code not in codes:
            checks.append("unknown_type")
        elif check_code and name and code and name in codes.values() and codes.get(code) != name:
            checks.append("type_code")
        fields["type"].append(name or codes.get(code, "Generic"))
    if any(kind.casefold() in {"journal article", "electronic article"} for kind in fields.get("type", ())):
        titles = {unicodedata.normalize("NFC", value) for tag in ("JF", "T2")
                  for value in fields[tag] if value}
        if len(titles) > 1:
            checks.append("journal")
    return list(dict.fromkeys(checks))


def _endnote(text: str, number_checks: list[tuple[str, str]] | None = None, *,
             keywords: bool = False) -> Iterator[Fields]:
    # Reject declarations before parsing. Never follow DTDs, XInclude,
    # attachment paths or URLs. Parse the same decoded string that we checked.
    if re.search(r"<!\s*(?:DOCTYPE|ENTITY)\b", text, re.I):
        raise ValueError("EndNote XML 不接受 DTD 或自定义实体")
    stack = []
    library = {}
    try:
        for event, node in iter_xml_events(text, events=("start", "end")):
            if event == "start":
                stack.append(node)
                depth = len(stack)
                if depth > 32:
                    raise ValueError("EndNote XML 嵌套过深")
                if depth <= 3 and node.tag != ("xml", "records", "record")[depth - 1]:
                    raise ValueError("请使用 EndNote 导出的 XML，预期 xml/records/record 结构")
                if depth > 3 and node.tag in {"record", "records", "xml"}:
                    raise ValueError("EndNote XML 出现嵌套记录")
            else:
                if node.tag == "record":
                    fields = defaultdict(list)
                    checks = []
                    for path, tag in _XML_FIELDS.items():
                        values = node.findall(path)
                        if any(not _inline_only(el) for el in values):
                            if tag == "AB":
                                checks.append("abstract")
                            else:
                                fields["_xml_invalid"].append(path)
                            continue
                        fields[tag].extend(_rich_text(el) for el in values)
                    if keywords:
                        for kw in node.findall("keywords/keyword"):
                            if not _inline_only(kw):
                                fields["_unreadable_keyword"] = ["xml"]
                            else:
                                fields["KW"].append(_rich_text(kw))
                    sources = {s.strip().casefold() for app in node.findall("source-app")
                               for s in (app.get("name", ""), _rich_text(app)) if s.strip()}
                    fields["_xml_checks"] = checks + _xml_types_and_checks(node, sources, fields)
                    if number_checks is not None:
                        # Include skipped entries when checking number uniqueness.
                        number_checks.append(_endnote_number(node, sources, library))
                    yield fields
                    stack[-2].remove(node)
                stack.pop()
    except ET.ParseError as exc:
        raise ValueError(f"EndNote XML 结构异常，请检查第 {exc.position[0]} 行") from exc


_BIB_FIELDS = {
    "title": "TI", "author": "AU", "journal": "JO", "journaltitle": "JF", "booktitle": "T2",
    "abstract": "AB", "year": "PY", "date": "DA", "volume": "VL", "number": "IS", "pages": "SP",
    "doi": "DO", "pmid": "AN", "pmcid": "_pmcid", "url": "UR", "howpublished": "HOW",
    "issue": "_bib_issue", "electronic-issn": "_eissn", "linking-issn": "_lissn", "print-issn": "_pissn",
    "publisher": "PB", "issn": "ISSN", "isbn": "ISBN", "eid": "C7",
}
_BIB_TYPES = {kind.bib: kind.name for kind in REFERENCE_TYPES}
_BIB_TYPES.update(inbook="Book Section", conference="Conference Paper", phdthesis=PHD, mastersthesis=MASTER)
_GREEK_NAMES = ("alpha beta gamma delta epsilon zeta eta theta iota kappa lambda mu "
                "nu xi omicron pi rho sigma tau upsilon phi chi psi omega").split()
_BIB_FORMULA = re.compile(
    r"(?<!\\)(\$|\\\(|\\ensuremath\{)"
    r"((?:[^\W_]|\\(?:mathrm|text)\{[^\W\d_]{1,64}\}|_(?:\{[0-9]{1,16}\}|[0-9])){1,256})"
    r"(\$|\\\)|\})"
)
_BIB_INDEX = re.compile(r"_(?:\{([0-9]+)\}|([0-9]))")


def _bib_formula(match: re.Match[str]) -> str:
    """Preserve simple numeric subscripts in delimited formulas, never bare underscores."""
    start, body, end = match.groups()
    if "_" not in body or end != {"$": "$", r"\(": r"\)", r"\ensuremath{": "}"}[start]:
        return match[0]
    formula = re.sub(r"\\(?:mathrm|text)\{([^\W\d_]+)\}", r"\1", body)
    for sub in _BIB_INDEX.finditer(formula):
        # A detached index can follow a letter outside the delimiters (H$_2$O).
        before = (formula[sub.start() - 1] if sub.start() else
                  match.string[max(0, match.start() - 1):match.start()])
        after = formula[sub.end():sub.end() + 1] or match.string[match.end():match.end() + 1]
        if not before.isalpha() or after.isdigit():
            return match[0]
    return _BIB_INDEX.sub(lambda s: (s[1] or s[2]).translate(_TO_SUB), formula)


def _bib_decoder():
    """Extend this reader's decoder only. Never expand user-defined TeX commands."""
    from pylatexenc.latex2text import LatexNodes2Text, MacroTextSpec, get_default_latex_context_db

    context = get_default_latex_context_db()
    # Dropping a qualifier such as \textbeta can make two distinct titles
    # identical. Register whole command tokens and keep built-in definitions.
    extra = []
    for name, letter in zip(_GREEK_NAMES, "αβγδεζηθικλμνξοπρστυφχψω", strict=True):
        for command, value in (("text" + name, letter), ("up" + name, letter),
                               ("text" + name.title(), letter.upper()), ("Up" + name, letter.upper())):
            if context.get_macro_spec(command) is None:
                extra.append(MacroTextSpec(command, value))
    context.add_context_category("bibliography-greek", macros=extra)
    return LatexNodes2Text(latex_context=context, keep_comments=True)


def _bib_literal(value: str, index: int) -> str:
    """Read one literal, leaving a # inside quotes or braces intact."""
    raw = value.strip()
    if raw.isdecimal():
        return raw
    if len(raw) >= 2 and (raw[0], raw[-1]) in {("{", "}"), ('"', '"')}:
        quoted = raw[0] == '"'
        depth = 0
        # parse_stack=[] keeps BibTeX's concatenation operator and macros.
        # Check that the outer pair delimits the entire value.
        for token in re.finditer(r'\\.|[{}"]', raw[1:-1], re.S):
            c = token[0]
            if c == "{":
                depth += 1
                if depth > 64:
                    raise ValueError(f"BibTeX 第 {index} 条字段嵌套过深")
            elif c == "}":
                depth -= 1
                if depth < 0:
                    break
            elif quoted and c == '"' and not depth:
                break
        else:
            if not depth:
                return raw[1:-1]
    raise ValueError(f"BibTeX 第 {index} 条含未展开的字符串或异常字段，请导出普通文本字段或 RIS")


def _bibtex(text: str, *, keywords: bool = False) -> Iterator[Fields]:
    try:
        from bibtexparser import parse_string
        from bibtexparser.middlewares.names import split_multiple_persons_names
        from bibtexparser.model import DuplicateBlockKeyBlock, Entry, ParsingFailedBlock
        decoder = _bib_decoder()
    except ImportError as exc:
        raise ValueError("导入 .bib 需安装 bibtex 扩展。也可以从软件导出 RIS 再导入。") from exc

    # Do not expand @string macros or run a TeX engine. In particular, a
    # percent sign in DOI or URL is data, not the start of a LaTeX comment.
    library = parse_string(text, parse_stack=[])

    def entries():
        for block in library.blocks:
            # JabRef can save multiple @Article{, ...} entries before keys
            # are generated. Empty keys carry no identity. Preserve file
            # order, but never accept two entries with the same named key.
            if (isinstance(block, DuplicateBlockKeyBlock) and block.key == ""
                    and isinstance(block.ignore_error_block, Entry)):
                block = block.ignore_error_block
            if isinstance(block, ParsingFailedBlock):
                raise ValueError("BibTeX 有损坏的条目、重复键或重复字段。请修正后导入。")
            if isinstance(block, Entry):
                yield block

    def plain(value: str) -> str:
        if "_" in value and ("$" in value or "\\" in value):
            value = _BIB_FORMULA.sub(_bib_formula, value)
        if (literal := read_escaped_text(value)) is not None:
            return literal.strip()
        value = re.sub(r"\\textsubscript\{([0-9]+)\}", lambda m: m[1].translate(_TO_SUB), value)
        value = re.sub(r"\\textsuperscript\{([+\-−]?[0-9]+)\}",
                       lambda m: superscript_digits(m[1]), value)
        value = value.replace(r"\textbraceleft{}", r"\{").replace(r"\textbraceright{}", r"\}")
        value = value.replace(r"\textasciicircum{}", "^")
        return decoder.latex_to_text(value).strip()

    for index, entry in enumerate(entries(), 1):
        fields = defaultdict(list)
        entry_type = entry.entry_type.lower()
        kind = _BIB_TYPES.get(entry_type, "Generic")
        thesis = BY_TYPE.get(kind.casefold()) == THESIS
        fields["type"].append(kind)
        for field in entry.fields:
            key = field.key.lower()
            if keywords and key == "keywords":
                try:
                    fields["KW"].append(plain(_bib_literal(field.value, index)))
                except (ValueError, RecursionError):
                    # A macro in an optional tag must not lose the record.
                    fields["_unreadable_keyword"] = ["bibtex"]
                continue
            tag = _BIB_FIELDS.get(key)
            if key == "type" and (thesis or entry_type == "misc"):
                tag = "M3"
            if key in ("school", "institution") and thesis:
                tag = key.upper()
            if not tag:
                continue
            if tag in fields:
                raise ValueError(f"BibTeX 第 {index} 条含重复的书目字段")
            raw = _bib_literal(field.value, index)
            if tag == "AU":
                for name in split_multiple_persons_names(raw):
                    if name.startswith("{") and name.endswith("}"):
                        literal = plain(name[1:-1])
                        fields[tag].append(literal.replace(",", ",,", 1) if "," in literal else literal + ",")
                    elif name.count(",") == 2:
                        family, suffix, given = (plain(part.strip()) for part in name.split(","))
                        fields[tag].append(f"{family}, {given}, {suffix}")
                    else:
                        fields[tag].append(plain(name))
            elif tag in {"DO", "UR"}:
                fields[tag].append(re.sub(r"\\([%_#&$])", r"\1", raw))
            elif tag == "AN":
                if raw:
                    fields[tag].append("PMID: " + raw)
            elif tag == "SP":
                fields[tag].append(plain(raw).replace("--", "-"))
            elif tag == "HOW":
                # Some registries publish the site itself as the container.
                # Allow a bare site name as text only, never a path, query,
                # credential, IP address or an attachment link.
                if re.fullmatch(r"https?://[a-z0-9][a-z0-9-]{0,62}\.[a-z]{2,24}/?", raw, re.I | re.ASCII):
                    fields[tag].append(raw)
                elif not re.search(r"(?i)://|^[A-Z]:|^[/\\~]|\\(?:url|href)\b", raw.strip()):
                    text_value = plain(raw)
                    if not re.search(r"(?i)://|^[A-Z]:|^[/\\~]", text_value):
                        fields[tag].append(text_value)
            else:
                fields[tag].append(plain(raw))
        # JabRef's MEDLINE importer can store these in separate BibTeX
        # fields. Keep number authoritative when issue is a different label.
        if fields.get("_bib_issue") and (entry_type == "article" or fields.get("JO") or fields.get("JF")):
            if not fields.get("IS"):
                fields["IS"] = fields["_bib_issue"]
            elif fields["IS"] != fields["_bib_issue"]:
                fields["_bib_checks"].append("issue")
        for key in ("_eissn", "_lissn", "_pissn"):
            if key in fields:
                fields["ISSN"].extend(fields[key])
        if entry_type == "misc" and any(t.casefold() == "thesis" for t in fields.get("M3", ())):
            fields["type"] = [THESIS.name]
        # Some readers move work-type into howpublished and independently
        # set the degree in the entry type. Preserve both for comparison.
        if thesis and thesis_degrees(fields.get("HOW", ())):
            fields["M3"].extend(fields.pop("HOW"))
        yield fields


_SINGLE_FIELDS = {
    "type": "文献类型", "PY": "年份", "Y1": "日期", "DA": "日期",
    "VL": "卷", "IS": "期", "SP": "页码", "EP": "结束页", "C7": "文章编号",
    "JF": "期刊", "JO": "期刊", "T2": "来源", "JA": "期刊缩写", "PB": "出版者",
}


def _accessions(databases: list[str], values: list[str]) -> tuple[set[str], bool]:
    """An unlabelled number needs an unambiguous database, regardless of field order."""
    sources = {s.casefold() for s in databases}
    pubmed = bool(sources & _PMID_SOURCES)
    ambiguous = bool(sources - _PMID_SOURCES)
    pmids = set()
    review = False
    for value in values:
        if match := _PMID.fullmatch(value):
            pmids.add(match[1])
        elif re.match(r"^(?:PMID\b|MEDLINE\s*:)", value, re.I):
            raise ValueError("PMID 格式异常")
        elif pubmed and value[0].isdigit():
            if not ambiguous and re.fullmatch(r"[1-9][0-9]{0,8}", value):
                pmids.add(value)
            else:
                review = True
    return pmids, review


def _record(fields: Fields, source: str, number: int, row_type: type[_Row]) -> tuple[_Row, list[str], bool]:
    if invalid := fields.get("_xml_invalid"):
        raise ValueError(f"XML 的 {invalid[0]} 含无法识别的嵌套字段，请核对后重新导出")

    def values(tag):
        return [s.strip() for s in fields.get(tag, ()) if s.strip()]

    def first(*tags):
        selected = ""
        for tag in tags:
            if available := values(tag):
                # Inspect repetitions even in lower-priority fields. Print
                # year and online date, for instance, can legitimately differ.
                if tag in _SINGLE_FIELDS and len(set(available)) > 1:
                    raise ValueError(f"同一条目的{_SINGLE_FIELDS[tag]}字段有多个不同值，请核对后重新导出")
                selected = selected or available[0]
        return selected

    titles = set(values("TI") + values("T1"))
    if len(titles) != 1:
        raise ValueError("缺少题名或同一条目有多个不同题名")
    urls = values("UR")
    url_only = []
    dois = {norm_doi(v) for v in values("DO")}
    linked_dois = {norm_doi(s) for s in urls if re.match(r"^https?://(?:dx\.)?doi\.org/", s, re.I | re.ASCII)}
    if "" in dois:
        raise ValueError("DOI 字段格式异常")
    if "" in linked_dois:
        raise ValueError("DOI 网址格式异常")
    if len(dois) > 1 or len(linked_dois) > 1:
        raise ValueError("同一条目有多个不同 DOI")
    if dois and linked_dois and dois != linked_dois:
        raise ValueError("DOI 字段与 DOI 网址中的编号不同，请对照原始书目核对")
    doi = next(iter(dois or linked_dois), "")
    if doi and not dois:
        url_only.append("doi")
    pmids, check_accession = _accessions(values("DB"), values("AN"))
    linked_pmids = {match[1] for s in urls if (match := _PUBMED_LINK.fullmatch(s))}
    if len(pmids) > 1 or len(linked_pmids) > 1:
        raise ValueError("同一条目有多个不同 PMID")
    if pmids and linked_pmids and pmids != linked_pmids:
        raise ValueError("PMID 字段与 PubMed 网址中的编号不同，请对照原始书目核对")
    pmid = next(iter(pmids or linked_pmids), "")
    if pmid and not pmids:
        url_only.append("pmid")
    # A date spanning two years is useful for discovery, but must not
    # compare equal to a single year or generate a single-year citation.
    years = dict.fromkeys(m[0] for m in re.finditer(r"(?<![0-9])[12][0-9]{3}(?![0-9])", first("PY", "Y1", "DA")))
    pages, end = first("SP"), first("EP")
    if end:
        # Some RIS writers put the entire range in SP and repeat the end
        # in EP. Never manufacture a third endpoint or treat EP as SP.
        _, embedded_end = split_page_range(pages)
        if not known_locator(pages):
            fields["_ris_checks"].append("end_only")
        elif embedded_end:
            if embedded_end != end:
                fields["_ris_checks"].append("page_conflict")
        elif (not known_locator(end) or re.search(r"[,;–—−-]", pages)
              or re.search(r"[,;–—−-]", end)):
            fields["_ris_checks"].append("page_conflict")
        else:
            pages += "-" + end
    kind = first("type") or _RIS_TYPES.get(first("TY").upper(), "Generic")
    publisher = first("PB")
    if BY_TYPE.get(kind.casefold()) == THESIS:
        degrees = thesis_degrees([kind, *values("M3")])
        if len(degrees) > 1:
            raise ValueError("同一条目的学位类型互相矛盾，请核对后重新导出")
        kind = next(iter(degrees), THESIS.name)
        schools = set(values("SCHOOL") + values("INSTITUTION"))
        if len(schools) > 1:
            raise ValueError("学位论文的学校与机构字段不同，请核对后重新导出")
        publisher = publisher or next(iter(schools), "")
    serials = values("ISSN") + values("ISBN")
    if kind.casefold() not in {"report", "patent"}:
        serials += values("SN")
    electronic = kind.casefold() in {"journal article", "electronic article"}
    data = dict(title=titles.pop(), doi=doi, pmid=pmid, authors=values("AU") or values("A1"),
                journal=first("JF", "JO", "T2", "JA", "HOW"), year="/".join(years),
                volume=first("VL"), issue=first("IS"), pages=pages, publication_types=[kind],
                publisher=publisher, standard_numbers=standard_numbers(serials),
                article_number=article_number(first("C7")) if electronic else "")
    if source == "pubmed_nbib":
        pmid, pmcid, links = pubmed_identifiers(fields)
        data.update(pmid=pmid, pmcid=pmcid, publication_types=values("_pub_types"))
        if row_type is BibliographyRow:
            data["notice_labels"] = tuple(
                RELATED_WORK[link["type"]] + (" PMID " + link["pmid"] if "pmid" in link else "待查")
                + (" DOI " + link["related_doi"] if "related_doi" in link else "") for link in links)
        else:
            data["source_notices"] = links
    elif source == "bibtex" and fields.get("_pmcid"):
        if not valid_pmcid(fields["_pmcid"][0]):
            raise ValueError("BibTeX 的 PMCID 格式异常")
        data["pmcid"] = fields["_pmcid"][0].upper()
    if row_type is BibliographyRow:
        data.update(position=number)
    else:
        url = doi_url(doi) or (f"https://pubmed.ncbi.nlm.nih.gov/{pmid}/" if pmid else "")
        data.update(url=url, abstract=first("AB", "N2"), source_ids=[f"{source}:{number}"])
    return row_type(**data), url_only, check_accession


_READERS = {".ris": ("ris", _ris), ".xml": ("endnote_xml", _endnote), ".nbib": ("pubmed_nbib", pubmed_text),
            ".enw": ("endnote_tagged", _endnote_tagged), ".bib": ("bibtex", _bibtex)}
LIBRARY_SUFFIXES = (*_READERS, ".txt")


def _text_format(text: str) -> str:
    # Only typed record starts on the first nonempty line are supported.
    if re.match(r"\s*%0[ \t]+\S", text):
        return ".enw"
    if re.match(r"\s*TY {1,2}-[ \t]+\S", text):
        return ".ris"
    if re.match(r"\s*PMID- +\S", text):
        return ".nbib"
    raise ValueError("请选择以 %0 开头的 EndNote 标签文本、以 TY  - 开头的 RIS 或以 PMID- 开头的 PubMed 文本。")


def _conflicting_authors(fields: Fields) -> bool:
    def names(key):
        return [unicodedata.normalize("NFC", " ".join(v.split())) for v in fields.get(key, ()) if v.strip()]

    return bool((au := names("AU")) and (a1 := names("A1")) and au != a1)


def _title_digest(text: str) -> bytes:
    """Ephemeral lookup for skipped rows. Never persist rejected titles or URLs."""
    title = " ".join(unicodedata.normalize("NFC", text).split())
    return hashlib.sha256(title.encode("utf-8")).digest()


def read_library(path: Path, *, endnote_numbers: list[str] | None = None,
                 skipped_titles: dict[bytes, int] | None = None) -> tuple[list[Record], dict, list[dict]]:
    """Return just the bibliographic allowlist. Issues contain row numbers, no personal data."""
    return _read_library(path, MAX_LIBRARY_BYTES, MAX_ENTRIES, Record, endnote_numbers, skipped_titles)


def read_for_check(path: Path, *, endnote_numbers: list[str] | None = None,
                   skipped_titles: dict[bytes, int] | None = None,
                   search_fields: SearchFields | None = None) -> tuple[list[BibliographyRow], dict, list[dict]]:
    """Parse with the same rules as ordinary import, retaining only the fields used to compare."""
    return _read_library(path, MAX_LIBRARY_BYTES, MAX_ENTRIES, BibliographyRow, endnote_numbers, skipped_titles,
                         search_fields=search_fields)


def _read_library(path: Path, remaining_bytes: int, remaining_entries: int, row_type: type[_Row],
                  endnote_numbers: list[str] | None = None,
                  skipped_titles: dict[bytes, int] | None = None, *, file_no: int = 1,
                  keyword_hints: LibraryKeywordHints | None = None,
                  search_fields: SearchFields | None = None) -> tuple[list[_Row], dict, list[dict]]:
    suffix = path.suffix.lower()
    if suffix not in LIBRARY_SUFFIXES:
        raise ValueError("请选择 PubMed NBIB、EndNote XML、ENW、RIS 或 BibTeX 导出文件，不能直接打开 .enl 文献库")
    if endnote_numbers is not None and (suffix != ".xml" or endnote_numbers):
        raise ValueError("生成临时引文需要从当前 EndNote 文献库重新导出的 XML")
    if not path.is_file():
        raise ValueError("文献管理软件导出文件不存在")
    raw = read_bounded(path, remaining_bytes, "本次导入的书目文件合计超过 64 MiB，请分批导入",
                       changed="书目文件在读取期间大小发生变化，请重新导入")
    try:
        text = raw.decode("utf-16" if raw.startswith((b"\xff\xfe", b"\xfe\xff")) else "utf-8-sig")
    except UnicodeError as exc:
        raise ValueError("书目文件编码异常，请另存为 UTF-8 或带 BOM 的 UTF-16") from exc
    name, parser = _READERS[_text_format(text) if suffix == ".txt" else suffix]
    info = {"format": name, "sha256": hashlib.sha256(raw).hexdigest(), "entries": 0, "bytes": len(raw)}
    del raw
    if "\x00" in text:
        raise ValueError("书目文件含空字符，请核对编码并重新导出")
    records, issues = [], []
    info["doi_url_only_rows"] = []
    checks: list[tuple[str, str]] = []
    keywords = keyword_hints is not None or search_fields is not None
    entries = (_endnote(text, checks, keywords=keywords) if endnote_numbers is not None
               else parser(text, keywords=keywords))
    for number, fields in enumerate(entries, 1):
        if number > remaining_entries:
            raise ValueError("单次导入最多 100000 条书目，请分批导出")
        info["entries"] = number
        try:
            record, url_only, check_accession = _record(fields, name, number, row_type)
        except ValueError as exc:
            issues.append({"文件内序号": number, "未导入原因": str(exc)})
            if skipped_titles is not None:
                titles = {s.strip() for tag in ("TI", "T1") for s in fields.get(tag, ()) if s.strip()}
                if len(titles) == 1:
                    key = _title_digest(titles.pop())
                    skipped_titles[key] = 0 if key in skipped_titles else number
            continue
        records.append(record)
        if search_fields is not None:
            search_fields.observe(number, fields, xml=name in ("endnote_xml", "pubmed_nbib"))
        if keyword_hints is not None:
            try:
                keyword_hints.observe(file_no, number, fields.get("KW", []))
            except (ValueError, RecursionError):
                # A private field must not enter the error report or change import counts.
                fields["_unreadable_keyword"] = [name]
            if fields.get("_unreadable_keyword"):
                info.setdefault("keyword_review_rows", {}).setdefault("unreadable", []).append(number)
        if check_accession:
            info.setdefault("identifier_review_rows", {}).setdefault("accession", []).append(number)
        for check in fields.get("_xml_checks", ()):
            info.setdefault("xml_review_rows", {}).setdefault(check, []).append(number)
        for check in fields.get("_ris_checks", ()):
            info.setdefault("ris_review_rows", {}).setdefault(check, []).append(number)
        for check in fields.get("_bib_checks", ()):
            info.setdefault("bibtex_review_rows", {}).setdefault(check, []).append(number)
        if name == "ris" and fields.get("A1") and _conflicting_authors(fields):
            info.setdefault("ris_review_rows", {}).setdefault("authors", []).append(number)
        for key in url_only:
            info.setdefault(f"{key}_url_only_rows", []).append(number)
    if not records:
        reason = issues[0]["未导入原因"] if issues else "文件中没有条目"
        raise ValueError(f"没有可导入的书目。{reason}")
    if endnote_numbers is not None:
        counts = Counter(n for n, _ in checks if n)
        problems = defaultdict(list)
        for i, (n, issue) in enumerate(checks, 1):
            if issue:
                problems[issue].append(i)
            if n and counts[n] > 1:
                problems["duplicate"].append(i)
        if problems:
            info["endnote_number_issues"] = dict(problems)
        elif not issues and len(checks) == len(records):
            # A partial list could shift all citations after a skipped entry.
            endnote_numbers.extend(n for n, _ in checks)
    info.update(imported=len(records), skipped=len(issues))
    return records, info, issues


def read_libraries(paths: list[Path], *,
                   keyword_hints: LibraryKeywordHints | None = None) -> tuple[list[Record], dict, list[dict]]:
    """Keep a single file's identifiers stable. Share the import budget across a batch."""
    if not paths:
        raise ValueError("请至少指定一份书目文件")
    if len(paths) == 1:
        return _read_library(paths[0], MAX_LIBRARY_BYTES, MAX_ENTRIES, Record, keyword_hints=keyword_hints)
    records, files, issues = [], [], []
    entries = size = 0
    seen = {}
    for index, path in enumerate(paths, 1):
        try:
            rows, info, errors = _read_library(path, MAX_LIBRARY_BYTES - size, MAX_ENTRIES - entries, Record,
                                              file_no=index, keyword_hints=keyword_hints)
        except ValueError as exc:
            raise ValueError(f"第 {index} 份书目无法导入。{exc}") from exc
        size += info["bytes"]
        entries += info["entries"]
        info["index"] = index
        first = seen.setdefault(info["sha256"], index)
        if first != index:
            info["duplicate_of"] = first
        files.append(info)
        for record in rows:
            source, number = record.source_ids[0].split(":")
            record.source_ids = [f"{source}:{index}:{number}"]
        records.extend(rows)
        issues.extend({"文件序号": index, **issue} for issue in errors)
    return records, {"format": "library_batch", "files": files, "entries": entries, "bytes": size,
                     "imported": len(records), "skipped": len(issues)}, issues
