"""Shared names for explicit bibliographic work types and exchange formats."""
from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass


@dataclass(frozen=True)
class ReferenceType:
    name: str
    number: str
    ris: str
    bib: str
    types: tuple[str, ...]


ARTICLE = ReferenceType("Journal Article", "17", "JOUR", "article",
                        ("journal-article", "journal article", "electronic article"))
CHAPTER = ReferenceType("Book Section", "5", "CHAP", "incollection",
                        ("book-chapter", "book-section", "book section", "book chapter"))
PAPER = ReferenceType("Conference Paper", "47", "CPAPER", "inproceedings",
                      ("proceedings-article", "conference paper", "conference-paper"))
PROCEEDINGS = ReferenceType("Conference Proceedings", "10", "CONF", "proceedings",
                            ("proceedings", "conference proceedings", "conference proceeding"))
MASTER = "Master's Thesis"
PHD = "PhD Thesis"
_DEGREES = {"mastersthesis": MASTER, "mathesis": MASTER, "master's thesis": MASTER, "master’s thesis": MASTER,
            "phdthesis": PHD, "phd thesis": PHD, "ph.d. thesis": PHD}
THESIS = ReferenceType("Thesis", "32", "THES", "thesis", ("thesis", "dissertation", *_DEGREES))
GENERIC = ReferenceType("Generic", "13", "GEN", "misc", ("generic",))
REFERENCE_TYPES = (
    ARTICLE, CHAPTER, PAPER, THESIS, GENERIC,
    ReferenceType("Book", "6", "BOOK", "book", ("book", "monograph", "edited-book", "electronic book")),
    PROCEEDINGS,
    ReferenceType("Report", "27", "RPRT", "techreport", ("report", "technical report")),
)
BY_TYPE = {kind: entry for entry in REFERENCE_TYPES for kind in entry.types}


def thesis_degrees(kinds: Iterable[str]) -> set[str]:
    """Restrict degree claims to explicit labels. 'Thesis' alone gives no level."""
    return {degree for kind in kinds if (degree := _DEGREES.get(kind.strip().casefold()))}


def work_types(kinds: Iterable[str]) -> frozenset[str]:
    """Recognize explicit types only. A missing label cannot identify a work."""
    known = set()
    for kind in kinds:
        label = kind.strip().casefold()
        if (item := BY_TYPE.get(label)) and item != GENERIC:
            known.add(_DEGREES.get(label, item.name))
    return frozenset(known)
