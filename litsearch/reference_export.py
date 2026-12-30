"""Write reviewed bibliographies without sending papers or accessing a personal library."""
from __future__ import annotations

import hashlib
import re
import xml.etree.ElementTree as ET
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

from .core import article_number, doi_url, norm_doi, standard_numbers
from .outputs import _atomic_text_writer
from .reference_types import (
    ARTICLE, BY_TYPE, CHAPTER, GENERIC, MASTER, PAPER, PHD, PROCEEDINGS, THESIS, ReferenceType, thesis_degrees,
)
from .reference_types import REFERENCE_TYPES as REFERENCE_TYPES

REFERENCE_FILES = ("review_references.xml", "review_references.ris", "review_references.bib")
_XML_OPEN = '<?xml version="1.0" encoding="UTF-8"?>\n<xml><records>\n'
_XML_CLOSE = "</records></xml>\n"
_TEXT_CONTROL = re.compile(r"[\s\x00-\x1f\x7f-\x9f\ud800-\udfff\ufffe\uffff]+")
_RANGE = re.compile(r"([A-Za-z]*\d+[A-Za-z]?)\s*(?:--?|[–−])\s*([A-Za-z]*\d+[A-Za-z]?)")
_TEX = str.maketrans({
    # Some readers count even backslash-escaped braces when delimiting a
    # field. Use balanced macros so a lone brace cannot swallow the next item.
    "\\": r"\textbackslash{}", "{": r"\textbraceleft{}", "}": r"\textbraceright{}",
    "&": r"\&", "%": r"\%", "$": r"\$",
    "_": r"\_", "#": r"\#", "^": r"\textasciicircum{}", "~": r"\textasciitilde{}",
})
_UNESCAPE = {literal: chr(char) for char, literal in _TEX.items()}
_ESCAPED = re.compile("|".join(re.escape(s) for s in _UNESCAPE))


def split_page_range(value: str) -> tuple[str, str]:
    """Split a single printed range only. Preserve lists and electronic locators."""
    match = _RANGE.fullmatch(value)
    return match.groups() if match else (value, "")


def read_escaped_text(text: str) -> str | None:
    """Undo our literal escapes without altering -- in titles or math-like text."""
    if text.startswith("{") and text.endswith("}"):
        text = text[1:-1]
    if re.search(r"[{}\\]", _ESCAPED.sub("", text)):
        return None  # Other TeX notation needs a general decoder.
    return _ESCAPED.sub(lambda match: _UNESCAPE[match[0]], text)


def _plain(value: str) -> str:
    return _TEXT_CONTROL.sub(" ", value).strip()


def _type(item: dict) -> ReferenceType:
    types = {v.strip().casefold() for v in item.get("publication_types", ()) if v.strip()}
    found = {BY_TYPE[t] for t in types if t in BY_TYPE}
    if len(found) == 1:
        return found.pop()
    if not types and item.get("journal") and (item.get("volume") or item.get("issue")):
        return ARTICLE
    return GENERIC


def _authors(item: dict):
    """EndNote uses family, given, suffix. BibTeX uses family, suffix, given."""
    names = item.get("authors", [])
    parts = item.get("author_parts") or []
    for index, name in enumerate(names):
        person = parts[index] if len(parts) == len(names) else {}
        family, given, suffix, group = (_plain(person.get(k, "")) for k in ("family", "given", "suffix", "literal"))
        raw = _plain(name)
        if family:
            en = f"{family}, {given}" if given or suffix else family
            bib = f"{family}, {suffix}, {given}" if suffix else en
            yield en + (", " + suffix if suffix else ""), bib.translate(_TEX)
        elif group or raw.endswith(",") or ",," in raw:
            group = group or raw.rstrip(",").replace(",,", ",", 1)
            if group:
                en = group.replace(",", ",,", 1) if "," in group else group + ","
                yield en, "{" + group.translate(_TEX) + "}"
        elif raw:
            bib = raw.translate(_TEX)
            if bib.count(",") == 2:
                last, first, suffix = (p.strip() for p in bib.split(","))
                bib = f"{last}, {suffix}, {first}"
            elif re.search(r"\band\b", raw, re.I):
                bib = "{" + bib + "}"
            yield raw, bib


