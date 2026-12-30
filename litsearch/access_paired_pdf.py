"""Additional identity checks for an original PDF already bound to PMC XML and inventory."""
from __future__ import annotations

import re
from datetime import date
from io import BytesIO

from .core import norm_doi
from .models import Record
from .pdf_identity import PDF_ISSUES, _front_matter_issue, checked_first_page, pdf_identity_issue

_SYMBOLS = {"a": "α", "b": "β"}
_ROMAN = str.maketrans({v: k for k, v in _SYMBOLS.items()})
_LIGATURES = str.maketrans({"ﬁ": "fi", "ﬂ": "fl"})


def _symbol_runs(page, first: str, start: int, stop: int) -> str:
    """Interpret only single-letter runs from this embedded math font in the heading."""
    parts = []
    length = 0

    def inspect(text, _cm, _tm, font, _size):
        nonlocal length
        base = (font or {}).get("/BaseFont", "")
        if (start <= length < stop and text.strip() and re.fullmatch(r"/[A-Z]{6}\+AdvPSMP13", base)):
            if (font.get("/Subtype") != "/Type1" or font.get("/Encoding") != "/WinAnsiEncoding"
                    or "/ToUnicode" in font or "/FontDescriptor" not in font
                    or font["/FontDescriptor"].get("/FontName") != base
                    or not re.fullmatch(" ?[ab]", text) or length + len(text) > stop):
                raise ValueError("unconfirmed title symbol")
            text = text[:-1] + _SYMBOLS[text[-1]]
        parts.append(text)
        length += len(text)

    try:
        original = page.extract_text(visitor_text=inspect)
    except ValueError:
        return ""
    if original != first or length != len(first):
        return ""
    return "".join(parts)[start:stop]


def _symbol_heading(record: Record, meta: dict, page, first: str, other: str) -> bool:
    """Require the original Greek title in the metadata and two matching printed readings."""
    doi = norm_doi(record.doi)
    if (not re.fullmatch(r"10\.1016/j\.[a-z0-9]+\.[0-9.]+[0-9]", doi)
            or not any(c in record.title for c in _SYMBOLS.values())
            or not record.journal or not record.pages or not record.volume or not record.year
            or not record.authors or record.authors[0].count(", ") != 1):
        return False
    family, given = record.authors[0].split(", ")
    author = given + " " + family
    subject = f"{record.journal}, {record.volume} ({record.year}) {record.pages}. doi:{doi}"
    if (not family or not given or meta.get("/Author") != author or meta.get("/doi") != doi
            or meta.get("/Subject") != subject or not isinstance(meta.get("/Title"), str)):
        return False
    # Some files store the UTF-8 bytes as a Latin-1 string. Require an exact reversible match.
    if meta["/Title"] != record.title:
        try:
            if meta["/Title"].encode("latin-1") != record.title.encode("utf-8"):
                return False
        except UnicodeError:
            return False

    pattern = re.compile(r"\AOriginal article\r?\n(.{1,1000}?)\r?\n" + re.escape(author) + r"(?=[,\s])", re.S)
    for text, glyphs in ((first, True), (other, False)):
        if (not text or len(text) > 50_000 or "[[PAGE " in text or not (match := pattern.match(text))
                or len(re.findall(r"(?i)10\.[0-9]{4,9}(?:/|%2f)", text)) != 1):
            return False
        start, stop = match.span(1)
        printed = _symbol_runs(page, first, start, stop) if glyphs else match[1]
        title = " ".join(printed.translate(_LIGATURES).split())
        if glyphs:
            # pypdf may add a small gap when the font switches inside a word.
            title = re.sub(r"(?<=[a-zA-Z-]) (?=[αβ])", "", title)
            if title != record.title or printed == match[1]:
                return False
        elif title != record.title.translate(_ROMAN):
            return False
        # Only the comparison string changes. Preserve every other character and recheck the DOI.
        if pdf_identity_issue(record, text[:start] + record.title + text[stop:], require_unique_doi=True):
            return False
    return True


