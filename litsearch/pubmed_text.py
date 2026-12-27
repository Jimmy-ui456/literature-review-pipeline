"""Read the tagged PubMed export used by Citation Manager (.nbib).

Only the record header identifies the article. A referenced PMID in an
editorial link is an independent, directional hint, never a matching key.
Tag definitions: https://pubmed.ncbi.nlm.nih.gov/help/#pubmed-format
"""
from __future__ import annotations

import io
import re
from collections import defaultdict
from collections.abc import Iterator
from itertools import chain

from .article_ids import valid_pmcid, valid_pmid
from .core import norm_doi
from .source_notices import BATCH_TARGETS, article_link, distinct_links


_FIELDS = {"TI": "TI", "AB": "AB", "DP": "PY", "JT": "JF", "TA": "JA", "VI": "VL",
           "IP": "IS", "PG": "SP", "IS": "ISSN", "ISBN": "ISBN", "PT": "_pub_types",
           "PMC": "_pmcid", "PMID": "_pmid", "BTI": "_book"}
_LINKS = {"EIN": "erratum in", "EFR": "erratum for", "ECI": "expression of concern in",
          "ECF": "expression of concern for", "RIN": "retraction in", "ROF": "retraction of",
          "RRI": "retracted and republished in", "RRF": "retracted and republished from",
          "CRI": "corrected and republished in", "CRF": "corrected and republished from",
          "RPI": "republished in", "RPF": "republished from", "UIN": "update in", "UOF": "update of"}
_ALLOWED = _FIELDS.keys() | _LINKS.keys() | {"AU", "FAU", "CN", "AID", "LID"}
_TAG = re.compile(r"([A-Z][A-Z0-9]{1,3}) *-(?: (.*)|$)")
_EMBEDDED = re.compile(
    r"(?:%[Z><~]|%[0-9A-Z+](?:\s|$)|\ufeff|<\?xml\b|<(?:xml|records?|database)(?:\s|>)|@[A-Za-z]+\s*[{(])")
# A continuation can start with e.g. "DNA - damage" or "N1-methyl".
# Catch misplaced PubMed and RIS tags without treating every acronym as a field.
_KNOWN_TAGS = _ALLOWED | frozenset((
    "AD AUID CI CIN COI COIS CON CP CRDT CTDT CTI DCOM DDIN DEP DP DRDT DRIN ED EDAT EN FED "
    "FIR FPS GN GR GS IR IRAD JID LA LR MH MHDA MID NM OAB OABL OCI OID OT OTO OWN PHST PL "
    "PMCR PS PST RF RN SB SFM SI SO SPIN STAT TT VTI TY ER JO JF JA VL PY DA SP EP DO AN DB UR "
    "PB SN KW"
).split())
_SENSITIVE_TAGS = frozenset("AD AUID COI COIS IRAD RN TY ER KW UR".split())
_TAG_LIKE = re.compile(r"([A-Z][A-Z0-9]{1,3})(?:\s+-|-(?:\s|$))", re.I | re.ASCII)
_PMID_MARKER = re.compile(r"\bPMID\b", re.I | re.ASCII)
_PMID_VALUE = re.compile(r"\s*:\s*([1-9][0-9]{0,15})\.?", re.ASCII)
_LINK_DOI = re.compile(r"(?:^|\s)doi:\s*(10\.[0-9]{4,9}/[a-z0-9._+/;-]*[a-z0-9])\.\s+\Z", re.ASCII | re.I)


def _misplaced(line: str) -> bool:
    if _EMBEDDED.match(line):
        return True
    if tag := _TAG_LIKE.match(line):
        name = tag[1]
        return (name in _KNOWN_TAGS or name.upper() in _SENSITIVE_TAGS
                or (len(name) == 2 and name[0].upper() in "ACLTNUY" and name[1].isdigit()))
    return False


def _related_pmid(value: str) -> str:
    """Keep the notice, but never guess a target from a partial or disputed ID."""
    pieces = _PMID_MARKER.split(value, maxsplit=2)
    if len(pieces) == 2 and (match := _PMID_VALUE.fullmatch(pieces[1])):
        return match[1]
    return ""


def _related_doi(value: str) -> str:
    """Accept a single labelled target DOI immediately before a validated PMID."""
    reference = _PMID_MARKER.split(value, maxsplit=1)[0]
    match = _LINK_DOI.search(reference)
    if (not match or len(re.findall(r"\bdoi\s*:", reference, re.I | re.ASCII)) != 1
            or len(re.findall(r"10\.[0-9]{4,9}/", reference)) != 1):
        return ""
    return norm_doi(match[1])