@dataclass
class _Reference:
    kind: ReferenceType
    key: str
    title: str
    names: list[tuple[str, str]]
    year: str
    container: str
    volume: str
    issue: str
    pages: str
    doi: str
    pmid: str
    url: str
    publisher: str
    article_number: str
    standard_numbers: list[str]
    degree: str

    @classmethod
    def from_approved(cls, item: dict, seen: Counter):
        doi = norm_doi(item.get("doi"))
        pmid = item.get("pmid", "")
        if not re.fullmatch(r"[1-9][0-9]{0,8}", pmid):
            pmid = ""
        identity = "doi:" + doi if doi else "pmid:" + pmid if pmid else item["record_key"]
        label = "LS" + hashlib.sha256(identity.encode()).hexdigest()[:16].upper()
        seen[label] += 1
        if seen[label] > 1:
            label += f"X{seen[label]}"
        url = doi_url(doi) or (f"https://pubmed.ncbi.nlm.nih.gov/{pmid}/" if pmid else "")
        kind = _type(item)
        degrees = thesis_degrees(item.get("publication_types", ())) if kind == THESIS else set()
        return cls(kind, label, _plain(item["title"]), list(_authors(item)),
                   *(_plain(item.get(k, "")) for k in ("year", "journal", "volume", "issue", "pages")),
                   doi, pmid, url, _plain(item.get("publisher", "")),
                   article_number(item.get("article_number")) if kind == ARTICLE else "",
                   standard_numbers(item.get("standard_numbers") or ()), degrees.pop() if len(degrees) == 1 else "")

    def endnote(self) -> str:
        def field(parent, tag, value):
            if value:
                ET.SubElement(parent, tag).text = value

        rec = ET.Element("record")
        ET.SubElement(rec, "ref-type", name=self.kind.name).text = self.kind.number
        if self.names:
            authors = ET.SubElement(ET.SubElement(rec, "contributors"), "authors")
            for name, _ in self.names:
                field(authors, "author", name)
        titles = ET.SubElement(rec, "titles")
        field(titles, "title", self.title)
        field(titles, "secondary-title", self.container)
        if self.kind == ARTICLE and self.container:
            field(ET.SubElement(rec, "periodical"), "full-title", self.container)
        field(rec, "pages", self.pages)
        field(rec, "volume", self.volume)
        field(rec, "number", self.issue)
        if self.year:
            field(ET.SubElement(rec, "dates"), "year", self.year)
        field(rec, "publisher", self.publisher)
        field(rec, "work-type", self.degree)
        field(rec, "isbn", "; ".join(self.standard_numbers))
        if self.pmid:
            field(rec, "accession-num", "PMID: " + self.pmid)
        field(rec, "electronic-resource-num", self.doi)
        field(rec, "label", self.key)
        if self.url:
            field(ET.SubElement(ET.SubElement(rec, "urls"), "web-urls"), "url", self.url)
        field(rec, "custom7", self.article_number)
        return ET.tostring(rec, encoding="unicode")

    def ris(self) -> str:
        start, end = split_page_range(self.pages)
        fields = [
            ("TY", self.kind.ris), ("ID", self.key), ("TI", self.title),
            *(("AU", en) for en, _ in self.names), ("PY", self.year),
            ("JO" if self.kind == ARTICLE else "T2", self.container),
            # Some readers reuse the issue slot for C7, or only retain the
            # last SN tag. Prefer the real issue and keep alternate editions.
            ("VL", self.volume), ("C7", self.article_number), ("IS", self.issue), ("SP", start), ("EP", end),
            ("PB", self.publisher), ("M3", self.degree), ("SN", "; ".join(self.standard_numbers)),
            ("DO", self.doi), ("AN", "PMID: " + self.pmid if self.pmid else ""), ("UR", self.url),
        ]
        return "".join(f"{tag}  - {value}\n" for tag, value in fields if value) + "ER  - \n\n"

    def bibtex(self) -> str:
        # Classic BibTeX distinguishes doctoral and master's theses. Preserve
        # an unspecified degree in a portable misc entry with a type field.
        entry = self.kind.bib
        if self.kind == THESIS:
            entry = {MASTER: "mastersthesis", PHD: "phdthesis"}.get(self.degree, "misc")
        issn, isbn = [], []
        for number in self.standard_numbers:
            (issn if len(re.sub(r"[\s-]", "", number)) == 8 else isbn).append(number)
        fields = {
            "title": "{" + self.title.translate(_TEX) + "}",
            "author": " and ".join(bib for _, bib in self.names),
            "year": self.year.translate(_TEX),
            ("journal" if self.kind == ARTICLE else "booktitle" if self.kind in (CHAPTER, PAPER, PROCEEDINGS)
             else "howpublished"): self.container.translate(_TEX),
            "volume": self.volume.translate(_TEX),
            "number": self.issue.translate(_TEX),
            ("school" if self.degree else "publisher"): self.publisher.translate(_TEX),
            "type": THESIS.name if self.kind == THESIS and not self.degree else "",
            "issn": "; ".join(issn),
            "isbn": "; ".join(isbn),
            "eid": self.article_number,
            "pages": _RANGE.sub(r"\1--\2", self.pages, 1).translate(_TEX) if _RANGE.fullmatch(self.pages)
                     else self.pages.translate(_TEX),
            # Identifiers are verbatim fields in bibliography managers. Keep
            # punctuation literal. For TeX control syntax use the encoded URL.
            "doi": self.doi if not re.search(r"[{}\\^]", self.doi) else "",
            "pmid": self.pmid,
            "url": self.url,
        }
        body = ",\n".join(f"  {tag} = {{{value}}}" for tag, value in fields.items() if value)
        return f"@{entry}{{{self.key},\n{body}\n}}\n\n"


