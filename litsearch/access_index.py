"""Use a matched OpenAlex work to locate an open publisher file, never as the article itself."""
from __future__ import annotations

import re
from dataclasses import dataclass
from urllib.parse import urlsplit

from . import access_archive, access_arxiv
from .access_checks import AccessIssue, eligible
from .access_sources import alex_url as alex_url
from .access_transport import public_file_url
from .article_ids import IdentifierIssue, openalex_doi, valid_pmcid, valid_pmid
from .core import doi_url, norm_doi, title_key, title_notice
from .models import Record
from .net import registry_failed


@dataclass(frozen=True)
class JournalFile:
    platform: str
    url: str


@dataclass(frozen=True)
class OpenWork:
    url: str
    pmcid: str
    pmid: str
    article_type: str
    is_open: bool
    files: tuple[JournalFile, ...]
    manuscript: access_arxiv.Reference | None = None
    archive: access_archive.Reference | None = None
    zenodo_listed: bool = False


def index_ids(ids: dict, locations: list[dict], record: Record) -> tuple[str, str]:
    pmids = {record.pmid} if record.pmid else set()
    pmcs = {record.pmcid.upper()} if record.pmcid else set()
    if "pmid" in ids:
        val = ids["pmid"]
        m = (isinstance(val, str) and re.fullmatch(
            r"(?:https://(?:pubmed\.ncbi\.nlm\.nih\.gov/|www\.ncbi\.nlm\.nih\.gov/pubmed/))?([0-9]+)/?", val))
        if not m or not valid_pmid(m[1]):
            raise AccessIssue("identifier_conflict", "OpenAlex 中的 PMID 无法核对")
        pmids.add(m[1])
    if "pmcid" in ids:
        val = ids["pmcid"]
        m = (isinstance(val, str) and re.fullmatch(
            r"(?:https://(?:www\.ncbi\.nlm\.nih\.gov/pmc|pmc\.ncbi\.nlm\.nih\.gov)/articles/)?(?:PMC)?([1-9][0-9]*)/?", val))
        if not m:
            raise AccessIssue("identifier_conflict", "OpenAlex 中的 PMC 编号无法核对")
        pmcs.add("PMC" + m[1])
    prefix = "pmh:oai:pubmedcentral.nih.gov:"
    for loc in locations:
        tag = loc.get("id")
        if isinstance(tag, str) and tag.startswith(prefix):
            code = "PMC" + tag.removeprefix(prefix)
            if not valid_pmcid(code):
                raise AccessIssue("identifier_conflict", "OpenAlex 全文来源编号格式不符")
            pmcs.add(code)
    if len(pmcs) > 1 or len(pmids) > 1:
        raise AccessIssue("identifier_conflict", "OpenAlex 中的文章编号不一致")
    return next(iter(pmcs), ""), next(iter(pmids), "")


def _published_source(loc: dict, *, unlicensed_landing: bool = False) -> str:
    source = loc.get("source")
    rights = loc.get("license") == "cc-by" and loc.get("license_id") == "https://openalex.org/licenses/cc-by"
    if (not rights and not (unlicensed_landing and loc.get("license") is None
                            and loc.get("license_id") is None and loc.get("pdf_url") is None)):
        return ""
    if (not isinstance(source, dict) or registry_failed(source)
            or source.get("is_suspected_hijacked", False) is not False
            or source.get("type") not in ("journal", "conference")
            or not isinstance(source.get("id"), str)
            or not re.fullmatch(r"https://openalex\.org/S[1-9][0-9]*", source["id"])
            or loc.get("version") != "publishedVersion" or loc.get("is_published") is not True
            or loc.get("is_accepted") is not True or loc.get("is_oa") is not True):
        return ""
    return source["id"]


def _publisher(doi: str, url: str) -> str:
    if not isinstance(url, str) or not public_file_url(url):
        return ""
    parts = urlsplit(url)
    if parts.netloc == "rrpharmacology.ru" and doi.startswith("10.3897/rrpharmacology."):
        if (parts.path == f"/article/{doi.rsplit('.', 1)[-1]}/download/pdf/"
                or parts.path.startswith("/index.php/journal/article/download/")):
            return "Research Results in Pharmacology"
    if parts.netloc == "innovareacademics.in" and doi.startswith("10.22159/"):
        journal = doi[9:].partition(".")[0]
        if journal and parts.path.startswith(f"/journals/index.php/{journal}/article/download/"):
            return "Innovare Academic Sciences"
    if parts.netloc == "www.mdpi.com" and doi.startswith("10.3390/"):
        return "MDPI"
    if parts.netloc == "link.springer.com" and parts.path.casefold() == f"/content/pdf/{doi}.pdf":
        return "Springer Nature Link"
    if parts.netloc == "www.matec-conferences.org" and doi.startswith("10.1051/matecconf/"):
        return "MATEC Web of Conferences"
    return ""