def _brief_report(record: Record, first: str, last: str) -> bool:
    """Only microPublication's own complete, final citation can identify a byline-checked brief."""
    doi = norm_doi(record.doi)
    if (not re.fullmatch(r"10\.17912/micropub\.biology\.[0-9]{6}", doi)
            or record.journal.casefold() != "micropublication biology" or "2578-9430" not in record.standard_numbers
            or not re.fullmatch("20[0-9]{2}", record.year) or record.volume != record.year
            or not 2 <= len(record.authors) <= 8 or len(set(record.authors)) != len(record.authors)
            or not record.title or not first or not last or max(len(first), len(last)) > 50_000
            or "[[PAGE " in first or "[[PAGE " in last or _front_matter_issue(last)
            or pdf_identity_issue(record, first, require_unique_doi=True) != PDF_ISSUES["identifier"]):
        return False
    ids = re.compile(r"(?i)10\.[0-9]{4,9}(?:/|%2f)\S+")
    if (ids.search(first) or ids.findall(last) != [doi] or last.lower().count("citation:") != 1
            or not re.search(r"(?m)^Citation: ", last)
            or re.search(r"(?im)^(?:references?|bibliography)\s*$", last)):
        return False
    stamp = re.search(r"(?m)^([0-9]{1,2})/([0-9]{1,2})/" + record.year + r" - Open Access\s*\Z", first)
    if not stamp or not re.search(r"(?m)^Abstract\r?$", first[:2000]):
        return False
    try:
        date(int(record.year), int(stamp[1]), int(stamp[2]))
    except ValueError:
        return False
    authors = []
    for person in record.authors:
        m = re.fullmatch(r"([A-Z][a-z]+) ([A-Z]{1,3})", person)
        if not m:
            return False
        given = " ".join(ch + r"(?:[a-z]+|\.)" for ch in m[2])
        authors.append(given + " " + m[1] + r" ?[1-9]\*?")
    byline = r" ?, ".join(authors) + r"§ 1"
    title = record.title.removesuffix(".")
    if not re.match(re.escape(title) + r"\.? " + byline, " ".join(first.split())):
        return False
    citation = f"Citation: {', '.join(record.authors)}. {record.year}. {title}."
    ending = f"microPublication Biology. {doi} {stamp[0].strip()}"
    return any(" ".join(last.split()).endswith(citation + gap + ending) for gap in (" ", " . "))


def _bounded(document, index: int) -> str:
    page = document[index]
    try:
        if page.get_rotation():
            raise ValueError("unexpected rotation")
        text = page.get_textpage()
        try:
            return text.get_text_bounded()
        finally:
            text.close()
    finally:
        page.close()


def paired_heading(raw: bytes, record: Record, *, brief: bool = False) -> bool:
    """Fail closed if the independent reader or either printed reading is unavailable."""
    doi = norm_doi(record.doi)
    if brief:
        if not doi.startswith("10.17912/micropub.biology."):
            return False
    elif not doi.startswith("10.1016/j.") or not any(c in record.title for c in _SYMBOLS.values()):
        return False
    try:
        import pypdfium2 as pdfium
        from pypdf import PdfReader

        reader = PdfReader(BytesIO(raw))
        if reader.is_encrypted or len(reader.pages) < 2:
            return False
        first = checked_first_page(reader, reader.pages[0])
        with pdfium.PdfDocument(raw) as document:
            if len(document) != len(reader.pages):
                return False
            other = _bounded(document, 0)
            if brief:
                last = checked_first_page(reader, reader.pages[-1])
                independent = _bounded(document, len(document) - 1)
                return (_brief_report(record, first, last) and _brief_report(record, other, independent)
                        and last.strip().splitlines()[-1] == independent.strip().splitlines()[-1])
            return _symbol_heading(record, reader.metadata or {}, reader.pages[0], first, other)
    except Exception:
        return False