def _line_blocks(text: str) -> Iterator[list[str]]:
    # Look only in the current window even if a single field spans many
    # windows. Keep CRLF pairs together. Other Unicode separators are data.
    size = 16 * 1024
    start = 0
    for stop in range(size, len(text) + size, size):
        if stop < len(text):
            last = max(text.rfind("\r", stop - size, stop), text.rfind("\n", stop - size, stop))
            if last < start:
                continue
            stop = last + (2 if text.startswith("\r\n", last) else 1)
        lines = text[start:stop].replace("\r\n", "\n").replace("\r", "\n").split("\n")
        if not lines[-1]:
            lines.pop()
        yield lines
        del lines  # Release this list before splitting the next block.
        start = stop


def tagged_lines(text: str) -> Iterator[str]:
    """RIS, ENW and NBIB accept only CR/LF line breaks. Callers strip terminators."""
    # For short exports a single buffer can be smaller than a list of short lines.
    if len(text) < 256 * 1024:
        return io.StringIO(text, newline=None)
    return chain.from_iterable(_line_blocks(text))


def _entries(text: str, keywords: bool) -> Iterator[list[tuple[str, str]]]:
    entry = []
    tag = ""
    fragments = []
    save = False
    for number, line in enumerate(tagged_lines(text), 1):
        line = line.rstrip("\n")
        if line.startswith("      ") and line.strip():
            if not tag or _misplaced(line.lstrip()):
                raise ValueError(f"PubMed 第 {number} 行疑似标签错位，请重新导出")
            if save:
                fragments.append(line.strip())
            continue
        if save:
            entry.append((tag, " ".join(fragments).strip()))
        if not line.strip():
            if entry:
                yield entry
            entry, tag, save = [], "", False
            continue
        match = _TAG.fullmatch(line)
        if not match or line[4:5] != "-" or match[1] in ("TY", "ER"):
            raise ValueError(f"PubMed 第 {number} 行格式异常，请使用原始 NBIB 或 PubMed 格式文本")
        tag, value = match.groups()
        if tag == "PMID" and entry:
            raise ValueError(f"PubMed 第 {number} 行重复出现 PMID，请检查两条书目之间的空行")
        if not entry and tag != "PMID":
            raise ValueError(f"PubMed 第 {number} 行缺少起始 PMID，请检查是否混入其他格式")
        save = tag in _ALLOWED or (keywords and tag == "OT")
        fragments = [(value or "").strip()] if save else []
    if save:
        entry.append((tag, " ".join(fragments).strip()))
    if entry:
        yield entry


def pubmed_text(text: str, *, keywords: bool = False) -> Iterator[dict[str, list[str]]]:
    """Map fields to the common import vocabulary without joining separate keywords."""
    for entry in _entries(text, keywords):
        fields = defaultdict(list)
        full_name = False
        for tag, value in entry:
            if tag in _FIELDS:
                fields[_FIELDS[tag]].append(value)
            elif tag in ("FAU", "AU", "CN"):
                # FAU and the following AU describe one person. Older records
                # sometimes have only initials. Do not guess their expansion.
                if value and (tag != "AU" or not full_name):
                    fields["AU"].append(value)
                full_name = tag == "FAU" and bool(value)
            elif tag in ("AID", "LID"):
                if value[-5:].casefold() == "[doi]":
                    fields["DO"].append(value[:-5].strip())
                elif "[doi]" in value.casefold():
                    fields["_bad_doi"].append(tag)
            elif tag == "OT":
                fields["KW"].append(value)
            elif tag in _LINKS:
                kind, related = _LINKS[tag], _related_pmid(value)
                fields["_link:" + kind].append(related)
                # Never add a DOI from a reference to the article's DO field.
                if related and kind in BATCH_TARGETS and (doi := _related_doi(value)):
                    fields[f"_related_doi:{kind}:{related}"].append(doi)
        if not fields.get("TI") and fields.get("_book"):
            fields["TI"] = fields["_book"]
        yield fields


def pubmed_identifiers(fields: dict[str, list[str]]) -> tuple[str, str, list[dict]]:
    pmid = fields["_pmid"][0]
    if not valid_pmid(pmid):
        raise ValueError("PubMed 的 PMID 格式异常")
    pmc = {v.upper() for v in fields.get("_pmcid", ())}
    if len(pmc) > 1 or not all(valid_pmcid(v) for v in pmc):
        raise ValueError("PubMed 的 PMCID 格式异常或编号冲突")
    if fields.get("_bad_doi") or "" in fields.get("DO", ()):
        raise ValueError("PubMed 的 DOI 字段格式异常")
    if len(set(fields.get("AB", ()))) > 1:
        raise ValueError("PubMed 同一条目有多份不同摘要，请核对原文件")
    own = {norm_doi(value) for value in fields.get("DO", ())}
    links = [link for key, ids in fields.items() if key.startswith("_link:")
             for value in ids if (link := article_link("pubmed", key[6:], value, pmid))]
    for link in links:
        if link["type"] in BATCH_TARGETS and "pmid" in link:
            dois = set(fields.get(f'_related_doi:{link["type"]}:{link["pmid"]}', ()))
            if len(dois) == 1 and not dois.intersection(own):
                link["related_doi"] = next(iter(dois))
    return pmid, next(iter(pmc), ""), distinct_links(links)