def _ojs_file(doi: str, primary: dict, loc: dict) -> JournalFile | None:
    """An OJS archive may carry the license even when the DOI landing page has no file."""
    url = loc.get("pdf_url")
    if (not re.fullmatch(r"10\.37547/tajet/volume[0-9]+issue[0-9]+-[0-9]+", doi)
            or primary.get("doi") != doi_url(doi) or loc.get("doi") not in (None, doi_url(doi))
            or not public_file_url(url)):
        return None
    origin = "https://theamericanjournals.com/index.php/tajet/article/"
    match = re.fullmatch(re.escape(origin) + r"download/([0-9]+)/([0-9]+)/[0-9]+", url)
    if (not match or loc.get("id") != "pmh:oai:ojs2.www.theamericanjournals.com:article/" + match[1]
            or loc.get("landing_page_url") != f"{origin}view/{match[1]}/{match[2]}"
            or primary["source"].get("type") != "journal" or loc["source"].get("type") != "journal"):
        return None
    return JournalFile("The American Journal of Engineering and Technology", url)


def _journal_files(doi: str, locations: list[dict]) -> tuple[JournalFile, ...]:
    primary = [loc for loc in locations if loc.get("id") == "doi:" + doi]
    if (len(primary) != 1 or primary[0].get("landing_page_url") != doi_url(doi)
            or primary[0].get("doi") not in (None, doi_url(doi))):
        return ()
    source = _published_source(primary[0])
    origin = source or _published_source(primary[0], unlicensed_landing=True)
    if not origin:
        return ()
    result = []
    for loc in locations:
        url = loc.get("pdf_url")
        if _published_source(loc) != origin:
            continue
        if loc is not primary[0] and (entry := _ojs_file(doi, primary[0], loc)):
            if entry not in result:
                result.append(entry)
            continue
        if not source or not (publisher := _publisher(doi, url)):
            continue
        if loc is not primary[0]:
            # Some journals expose a second, permanent copy in their own OJS archive.
            hit = re.fullmatch(r"https://rrpharmacology\.ru/index\.php/journal/article/download/([0-9]+)/[0-9]+", url)
            if (not hit or loc.get("id") != f"pmh:oai:ojs2.ojs:article/{hit[1]}"
                    or loc.get("landing_page_url") != f"https://rrpharmacology.ru/index.php/journal/article/view/{hit[1]}"):
                continue
        option = JournalFile(publisher, url)
        if option not in result:
            result.append(option)
    return tuple(result[:2])


def alex_work(item: dict, record: Record) -> OpenWork:
    if not eligible(record) or not isinstance(item, dict) or registry_failed(item):
        raise AccessIssue("invalid_metadata", "未返回完整的 OpenAlex 书目")
    try:
        doi = openalex_doi(item)
    except IdentifierIssue as exc:
        raise AccessIssue("identifier_conflict", "OpenAlex 书目标识符不一致") from exc
    ids = item.get("ids")
    work = item.get("id")
    if (not isinstance(ids, dict) or not isinstance(work, str) or not re.fullmatch(r"https://openalex\.org/W[1-9][0-9]*", work)
            or ids.get("openalex") != work or doi != norm_doi(record.doi) or norm_doi(item.get("doi")) != doi
            or norm_doi(ids.get("doi")) != doi):
        raise AccessIssue("identifier_conflict", "OpenAlex 作品编号或 DOI 不符")
    if item.get("is_retracted") is True:
        raise AccessIssue("retracted", "OpenAlex 标为已撤稿")
    if item.get("is_retracted") is not False:
        raise AccessIssue("invalid_metadata", "OpenAlex 未提供有效的撤稿状态")
    if item.get("type") not in ("article", "review", "conference-paper"):
        raise AccessIssue("not_article", "OpenAlex 未确认出版文章类型")
    title = item.get("title")
    if not isinstance(title, str) or title_notice(title) or title_key(title) != title_key(record.title):
        raise AccessIssue("title_conflict", "OpenAlex 题名和原书目不一致")
    access, locations = item.get("open_access"), item.get("locations")
    if (not isinstance(access, dict) or registry_failed(access) or type(access.get("is_oa")) is not bool
            or not isinstance(locations, list) or len(locations) > 250
            or any(not isinstance(loc, dict) or registry_failed(loc) for loc in locations)):
        raise AccessIssue("invalid_metadata", "OpenAlex 的开放状态或位置清单异常")
    pmc, pmid = index_ids(ids, locations, record)
    files = _journal_files(doi, locations) if access["is_oa"] else ()
    manuscript = access_arxiv.reference(ids, locations, doi) if access["is_oa"] and not pmc else None
    archive = access_archive.reference(locations, doi) if access["is_oa"] and not pmc else None
    return OpenWork(work, pmc, pmid, item["type"], access["is_oa"], files, manuscript, archive,
                    access_archive.zenodo_listed(locations))
