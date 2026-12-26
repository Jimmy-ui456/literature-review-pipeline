"""Match like-for-like article identifiers before accepting source metadata."""
from __future__ import annotations

import re
from xml.etree import ElementTree as ET

from .core import norm_doi
from .net import registry_failed


# https://info.arxiv.org/help/arxiv_identifier.html
_MONTH = r"(?:0[1-9]|1[0-2])"
_OLD = r"(?:07(?:0[4-9]|1[0-2])|(?:0[89]|1[0-4])" + _MONTH + r")\.(?!0000)[0-9]{4}"
_NEW = r"(?:1[5-9]|[2-9][0-9])" + _MONTH + r"\.(?!00000)[0-9]{5}"
ARXIV_ID = rf"(?:{_OLD}|{_NEW})"


def valid_arxiv_id(value: object) -> bool:
    """Modern, unversioned arXiv identifier. No DOI prefixes, URLs or version suffixes."""
    return isinstance(value, str) and bool(re.fullmatch(ARXIV_ID, value))


class IdentifierIssue(ValueError):
    """A fixed, reportable field description, without the supplied values."""

    def __init__(self, reason: str, *, conflict: bool = False):
        super().__init__(reason)
        self.conflict = conflict


def valid_orcid(value: object) -> bool:
    """ORCID's ISO 7064 MOD 11-2 check digit. Syntax alone never confirms authorship."""
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]{4}-[0-9]{4}-[0-9]{4}-[0-9]{3}[0-9X]", value):
        return False
    digits = value.replace("-", "")
    checksum = 0
    for digit in digits[:-1]:
        checksum = 2 * (checksum + int(digit)) % 11
    return digits[-1] == "0123456789X"[(12 - checksum) % 11]


def valid_pmid(value: object) -> bool:
    return isinstance(value, str) and bool(re.fullmatch(r"[1-9][0-9]{0,15}", value))


def valid_pmcid(value: object) -> bool:
    return isinstance(value, str) and bool(re.fullmatch(r"PMC[1-9][0-9]*", value, re.ASCII | re.I))


def check_epmc_ids(item: dict) -> None:
    """Only compare IDs with the same meaning. MED and PMC are distinct namespaces."""
    source, identifier = item.get("source"), item.get("id")
    if isinstance(source, str) and source.strip().upper() in ("MED", "PMC") and source not in ("MED", "PMC"):
        raise IdentifierIssue("Europe PMC 的来源代码格式异常")
    if source == "MED":
        if not valid_pmid(identifier):
            raise IdentifierIssue("Europe PMC 的 MED 记录编号格式异常")
        if "pmid" in item:
            if not valid_pmid(item["pmid"]):
                raise IdentifierIssue("Europe PMC 的 PMID 格式异常")
            if item["pmid"] != identifier:
                raise IdentifierIssue("Europe PMC 的 MED 记录编号与 PMID 不一致", conflict=True)
    pmcid = item.get("pmcid")
    if "pmcid" in item and not valid_pmcid(pmcid):
        raise IdentifierIssue("Europe PMC 的 PMCID 格式异常")
    if source == "PMC":
        if not valid_pmcid(identifier):
            raise IdentifierIssue("Europe PMC 的 PMC 记录编号格式异常")
        if pmcid and pmcid.upper() != identifier.upper():
            raise IdentifierIssue("Europe PMC 的 PMC 记录编号与 PMCID 不一致", conflict=True)
        pmcid = identifier
    if not pmcid or "fullTextIdList" not in item:
        return
    container = item["fullTextIdList"]
    ids = container.get("fullTextId") if isinstance(container, dict) else None
    if (not isinstance(ids, list) or registry_failed(container)
            or any(not isinstance(s, str) or not s.strip()
                   or (s.upper().startswith("PMC") and not valid_pmcid(s)) for s in ids)):
        raise IdentifierIssue("Europe PMC 的全文编号列表格式异常")
    # Full-text IDs may also include preprints. Never treat those as PMC IDs.
    articles = {s.upper() for s in ids if valid_pmcid(s)}
    if not articles:
        raise IdentifierIssue("Europe PMC 的全文编号列表无法核对 PMCID")
    if pmcid.upper() not in articles:
        raise IdentifierIssue("Europe PMC 的 PMCID 与全文编号列表不一致", conflict=True)


def openalex_doi(item: dict) -> str:
    ids = item.get("ids", {})
    if not isinstance(ids, dict) or registry_failed(ids):
        raise IdentifierIssue("OpenAlex 的编号列表异常")
    if "is_retracted" in item and type(item["is_retracted"]) is not bool:
        raise IdentifierIssue("OpenAlex 的撤稿标记格式异常")
    works = set()
    dois = set()
    for row, key in ((item, "id"), (ids, "openalex")):
        value = row.get(key)
        if value is not None:
            if not isinstance(value, str) or not (match := re.fullmatch(
                    r"(?:https?://openalex\.org/)?(W[0-9]+)", value, re.I | re.ASCII)):
                raise IdentifierIssue("OpenAlex 的作品编号格式异常")
            works.add(match[1].upper())
        if row.get("doi") is not None:
            if not (doi := norm_doi(row["doi"])):
                raise IdentifierIssue("OpenAlex 的 DOI 格式异常")
            dois.add(doi)
    if len(works) > 1 or len(dois) > 1:
        raise IdentifierIssue("OpenAlex 同条记录的作品编号或 DOI 不一致", conflict=True)
    return next(iter(dois), "")


def pubmed_ids(article: ET.Element, pmid: str) -> tuple[str, str]:
    """Only inspect the article itself, never references or notice targets."""
    if len(article.findall("./MedlineCitation")) != 1 or len(article.findall("./MedlineCitation/Article")) != 1:
        raise IdentifierIssue("PubMed 的文章主体不唯一")
    primary = article.findall("./MedlineCitation/PMID")
    if len(primary) != 1 or len(primary[0]) or primary[0].text != pmid or not valid_pmid(pmid):
        raise IdentifierIssue("PubMed 的主记录编号异常")
    dois, pmcids = set(), set()
    for identifier in article.findall("./PubmedData/ArticleIdList/ArticleId"):
        kind = identifier.get("IdType", "").strip().casefold()
        value = identifier.text if not len(identifier) else None
        if kind == "pubmed" and value != pmid:
            raise IdentifierIssue("PubMed 的主记录编号与文章编号不一致", conflict=True)
        if kind == "doi":
            if not (doi := norm_doi(value)):
                raise IdentifierIssue("PubMed 的文章 DOI 格式异常")
            dois.add(doi)
        if kind == "pmc":
            if not valid_pmcid(value):
                raise IdentifierIssue("PubMed 的 PMCID 格式异常")
            pmcids.add(value.upper())
    invalidated = False
    for location in article.findall("./MedlineCitation/Article/ELocationID"):
        if location.get("EIdType", "").strip().casefold() != "doi":
            continue
        # An invalidated electronic locator cannot supply or override the DOI.
        if location.get("ValidYN") == "N":
            invalidated = True
            continue
        if location.get("ValidYN", "Y") != "Y" or len(location) or not (doi := norm_doi(location.text)):
            raise IdentifierIssue("PubMed 的电子定位 DOI 格式异常")
        dois.add(doi)
    if invalidated and not dois:
        raise IdentifierIssue("PubMed 只提供了标记失效的 DOI")
    if len(dois) > 1 or len(pmcids) > 1:
        raise IdentifierIssue("PubMed 同条记录的 DOI 或 PMCID 不一致", conflict=True)
    return next(iter(dois), ""), next(iter(pmcids), "")