def verify_endnote_rows(original: Path, approved: list[dict], expected_sha256: str) -> None:
    """Recreate each line in memory and bind it to the exact XML parsed for this check."""
    seen = Counter()
    checksum = hashlib.sha256()
    with original.open("rb") as stream:
        def matches(text: str) -> bool:
            raw = text.encode("utf-8")
            checksum.update(raw)
            return stream.read(len(raw)) == raw

        if not matches(_XML_OPEN):
            raise ValueError("原书目的格式与本版本不符，请使用生成原文件的版本核对")
        for pos, item in enumerate(approved, 1):
            try:
                line = _Reference.from_approved(item, seen).endnote() + "\n"
            except (AttributeError, KeyError, TypeError, ValueError) as exc:
                raise ValueError(f"审核通过清单第 {pos} 条的书目字段不完整") from exc
            if not matches(line):
                raise ValueError(f"原书目第 {pos} 条与审核通过清单不一致，请核对运行目录和导出版本")
        if not matches(_XML_CLOSE) or stream.read(1) or checksum.hexdigest() != expected_sha256:
            raise ValueError("原书目与审核通过清单不一致，请重新选择完整的运行目录")


def write_references(out: Path, approved: list[dict]) -> None:
    xml_file, ris_file, bib_file = (out / name for name in REFERENCE_FILES)
    seen = Counter()
    with (_atomic_text_writer(xml_file, newline="\n") as xml,
          _atomic_text_writer(ris_file, newline="\r\n") as ris,
          _atomic_text_writer(bib_file, newline="\n") as bib):
        xml.write(_XML_OPEN)
        for item in approved:
            entry = _Reference.from_approved(item, seen)
            xml.write(entry.endnote() + "\n")
            ris.write(entry.ris())
            bib.write(entry.bibtex())
        xml.write(_XML_CLOSE)
