"""Opt-in retrieval of public reading copies. Never approve or change a source record."""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Callable, TypeVar
from xml.etree import ElementTree as ET

from . import access_archive, access_arxiv, access_elife, access_frontiers, access_openaire, access_paper_sites, access_scielo
from . import access_byline, access_plos, access_scielo_article
from .access_checks import (
    MAX_ARTICLE_BYTES, AccessIssue, OpenFile, Publication, Reading, article_body, converted_id, eligible,
    inspect_article, manifest_url, original_text, parse_xml, publication,
)
from .access_index import OpenWork, alex_work, alex_url
from .access_pdf import failure_reason, paired_pdf, publisher_pdf
from .access_transport import MAX_REQUESTS, ReadingClient
from .access_sources import (
    EUROPE, check_independent_ids, converter_url, current_version, europe_query, europe_selection,
    independent_pmid, oai_article, oai_url,
    plos_file, pmc_files, publisher_name, resolve_id, resolve_publication, versions_url,
)
from .core import norm_doi
from .models import Record
from .net import HttpClient, NetworkError, ResponseTooLarge

__all__ = ["article_body", "converted_id", "converter_url", "eligible", "plos_file", "pmc_files", "retrieve"]

PROVIDERS = ("auto", "pmc", "plos", "elife", "europepmc", "oai", "publisher", "scielo", "scielo-xml",
             "frontiers", "openaire", "joss", "acl")
_T = TypeVar("_T")
_STOP = frozenset({"cancelled", "outside_selection", "request_limit", "retracted", "notice", "not_article",
                   "checksum_mismatch", "manuscript", "license_conflict", "version_conflict", "identifier_conflict", "title_conflict"})


def _interrupted(event: dict) -> bool:
    """Only a transport failure may trigger an inventory-bound publisher fallback."""
    code = event.get("reason")
    status = event.get("http")
    return (code in ("timeout", "connection", "dns", "incomplete_response")
            or (code == "http" and type(status) is int and 500 <= status < 600))


def _network_code(exc: OSError | NetworkError) -> str:
    if isinstance(exc, ResponseTooLarge):
        return "too_large"
    if not isinstance(exc, NetworkError):
        return "connection"
    if exc.status in (401, 403):
        return "access_denied"
    if exc.status == 429:
        return "rate_limited"
    if exc.status == 410:
        return "removed"
    if exc.status == 404:
        return "not_found"
    return exc.category


@dataclass(frozen=True)
class _Copy:
    platform: str
    url: str
    raw: bytes
    article: Reading
    version: Publication | None
    text: bytes | None
    text_origin: str
    text_url: str = ""
    original: bytes | None = None
    elife: access_elife.Version | None = None
    alternate_ids: tuple[str, str] | None = None
    frontiers: access_frontiers.Version | None = None
    scielo: access_scielo_article.Version | None = None


@dataclass(frozen=True)
class _JournalCopy:
    platform: str
    url: str
    raw: bytes
    pages: int
    article_type: str
    notes: tuple[str, ...]
    registration: access_scielo.Version | None = None
    paper: access_paper_sites.Registration | None = None


class _Request:
    """An ordered per-record log. No redirects, exception messages or tokens in the receipt."""

    def __init__(self, record: Record, client: HttpClient, timeout: int):
        self.record = record
        self.doi = norm_doi(record.doi)
        self.client = client
        self.timeout = timeout
        self.work: OpenWork | None = None
        self.graph: access_openaire.Link | None = None
        self._europe_metadata: dict | None = None
        self._bound_pmid = ""
        self._marked_title = ""
        self.attempts: list[dict] = []

    def _attempt(self, platform: str, stage: str, operation: Callable[[], _T]) -> _T:
        if len(self.attempts) >= MAX_REQUESTS:
            raise AccessIssue("request_limit", "已达到单篇查询上限")
        event = {"platform": platform, "stage": stage, "status": "unconfirmed"}
        self.attempts.append(event)
        try:
            value = operation()
        except AccessIssue as exc:
            event.update(failure_reason(exc))
            raise
        except (NetworkError, OSError) as exc:
            code = _network_code(exc)
            event.update(reason=code, error=type(exc).__name__, http=getattr(exc, "status", None))
            raise AccessIssue(code, "公开服务没有返回可核对的响应") from exc
        event.update(status="matched", http=200)
        return value

    def _json(self, url: str) -> dict:
        return self.client.get_json(url, timeout=self.timeout)

    def _file(self, url: str, accept: str, *, limit: int = MAX_ARTICLE_BYTES,
              scielo: access_scielo_article.Version | None = None) -> bytes:
        options = {}
        if scielo is not None and isinstance(self.client, ReadingClient):
            options["scielo_article"] = scielo
        result = self.client.request(url, timeout=self.timeout, max_bytes=limit, accept=accept, **options)
        if scielo is not None and (getattr(result, "final_url", None) != url
                                    or not access_scielo_article.valid_file(scielo, url)):
            raise AccessIssue("identifier_conflict", "SciELO 正文链接与出版页不一致")
        if getattr(result, "status", 200) != 200 or not isinstance(result.body, bytes):
            raise AccessIssue("invalid_response", "请求没有返回完整文件")
        if not result.body or len(result.body) > limit:
            raise AccessIssue("invalid_response", "返回空文件或文件过大")
        return result.body

    def _pmcid(self) -> str:
        if self.record.pmcid:
            return self.record.pmcid.upper()
        try:
            return self._attempt("NCBI", "identifier", lambda: resolve_id(
                self._json(converter_url(self.doi)), self.record))
        except AccessIssue as exc:
            if exc.code in _STOP:
                raise
        pmcid, self._bound_pmid, self._marked_title = self._attempt(
            "Europe PMC", "identifier", lambda: europe_selection(self._europe(), self.record))
        if self._bound_pmid:
            # Constrain all later version/manifest checks without modifying the caller's record.
            self.record = replace(self.record, pmid=self._bound_pmid)
        return pmcid

    def _europe(self) -> dict:
        if self._europe_metadata is None:
            self._europe_metadata = self._json(europe_query(self.doi))
        return self._europe_metadata

    def _manifest(self, pmcid: str, version: int) -> Publication:
        def resolve():
            metadata = self._json(manifest_url(pmcid, version))
            target = self.record
            if self._marked_title:
                if version != 1 or not isinstance(metadata, dict) or metadata.get("title") != self._marked_title:
                    raise AccessIssue("title_conflict", "清单不能逐字确认索引的断词位置")
                target = replace(target, title=self._marked_title)
            pub = publication(metadata, target, pmcid, version)
            if self.graph and pub.license_code != self.graph.license_code:
                raise AccessIssue("license_conflict", "OpenAIRE 期刊许可与开放清单不一致")
            if self._bound_pmid and pub.license_code != "CC BY":
                raise AccessIssue("license_conflict", "书目与平台清单的许可不一致")
            if self.work and self.work.pmid and pub.pmid != self.work.pmid:
                raise AccessIssue("identifier_conflict", "平台清单与 OpenAlex 中的 PMID 不符")
            return pub
        return self._attempt("PMC Open Data", "manifest", resolve)

    def _publication(self, pmcid: str) -> Publication:
        def current(key: str) -> int:
            return self._attempt("NCBI", "version", lambda: current_version(
                self._json(versions_url(key)), self.record, key))

        return resolve_publication(pmcid, self._manifest, current)

    def _text(self, pub: Publication) -> bytes:
        entry = pub.files["text"]
        plain = self._file(entry.url, "text/plain,application/octet-stream;q=0.9,*/*;q=0.2")
        return original_text(plain, self.record, pub)

    def _read(self, platform: str, url: str, pmcid: str, pub: Publication | None, *, pmid: str = "") -> _Copy:
        def fetch():
            raw = self._file(url, "application/xml,application/octet-stream;q=0.9,*/*;q=0.2")
            if platform == "PMC Open Data":
                pub.files["xml"].check(raw)
            oai = platform == "PMC OAI-PMH"
            tree = oai_article(raw, pmcid) if oai else parse_xml(raw)
            bound = self.graph.pmid if self.graph else self._bound_pmid
            if bound:
                if not pub or pub.pmid != bound or pmcid != pub.pmcid:
                    raise AccessIssue("identifier_conflict", "未能通过平台清单确认书目编号")
                check_independent_ids(tree, pmcid, bound, pub.version)
            elif pmid:
                check_independent_ids(tree, pmcid, pmid)
            target = self.record
            if self._marked_title:
                titles = tree.findall("./front/article-meta/title-group/article-title")
                if len(titles) != 1 or "".join(titles[0].itertext()) != self._marked_title:
                    raise AccessIssue("title_conflict", "正文未逐字确认清单中的断词位置")
                target = replace(target, title=self._marked_title)
            article = inspect_article(tree, target, pmcid, pub=pub,
                                      require_pmc=platform in {"PMC OAI-PMH", "Europe PMC"})
            dedicated = False
            if platform == "PLOS ONE" and pub is None and url == plos_file(self.doi, "manuscript"):
                article = access_plos.article_rights(tree, article)
                dedicated = article.license_code == "CC0" and not article.license_url
            if self.graph and self.graph.byline:
                access_byline.confirm_xml(self.graph.byline, tree, target, article.license_url)
            if (self._marked_title or self.graph) and not article.license_url:
                raise AccessIssue("license_unconfirmed", "原文没有明确的许可网址")
            if pub is None and article.license_code != "CC BY" and not dedicated:
                raise AccessIssue("license_unconfirmed", "出版平台原文没有明确且支持的许可")
            if oai and not article.original_only:
                return ET.tostring(tree, encoding="utf-8", xml_declaration=True), article, raw
            return raw, article, None

        data, article, original = self._attempt(platform, "article", fetch)
        if article.original_only:
            # Never generate a transformed plain-text file for an ND article.
            if pub and "text" in pub.files:
                try:
                    supplied = self._attempt("PMC Open Data", "original_text", lambda: self._text(pub))
                    return _Copy(platform, url, data, article, pub, supplied, "provider_original",
                                 pub.files["text"].url)
                except AccessIssue:
                    # The verified, untouched XML remains readable on its own.
                    pass
            return _Copy(platform, url, data, article, pub, None, "none")
        return _Copy(platform, url, data, article, pub, (article.text + "\n").encode("utf-8"),
                     "article_paragraphs", original=original, alternate_ids=(pmcid, pmid) if pmid else None)

    def _independent_read(self, provider: str, pmcid: str) -> _Copy:
        def confirm() -> str:
            pmid = independent_pmid(self._europe(), self.record, pmcid)
            if self.work and self.work.pmid and self.work.pmid != pmid:
                raise AccessIssue("identifier_conflict", "备用书目与 OpenAlex 的 PMID 不一致")
            return pmid

        pmid = self._attempt("Europe PMC", "publication_check", confirm)
        if provider == "europepmc":
            return self._read("Europe PMC", f"{EUROPE}{pmcid}/fullTextXML", pmcid, None, pmid=pmid)
        return self._read("PMC OAI-PMH", oai_url(pmcid), pmcid, None, pmid=pmid)

    def _elife(self, pub: Publication | None) -> _Copy:
        def current():
            response = self.client.request(access_elife.api_url(self.doi), timeout=self.timeout,
                                           max_bytes=8 * 1024 * 1024, accept="*/*")
            if response.status != 200 or not isinstance(response.body, bytes):
                raise AccessIssue("invalid_metadata", "eLife 出版信息不完整")
            return access_elife.published(response.body, response.content_type, self.record)

        version = self._attempt("eLife", "version", current)

        def fetch():
            data = self._file(version.xml, "application/xml")
            return data, access_elife.article(data, version, self.record, pub)

        raw, article = self._attempt("eLife", "article", fetch)
        return _Copy("eLife", version.xml, raw, article, pub, (article.text + "\n").encode("utf-8"),
                     "article_paragraphs", elife=version)

    def _frontiers_version(self, registry: str, pub: Publication | None,
                           counterpart: _Copy | None = None) -> access_frontiers.Version:
        def registered():
            grant = access_frontiers.registration(self._json(registry), self.record)
            if pub and pub.license_code != "CC BY":
                raise AccessIssue("license_conflict", "开放清单与期刊许可不符")
            if pub and pub.version != 1:
                raise AccessIssue("version_conflict", "无法将多版清单与期刊原文对应")
            return grant

        grant = self._attempt("Crossref", "publication_check", registered)

        def current():
            response = self.client.request(grant.entry, timeout=self.timeout,
                                           max_bytes=access_frontiers.PAGE_LIMIT, accept="text/html")
            version = access_frontiers.published(response, grant, self.record)
            if counterpart is not None:
                access_frontiers.confirm_counterpart(counterpart.raw, version)
            return version

        return self._attempt("Frontiers", "version", current)

    def _frontiers(self, registry: str, pub: Publication | None) -> _Copy:
        version = self._frontiers_version(registry, pub)

        def fetch():
            data = self._file(version.xml, "application/xml,text/xml")
            return data, access_frontiers.article(data, version, self.record, pub)

        raw, article = self._attempt("Frontiers", "article", fetch)
        return _Copy("Frontiers", version.xml, raw, article, pub, (article.text + "\n").encode("utf-8"),
                     "article_paragraphs", frontiers=version)

    def _journal_pdf(self, url: str, platform: str, result: dict, *,
                     frontiers: access_frontiers.Version | None = None,
                     scielo: access_scielo_article.Version | None = None,
                     inventory: OpenFile | None = None, plos_license: str = "", plos_xml: bytes = b"") -> bytes | None:
        notes: list[str] = []

        def fetch():
            raw = self._file(url, "application/pdf", scielo=scielo)
            if inventory:
                inventory.check(raw)
            plos = notes if platform in ("PLOS", "PLOS ONE") else None
            return raw, publisher_pdf(raw, self.record, plos_notes=plos, plos_license=plos_license,
                                      plos_xml=plos_xml,
                                      elife=platform == "eLife", frontiers=frontiers.registration if frontiers else None,
                                      scielo_article=scielo, journal_notes=notes if frontiers or scielo else None)

        try:
            data, pages = self._attempt(platform, "publisher_pdf", fetch)
        except AccessIssue as exc:
            result.update(failure_reason(exc))
            return None
        if inventory:
            notes.append("PMC 下载中断，改从期刊取得的 PDF 已与 PMC 清单核对文件校验值。")
        if frontiers:
            result.update(publisher_version=frontiers.receipt())
        if scielo:
            result.update(license_record=scielo.receipt())
        result.update(status="matched_pending_review", source=url, platform=platform,
                      inventory_verified=inventory is not None, notes=notes, pages=pages, printed_license=scielo is None)
        return data

    def pdf(self, copy: _Copy, result: dict, provider: str) -> bytes | None:
        """Keep a confirmed reading even if its optional PDF is unavailable."""
        pub = copy.version
        if copy.scielo:
            if not copy.scielo.pdf:
                result.update(reason="no_confirmed_link")
                return None
            return self._journal_pdf(copy.scielo.pdf, copy.platform, result, scielo=copy.scielo)
        if copy.frontiers:
            if copy.frontiers.pdf:
                return self._journal_pdf(copy.frontiers.pdf, "Frontiers", result, frontiers=copy.frontiers)
            result.update(reason="no_confirmed_link")
            return None
        if copy.elife and copy.elife.pdf:
            return self._journal_pdf(copy.elife.pdf, "eLife", result)
        plos = (plos_file(self.doi, "printable") if copy.url == plos_file(self.doi, "manuscript")
                and copy.article.license_code == "CC BY" else "")
        if plos and (provider == "plos" or not pub or "pdf" not in pub.files):
            return self._journal_pdf(plos, copy.platform, result, plos_license=copy.article.license_url,
                                     plos_xml=copy.raw if copy.platform == "PLOS ONE" else b"")
        if not pub or "pdf" not in pub.files:
            result.update(reason="missing_file")
            return None
        entry = pub.files["pdf"]

        def fetch():
            raw = self._file(entry.url, "application/pdf,application/octet-stream;q=0.9")
            return raw, paired_pdf(raw, entry, self.record, copy.article)

        try:
            data, notes = self._attempt("PMC Open Data", "pdf", fetch)
        except AccessIssue as exc:
            transient = _interrupted(self.attempts[-1])
            if transient and provider == "auto":
                journal = publisher_name(self.doi)
                if plos:
                    return self._journal_pdf(plos, journal, result, inventory=entry,
                                             plos_license=copy.article.license_url)
                # When the journal's XML was interrupted, a verified PMC XML and
                # its exact PDF inventory can still establish the expected copy.
                printable = plos_file(self.doi, "printable")
                if (printable and copy.platform == "PMC Open Data" and pub.version == 1
                        and copy.article.license_url == "https://creativecommons.org/licenses/by/4.0/"
                        and any(a["platform"] == journal and a["stage"] == "article" and _interrupted(a)
                                for a in self.attempts)):
                    return self._journal_pdf(printable, journal, result, inventory=entry,
                                             plos_license=copy.article.license_url)
            registry = access_frontiers.registry_url(self.doi)
            if (provider == "auto" and transient and registry and copy.platform == "PMC Open Data"
                    and pub.version == 1 and pub.license_code == "CC BY"
                    and not any(e["platform"] == "Crossref" for e in self.attempts)):
                try:
                    version = self._frontiers_version(registry, pub, counterpart=copy)
                    if version.pdf:
                        return self._journal_pdf(version.pdf, "Frontiers", result, frontiers=version, inventory=entry)
                except AccessIssue as backup:
                    if backup.code in _STOP:
                        result.update(failure_reason(backup))
                        return None
            result.update(failure_reason(exc))
            return None
        result.update(status="matched_pending_review", source=entry.url, platform="PMC Open Data",
                      inventory_verified=True, notes=notes)
        return data

    def _openaire(self) -> _Copy:
        # The graph is an identifier hint only. Require a first-version inventory and the same XML.
        if not access_openaire.supported(self.record):
            raise AccessIssue("not_applicable", "需要含年份、署名和可核对期刊资料的初筛结果")
        url = access_openaire.url(self.doi)
        proposal = self._attempt("OpenAIRE Graph", "identifier",
                                 lambda: access_openaire.propose(self._json(url), self.record, check_byline=True))
        registry = (access_openaire.byline_registry(self.record) if proposal.byline
                    else access_openaire.supplementary_registry(self.record))
        if registry:
            link = self._attempt("Crossref", "registration", lambda: access_openaire.corroborate(
                proposal, self.record, self._json(registry)))
        elif proposal.byline or not self.record.standard_numbers:
            raise AccessIssue("identifier_conflict", "缺少独立的出版登记")
        else:
            link = proposal.link
        self.graph = link
        self.record = replace(self.record, pmid=link.pmid)
        pub = self._manifest(link.pmcid, 1)
        if "xml" not in pub.files:
            raise AccessIssue("missing_file", "备用编号必须通过对应的出版原文核对")
        return self._read("PMC Open Data", pub.files["xml"].url, pub.pmcid, pub)

    def _lookup_work(self) -> OpenWork:
        if self.work is None:
            self.work = self._attempt("OpenAlex", "identifier",
                                      lambda: alex_work(self._json(alex_url(self.doi)), self.record))
        return self.work

    def author_copy(self, ref: access_arxiv.Reference, info: dict, include_pdf: bool) -> bytes | None:
        """A separately requested author version can never upgrade the publication result."""
        def metadata():
            raw = self.client.request(ref.api, timeout=self.timeout, accept="application/atom+xml", max_bytes=512_000)
            if raw.status != 200 or raw.final_url != ref.api:
                raise AccessIssue("invalid_response", "作者稿查询响应不完整")
            return access_arxiv.check_feed(raw.body, ref, self.record)

        try:
            version = self._attempt("arXiv", "author_metadata", metadata)
            info.update(identifier=version.identifier, status="linked", doi_matched=version.doi_matched)
            if not include_pdf or not version.doi_matched or not ref.cc_by:
                return None

            def rights():
                page = self.client.request(version.page, timeout=self.timeout, accept="text/html", max_bytes=1_000_000)
                if page.status != 200 or page.final_url != version.page:
                    raise AccessIssue("invalid_response", "作者稿版本页面异常")
                return access_arxiv.check_license(page.body, version, self.record)

            info["license_code"] = self._attempt("arXiv", "author_license", rights)

            def download():
                data = self._file(version.pdf, "application/pdf")
                return data, access_arxiv.check_pdf(data, version, self.record)

            data, pages = self._attempt("arXiv", "author_pdf", download)
            info.update(status="manuscript_pending_review", source=version.pdf, pages=pages)
            return data
        except AccessIssue as exc:
            info.update(failure_reason(exc))
            if exc.code in {"notice", "retracted", "identifier_conflict", "title_conflict",
                            "author_conflict", "version_conflict", "pdf_identity", "not_found", "removed",
                            "invalid_metadata", "invalid_xml"}:
                info.update(identifier="", status="conflict")
            return None

    def archive_copy(self, ref: access_archive.Reference, info: dict, include_pdf: bool) -> dict[str, bytes]:
        """A library deposit stays separate even if the DOI and title are identical."""
        files: dict[str, bytes] = {}
        try:
            deposit = self._attempt(ref.repository, "archive_metadata",
                                    lambda: access_archive.verify(self._json(ref.api), ref, self.record))
            info.update(status="linked", identifier=ref.identifier, url=deposit.url,
                        license_code=deposit.license_code, metadata_source=ref.api)

            def fetch(entry, accept: str) -> bytes:
                item, size = entry
                raw = self._file(item.url, accept, limit=size)
                if len(raw) != size:
                    raise AccessIssue("incomplete_response", "存档文件长度与清单不符")
                item.check(raw)
                return raw

            if deposit.xml:
                def xml():
                    raw = fetch(deposit.xml, "application/xml,application/octet-stream;q=0.9,*/*;q=0.2")
                    reading = inspect_article(parse_xml(raw), self.record, "")
                    if reading.license_code != "CC BY" or reading.license_url != "https://creativecommons.org/licenses/by/4.0/":
                        raise AccessIssue("license_conflict", "存档与原文所列许可不一致")
                    return raw, reading

                raw, reading = self._attempt(ref.repository, "archive_xml", xml)
                files["archive.xml"] = raw
                files["archive-reading.txt"] = (reading.text + "\n").encode("utf-8")
                info.update(status="archive_pending_review", source=deposit.xml[0].url,
                            article_type=reading.article_type)
            if include_pdf and deposit.pdf:
                def pdf():
                    raw = fetch(deposit.pdf, "application/pdf,application/octet-stream;q=0.9,*/*;q=0.2")
                    return raw, publisher_pdf(raw, self.record, archive=True)

                raw, pages = self._attempt(ref.repository, "archive_pdf", pdf)
                files["archive.pdf"] = raw
                info.update(status="archive_pending_review", pdf_source=deposit.pdf[0].url, pages=pages)
        except AccessIssue as exc:
            info.update(failure_reason(exc))
            if not files and exc.code not in {"connection", "timeout", "dns", "rate_limited", "provider_paused",
                                                "cancelled", "request_limit", "network_error"}:
                info.pop("url", None)
                info.pop("identifier", None)
                info["status"] = "unavailable" if exc.code in {"removed", "not_found", "access_denied"} else "conflict"
        return files

    def _paper_site(self, source: access_paper_sites.Site) -> _JournalCopy:
        paper = self._attempt("Crossref", "registration",
                              lambda: access_paper_sites.registration(self._json(source.registry), self.record))
        edition, page_notes = self._attempt(source.name, "publication_page", lambda: access_paper_sites.confirm_edition(
            self._file(source.page, "text/html", limit=1_000_000), paper))

        def fetch():
            raw = self._file(source.pdf, "application/pdf")
            notes = list(page_notes)
            pages = publisher_pdf(raw, self.record, journal_notes=notes, paper=edition)
            kind = "conference-paper" if source.conference else "article"
            return _JournalCopy(source.name, source.pdf, raw, pages, kind, tuple(notes), paper=paper)
        return self._attempt(source.name, "publisher_pdf", fetch)

    def _scielo_article(self, grant: access_scielo_article.Registration) -> _Copy:
        platform = "SciELO Brasil"

        def page():
            response = self.client.request(grant.entry, timeout=self.timeout,
                                           max_bytes=access_scielo_article.PAGE_LIMIT, accept="text/html")
            return access_scielo_article.published(response, grant)
        version = self._attempt(platform, "publication_page", page)

        def fetch():
            data = self._file(version.xml, "application/xml", scielo=version)
            return data, access_scielo_article.article(data, version, self.record)

        raw, article = self._attempt(platform, "article", fetch)
        return _Copy(platform, version.xml, raw, article, None, (article.text + "\n").encode("utf-8"),
                     "article_paragraphs", scielo=version)

    def _scielo(self, registry: str, provider: str, include_pdf: bool) -> _JournalCopy | _Copy:
        def lookup():
            data = self._json(registry)
            work = data.get("message") if isinstance(data, dict) else None
            links = work.get("link", []) if isinstance(work, dict) else []
            direct = isinstance(links, list) and any(
                isinstance(i, dict) and i.get("intended-application") == "text-mining" for i in links)
            # Preserve the direct VOR PDF route when requested. Do not reuse a rejected file as XML proof.
            if provider == "scielo-xml" or (provider == "auto" and (not include_pdf or not direct)):
                return access_scielo_article.registration(data, self.record)
            return access_scielo.publication(data, self.record)

        version = self._attempt("Crossref", "publication_check", lookup)
        if isinstance(version, access_scielo_article.Registration):
            return self._scielo_article(version)

        def fetch():
            data = self._file(version.file, "application/pdf")
            notes = []
            pages = publisher_pdf(data, self.record, journal_notes=notes, scielo=version)
            return _JournalCopy("SciELO Brasil", version.file, data, pages, "article", tuple(notes), version)
        return self._attempt("SciELO Brasil", "publisher_pdf", fetch)

    def _journal(self, work: OpenWork, include_pdf: bool) -> _JournalCopy:
        if not work.is_open:
            raise AccessIssue("not_open", "索引未标为开放获取")
        if not work.files:
            raise AccessIssue("no_confirmed_link", "未找到可核验的公开出版文件")
        if not include_pdf:
            raise AccessIssue("publisher_pdf_available", "有期刊 PDF 候选，须先同意获取 PDF")
        last = None
        for source in work.files:
            def download():
                raw = self._file(source.url, "application/pdf")
                notes = []
                pages = publisher_pdf(raw, self.record, journal_notes=notes)
                return _JournalCopy(source.platform, source.url, raw, pages, work.article_type, tuple(notes))
            try:
                return self._attempt(source.platform, "publisher_pdf", download)
            except AccessIssue as exc:
                if exc.code not in {"connection", "network_error", "http", "timeout", "not_found", "dns", "invalid_pdf"}:
                    raise
                last = exc
        raise last

    def find(self, provider: str, include_pdf: bool) -> _Copy | _JournalCopy:
        if provider == "openaire":
            return self._openaire()
        source = access_paper_sites.site(self.doi)
        indexed = self.record.pmcid or self.record.pmid
        if provider in ("joss", "acl"):
            if not source or source.conference != (provider == "acl") or indexed:
                raise AccessIssue("not_applicable", "请选择该出版平台的 DOI。如有医学编号，请先核对 PMC 记录。")
            if not include_pdf:
                raise AccessIssue("missing_file", "该出版平台需要选择 PDF")
            return self._paper_site(source)
        if source and include_pdf and not indexed and provider in ("auto", "publisher"):
            try:
                return self._paper_site(source)
            except AccessIssue:
                if not self.attempts or not _interrupted(self.attempts[-1]):
                    raise
        frontiers = access_frontiers.registry_url(self.doi)
        if provider == "frontiers":
            if not frontiers:
                raise AccessIssue("not_applicable", "需要支持的 Frontiers 论文 DOI")
            pub = self._publication(self.record.pmcid) if self.record.pmcid else None
            return self._frontiers(frontiers, pub)
        if frontiers and provider == "auto" and not self.record.pmcid:
            try:
                return self._frontiers(frontiers, None)
            except AccessIssue as exc:
                if exc.code in _STOP:
                    raise
        registry = access_scielo.registry_url(self.doi)
        if provider == "scielo-xml":
            if not registry or self.record.pmcid:
                raise AccessIssue("not_applicable", "请选择没有 PMC 编号的 SciELO 文章")
            return self._scielo(registry, provider, include_pdf)
        if provider == "scielo":
            if not registry:
                raise AccessIssue("not_applicable", "需要支持的 SciELO 期刊 DOI")
            if not include_pdf:
                raise AccessIssue("missing_file", "SciELO 途径需要勾选 PDF")
            if self.record.pmcid:
                self._publication(self.record.pmcid)
            return self._scielo(registry, provider, include_pdf)
        if registry and not self.record.pmcid and (provider == "auto" or (include_pdf and provider == "publisher")):
            try:
                return self._scielo(registry, provider, include_pdf)
            except AccessIssue as exc:
                if exc.code in _STOP or exc.code == "pdf_identity":
                    raise
        if provider == "publisher":
            work = self._lookup_work()
            if work.pmcid:
                self._publication(work.pmcid)
            return self._journal(work, include_pdf)
        try:
            return self._find_xml(provider)
        except AccessIssue as exc:
            if (provider != "auto" or self.record.pmcid
                    or exc.code not in {"no_pmcid", "timeout", "network_error", "connection", "provider_paused",
                                        "dns", "not_found", "rate_limited", "http"}
                    or any(e["stage"] == "manifest" for e in self.attempts)):
                raise
        # A new service is useful only when this record has not already been checked by the graph.
        can_resolve = (not any(key.startswith("OpenAIRE:") for key in self.record.source_ids)
                       and access_openaire.supported(self.record)
                       and all(e.get("reason") in {"no_pmcid", "not_found", "provider_paused", "rate_limited"}
                               or _interrupted(e) for e in self.attempts))
        try:
            work = self._lookup_work()
        except AccessIssue as exc:
            if can_resolve and (exc.code in {"provider_paused", "rate_limited", "not_found"}
                                or _interrupted(self.attempts[-1])):
                return self._openaire()
            raise
        if work.pmcid:
            return self._find_xml("auto", known_id=work.pmcid)
        if can_resolve and work.is_open and not (work.files or work.manuscript or work.archive):
            return self._openaire()
        return self._journal(work, include_pdf)

    def _find_xml(self, provider: str, *, known_id: str = "") -> _Copy:
        record = self.record
        publisher = plos_file(self.doi, "manuscript")
        elife = access_elife.api_url(self.doi)
        if provider == "plos" and not publisher:
            raise AccessIssue("not_applicable", "这篇 DOI 不属于支持的 PLOS 期刊")
        if provider == "elife" and not elife:
            raise AccessIssue("not_applicable", "需要 eLife 论文的主 DOI")
        # Direct DOI access at the journal does not require an NCBI conversion.
        tried_journal = False
        if (publisher or elife) and not known_id and not record.pmcid and provider in {"auto", "plos", "elife"}:
            tried_journal = True
            try:
                if elife:
                    return self._elife(None)
                return self._read(publisher_name(self.doi), publisher, "", None)
            except AccessIssue as exc:
                if exc.code in _STOP or provider in {"plos", "elife"}:
                    raise
        pmcid = known_id or self._pmcid()
        try:
            pub = self._publication(pmcid)
        except AccessIssue as exc:
            if self._bound_pmid:
                raise  # Provisional identifiers always require the inventory.
            # Only a transient failure on the very first inventory lookup can
            # use a separate proof. Never override a previous version hold.
            event = self.attempts[-1]
            first_lookup = (event["stage"] == "manifest"
                            and sum(e["stage"] == "manifest" for e in self.attempts) == 1)
            outage = (first_lookup and (exc.code in {"connection", "timeout", "dns"}
                      or (exc.code == "http" and 500 <= (event.get("http") or 0) < 600)))
            if ((publisher or elife) and not tried_journal and provider in {"auto", "plos", "elife"}
                    and (outage or (first_lookup and exc.code == "network_error" and event.get("http") is None))):
                if elife:
                    return self._elife(None)
                return self._read(publisher_name(self.doi), publisher, pmcid, None)
            if (outage and provider in {"auto", "oai", "europepmc"}
                    and not any(e["platform"] == "Europe PMC" and e["status"] != "matched" for e in self.attempts)):
                return self._independent_read(provider, pmcid)
            raise
        if self._marked_title:
            if provider not in {"auto", "pmc"} or "xml" not in pub.files:
                raise AccessIssue("title_conflict", "断词差异需要开放清单及其对应的原文核对")
            return self._read("PMC Open Data", pub.files["xml"].url, pmcid, pub)
        if provider == "elife":
            return self._elife(pub)
        choices = []
        if publisher and not tried_journal and not known_id:
            choices.append(("plos", publisher_name(self.doi), publisher))
        if "xml" in pub.files:
            choices.append(("pmc", "PMC Open Data", pub.files["xml"].url))
        choices.extend([
            ("europepmc", "Europe PMC", f"{EUROPE}{pmcid}/fullTextXML"),
            ("oai", "PMC OAI-PMH", oai_url(pmcid)),
        ])
        reason = "missing_file"
        for kind, platform, url in choices:
            if provider not in {"auto", kind}:
                continue
            try:
                return self._read(platform, url, pmcid, pub)
            except AccessIssue as exc:
                if exc.code in _STOP:
                    raise
                if reason == "missing_file":
                    reason = exc.code
        if elife and not tried_journal and provider == "auto" and not self._bound_pmid:
            return self._elife(pub)
        raise AccessIssue(reason, "尚未获取可确认的正文")


def _new_destination(out: Path) -> None:
    from .discovery_bridge import _redirected
    target = out.absolute()
    if target.exists() or any(_redirected(p) for p in (target, *target.parents)):
        raise ValueError("请指定不含符号链接或联接点的新目录。")
    if any(p.exists() and not p.is_dir() for p in target.parents):
        raise ValueError("保存位置的上级路径应为目录。")


def _save(out: Path, report: dict, copy: _Copy | None, pdf: bytes | None, author: bytes | None = None,
          archive: dict[str, bytes] | None = None) -> None:
    """Only a complete directory has a receipt. Do not write to an existing directory."""
    _new_destination(out)
    out.mkdir(parents=True, exist_ok=False)
    files = {}
    if copy:
        files["article.xml"] = copy.raw
        if copy.original is not None:
            files["oai.xml"] = copy.original
            report["source_sha256"] = hashlib.sha256(copy.original).hexdigest()
        if copy.text is not None:
            files["reading.txt"] = copy.text
            report["text_sha256"] = hashlib.sha256(copy.text).hexdigest()
        if copy.text_url:
            report["text_source"] = copy.text_url
    if pdf is not None:
        files["article.pdf"] = pdf
    if author is not None:
        files["author-manuscript.pdf"] = author
    if archive:
        for file in ("archive.xml", "archive-reading.txt", "archive.pdf"):
            if file in archive:
                files[file] = archive[file]
    report["files"] = {key: {"bytes": len(data), "sha256": hashlib.sha256(data).hexdigest()}
                       for key, data in files.items()}
    files["access.json"] = (json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False) + "\n").encode("utf-8")
    created = []
    try:
        for filename, data in files.items():
            path = out / filename
            with path.open("xb") as stream:
                created.append(path)
                stream.write(data)
    except BaseException:
        for path in created:
            path.unlink(missing_ok=True)
        raise


def retrieve(record: Record, client: HttpClient, out: Path, *, timeout: int = 15,
             provider: str = "auto", include_pdf: bool = False, check_arxiv: bool = False,
             check_archives: bool = False) -> dict:
    """Save one inspectable copy. A failure after a valid selection produces an explanation only."""
    if not eligible(record):
        raise ValueError("请先核对题名、DOI、版本或书目冲突")
    _new_destination(out)
    if (provider not in PROVIDERS or type(timeout) is not int or not 1 <= timeout <= 120
            or type(include_pdf) is not bool or type(check_arxiv) is not bool or type(check_archives) is not bool
            or ((check_arxiv or check_archives) and provider != "auto")):
        raise ValueError("请确认全文来源和超时设置")
    if isinstance(client, ReadingClient):
        client.begin_record()
    request = _Request(record, client, timeout)
    report = {"schema_version": 1, "doi": request.doi, "pmcid": record.pmcid.upper(),
              "title": record.title, "provider": provider, "attempts": request.attempts,
              "pdf": {"status": "unavailable" if include_pdf else "not_requested"},
              "status": "unavailable", "ai_status": "pending", "science_approval": "none", "human_review": None}
    copy = None
    pdf = None
    author = None
    archive = None
    try:
        found = request.find(provider, include_pdf)
    except AccessIssue as exc:
        report.update(reason=exc.code)
        if include_pdf:
            report["pdf"].update(failure_reason(exc))
    else:
        if isinstance(found, _JournalCopy):
            pdf = found.raw
            report.update(status="matched_pending_review", source=found.url, platform=found.platform,
                          article_type=found.article_type, manifest_verified=False, license_code="CC BY",
                          text_origin="none", sha256=hashlib.sha256(pdf).hexdigest())
            report["pdf"].update(status="matched_pending_review", platform=found.platform, source=found.url,
                                 inventory_verified=False, notes=list(found.notes), pages=found.pages,
                                 printed_license=found.registration is None and not (found.paper and found.paper.site.conference))
            if paper := found.paper:
                receipt = paper.receipt()
                report.update(license_url=receipt["license_url"], license_code=receipt["license"])
                report["pdf"].update(license_record=receipt, printed_doi=not paper.site.conference)
            if version := found.registration:
                report["pdf"]["license_record"] = {"registry": version.registry, "pid": version.pid,
                                                     "version": "vor", "license": "CC BY 4.0",
                                                     "effective": version.effective}
        else:
            copy = found
    if request.work:
        work = request.work
        report["index"] = {"source": "OpenAlex", "work": work.url, "open": work.is_open,
                           "locations": len(work.files)}
        if work.manuscript and provider == "auto" and report.get("reason") == "no_confirmed_link":
            info = {"repository": "arXiv", "identifier": work.manuscript.identifier, "status": "indexed"}
            if check_arxiv:
                author = request.author_copy(work.manuscript, info, include_pdf)
            info["url"] = access_arxiv.landing(info["identifier"])
            report["author_version"] = info
    if (check_archives and not record.pmcid and report.get("reason") in {
            "no_confirmed_link", "publisher_pdf_available", "not_found", "timeout", "dns", "connection",
            "provider_paused", "rate_limited"}
            and not any(a["stage"] == "manifest" or a.get("reason") in _STOP | {"author_conflict", "pdf_identity"}
                        for a in request.attempts)):
        ref = request.work.archive if request.work else None
        graph = access_archive.graph_reference(record)
        if (graph and request.work and request.work.zenodo_listed
                and (not ref or ref.repository != "Zenodo" or ref.identifier != graph.identifier)):
            report["archive"] = {"repository": "Zenodo", "status": "conflict", "reason": "identifier_conflict"}
        else:
            if not ref and (not request.work or request.work.is_open):
                ref = graph
            if ref:
                info = {"repository": ref.repository, "status": "unconfirmed",
                        "index": "OpenAIRE" if ref.from_graph else "OpenAlex"}
                archive = request.archive_copy(ref, info, include_pdf and not author)
                report["archive"] = info
    if copy:
        pub = copy.version
        report.update(status="matched_pending_review", source=copy.url, platform=copy.platform,
                      manifest_verified=pub is not None, license_code=copy.article.license_code,
                      article_type=copy.article.article_type,
                      text_origin=copy.text_origin, sha256=hashlib.sha256(copy.raw).hexdigest())
        if copy.article.license_url:
            report["license_url"] = copy.article.license_url
        elif copy.platform == "PLOS ONE" and pub is None and copy.article.license_code == "CC BY":
            report["license_evidence"] = "plos_one_statement_without_version"
        elif copy.platform == "PLOS ONE" and pub is None and copy.article.license_code == "CC0":
            report["license_evidence"] = "plos_one_cc0_statement_without_version"
        if pub:
            report.update(pmcid=pub.pmcid, version=pub.version, manifest=pub.manifest_url)
            if request.graph:
                from .openaire_keyword import CREDIT
                report.update(pmid=pub.pmid, identifier_evidence="openaire_manifest_xml",
                              metadata_source=access_openaire.url(request.doi),
                              metadata_product=request.graph.product, metadata_credit=CREDIT)
                if request.graph.from_deposit:
                    report["pmcid_hint"] = "openaire_pmc_deposit"
                if request.graph.registry:
                    confirmation = {"registry": request.graph.registry, "version": "vor",
                                    "license": "CC BY 4.0", "effective": request.graph.registered_at}
                    if byline := request.graph.byline:
                        positions = [i + 1 for i, _ in byline.ids]
                        report["byline_confirmation"] = dict(confirmation, orcid_positions=positions,
                                                              family_first=bool(byline.names),
                                                              article_number=byline.number)
                    else:
                        report["serial_confirmation"] = confirmation
            elif request._bound_pmid:
                proof = "europe_line_break_manifest_xml" if request._marked_title else "europe_pair_manifest_xml"
                report.update(pmid=pub.pmid, identifier_evidence=proof,
                              metadata_source=europe_query(request.doi))
        elif copy.alternate_ids:
            pmcid, pmid = copy.alternate_ids
            report.update(pmcid=pmcid, pmid=pmid, version=1, metadata_source=europe_query(request.doi))
        else:
            report.update(pmcid="")
        if copy.scielo:
            report["publisher_version"] = copy.scielo.receipt()
            if copy.article.epub_date:
                report["publisher_version"].update(epub_date=copy.article.epub_date,
                                                   collection_year=copy.scielo.grant.year)
        if copy.frontiers:
            report["publisher_version"] = copy.frontiers.receipt()
        if copy.elife:
            version = copy.elife
            report["publisher_version"] = {"url": version.url, "version": version.number, "status": "vor",
                                           "version_doi": version.version_doi, "sha256": version.sha256}
        if include_pdf:
            pdf = request.pdf(copy, report["pdf"], provider)
    if isinstance(client, ReadingClient):
        report["request_count"] = client.request_count
    _save(out, report, copy, pdf, author, archive)
    return report


def _show_catalog(catalog, prefer_open: bool = False, previous=(), missing_pdf: bool = False,
                  include_pdf: bool = False, spread_platforms: bool = False, skip_pdf_from=(),
                  suggest_count: int | None = None, *, unfinished: bool = False) -> None:
    from . import access_history
    from .access_batch import MAX_SELECTED

    history = access_history.History()
    for folder in previous:
        history = access_history.inspect(catalog, folder, history)
    for folder in skip_pdf_from:
        history = access_history.skip_existing_pdfs(catalog, folder, history)
    include_pdf = include_pdf or missing_pdf
    prefer_open = prefer_open or spread_platforms
    limit = MAX_SELECTED if suggest_count is None else suggest_count
    if unfinished:
        history = history.check_pending()
    visible = history.unfinished if unfinished else None
    batch = catalog.suggest(limit, prefer_open=prefer_open, history=history, missing_pdf=missing_pdf,
                            include_pdf=include_pdf, spread_platforms=spread_platforms, visible=visible)
    print(f"本地查看，未联网。可选 {len(catalog.choices)} 篇，略过 {catalog.excluded} 篇。")
    if visible is not None:
        print(history.note(), f"只列出所选清单中未开始或中断的 {len(visible)} 篇。请先确认原任务已经结束。")
    elif missing_pdf:
        print(history.note(), "只列出已有正文、未勾选 PDF 或下载中断的论文。重新联网时仍会核对正文和许可。")
    elif previous:
        print(history.note(), "建议跳过已取得和已尝试的序号。仍可手选。")
    if skip_pdf_from:
        print(f"跨批去重命中 {len(history.other_pdf)} 篇已有出版版 PDF。仅从建议中跳过，仍可手选。")
    for choice in catalog.choices:
        if visible is not None and choice.number not in visible:
            continue
        if missing_pdf and choice.number not in history.missing_pdf:
            continue
        title = "".join(ch if ch.isprintable() else " " for ch in choice.title)
        mark = "★" if choice.number in batch else " "
        label = history.label(choice.number)
        marker = f"[{label}] " if label else ""
        source = f"   {choice.origin_note}" if choice.origins else ""
        hint = choice.reading_hint(include_pdf).label if prefer_open else ""
        if hint:
            source += f"   全文线索  {hint}"
        print(f"{mark} {choice.number}. {marker}{title}   {choice.identifiers}{source}")
    if spread_platforms:
        platforms = {c.reading_hint(include_pdf).platform for c in catalog.choices if c.number in batch} - {""}
        print(f"建议项有 {len(platforms)} 个平台的直接全文线索。按关键词分配名额，尽量分散平台。")
    if prefer_open:
        print("★ 优先有公开全文线索的文章。来信、评论等请手选。可读性仍需联网核对。")
    else:
        print("★ 按关键词和来源分配名额，重复项顺延。" if catalog.routes else "★ 未记录原始排序，优先列出带 PMC 编号的候选。")
    if batch:
        suffix = " --with-pdf" if include_pdf else ""
        print("请核对后自行选择。建议序号   --numbers " + ",".join(str(n) for n in batch) + suffix)


def _terminal_progress(message: str) -> None:
    # Keep stdout stable for scripts and send only count/size notices.
    if sys.stderr is not None and sys.stderr.isatty():
        print(message, file=sys.stderr, flush=True)


def main(argv=None) -> int:
    from . import access_batch
    from .access_report import reason
    parser = argparse.ArgumentParser(description="查询开放出版版本。按 DOI 和题名查单篇，或按初筛候选序号选篇。")
    parser.add_argument("--doi")
    parser.add_argument("--title")
    parser.add_argument("--pmcid", default="")
    parser.add_argument("--run", type=Path, help="已有初筛结果目录")
    parser.add_argument("--number", type=int, help="原清单候选序号，从 1 开始")
    parser.add_argument("--numbers", help="原清单中的候选序号，用逗号分隔，另存阅读清单")
    parser.add_argument("--list", action="store_true", help="仅在本地列出可选序号及分途径选篇建议，不联网")
    parser.add_argument("--shelf", action="store_true", help="仅在本地汇总同一初筛的已有阅读清单，不联网、不复制全文")
    parser.add_argument("--prefer-open", action="store_true", help="搭配 --list，建议优先选有公开全文线索的文章")
    parser.add_argument("--spread-platforms", action="store_true",
                        help="搭配 --list，在每个关键词内尽量选不同全文平台，已含 --prefer-open")
    parser.add_argument("--skip-pdf-from", action="append", type=Path, default=[], metavar="DIR",
                        help="搭配 --list，跳过其他阅读清单中已有出版版 PDF 的论文。可重复指定。")
    parser.add_argument("--suggest-count", type=int, metavar="N",
                        help=f"搭配 --list，建议 1 至 {access_batch.MAX_SELECTED} 篇，默认取满。")
    subset = parser.add_mutually_exclusive_group()
    subset.add_argument("--missing-pdf", action="store_true",
                        help="搭配 --list 和 --previous，只列出已有正文且可补选 PDF 的文章。")
    subset.add_argument("--unfinished", action="store_true",
                        help="搭配 --list 和 --previous，只列出旧清单里未开始或中断的论文。")
    parser.add_argument("--previous", action="append", type=Path, default=[],
                        help="搭配 --list 或 --shelf 核对同一初筛的旧阅读清单。可重复指定。")
    parser.add_argument("--out-dir", type=Path, help="联网时必填，须为新目录。--shelf 可省略，默认建在旧清单旁。")
    parser.add_argument("--via", choices=PROVIDERS, default="auto", help="指定正文来源，仍会核对必要的编号和许可")
    parser.add_argument("--with-pdf", action="store_true", help="核对并保留公开 PDF。搭配 --list 仅显示包含 PDF 途径的选篇建议，不下载")
    parser.add_argument("--check-arxiv", action="store_true",
                        help="自动查找未取得出版版时，另向 arXiv 核对作者稿版本。搭配 --with-pdf 可单独保留符合条件的作者稿。")
    parser.add_argument("--check-archives", action="store_true",
                        help="未取得出版版时，按已有线索核对 HAL、Zenodo 存档。合格存档与出版版分开保存。")
    parser.add_argument("--online", action="store_true", help="允许向 NCBI、PMC 开放数据、PMC OAI、PLOS、eLife、Frontiers、JOSS、ACL、Europe PMC、OpenAlex、OpenAIRE、Crossref 及支持的开放期刊发送公开编号")
    args = parser.parse_args(argv)
    try:
        if (args.skip_pdf_from or args.suggest_count is not None) and not args.list:
            parser.error("--skip-pdf-from 和 --suggest-count 只用于 --list，不会自动联网。")
        if args.spread_platforms and not args.list:
            parser.error("--spread-platforms 只用于 --list，不会自动联网。")
        if args.unfinished and not (args.list and args.previous):
            parser.error("--unfinished 需要同时指定 --list 和 --previous，仅供本地选篇。")
        if args.shelf:
            from . import access_shelf

            if (not args.run or not args.previous or args.list or args.prefer_open or args.missing_pdf
                    or args.number is not None or args.numbers is not None or args.doi or args.title or args.pmcid
                    or args.with_pdf or args.check_arxiv or args.check_archives or args.online or args.via != "auto"):
                parser.error("本地总清单只需 --shelf、--run 和一项或多项 --previous，可另指定 --out-dir。")
            plan = access_shelf.Request(access_batch.catalog(args.run), tuple(args.previous))
            result = access_shelf.build(plan, args.out_dir)
            print(result.message, result.report)
            return 0
        if args.missing_pdf and not (args.list and args.previous):
            parser.error("--missing-pdf 需要同时指定 --list 和 --previous，仅供本地选篇。")
        if args.list:
            if (not args.run or args.number is not None or args.numbers is not None or args.pmcid
                    or args.doi or args.title or args.check_arxiv or args.check_archives or args.online
                    or args.out_dir or args.via != "auto"):
                parser.error("查看本地候选只需 --run 和 --list。")
            _show_catalog(access_batch.catalog(args.run), args.prefer_open, args.previous, args.missing_pdf,
                          args.with_pdf, args.spread_platforms, args.skip_pdf_from, args.suggest_count,
                          unfinished=args.unfinished)
            return 0
        if args.previous:
            parser.error("--previous 只用于 --list 或 --shelf，不会自动联网。")
        if args.prefer_open:
            parser.error("--prefer-open 只用于 --list，不会自动联网。")
        if args.online and not args.out_dir:
            parser.error("联网获取正文需要用 --out-dir 指定一个新目录。")
        if args.via in ("publisher", "scielo", "joss", "acl") and not args.with_pdf:
            parser.error("该途径只提供 PDF，需要 --with-pdf。")
        if (args.check_arxiv or args.check_archives) and args.via != "auto":
            parser.error("--check-arxiv 和 --check-archives 仅适用于自动查找。")
        if args.numbers is not None:
            if not args.run or args.number is not None or args.doi or args.title or args.pmcid:
                parser.error("请只用 --run 和 --numbers 选择一组候选。")
            batch = access_batch.catalog(args.run).select(access_batch.parse_numbers(args.numbers),
                                                           include_pdf=args.with_pdf, provider=args.via,
                                                           check_arxiv=args.check_arxiv, check_archives=args.check_archives)
            if not args.online:
                print("未联网。确认后加 --online。")
                print(batch.preview())
                return 0
            result = access_batch.run(batch, args.out_dir, online=True, exact=True, progress=_terminal_progress)
            print(result.message, result.report)
            return 0 if result.checked == result.total else 1
        if args.run:
            if args.number is None or args.doi or args.title or args.pmcid:
                parser.error("请用 --run 和 --number 指定一篇候选")
            record = access_batch.selected_record(args.run, args.number, args.out_dir)
        else:
            if not args.title or not args.doi or args.number is not None:
                parser.error("请提供 --title 和 --doi，或选用 --run 和 --number")
            record = Record(args.title, doi=norm_doi(args.doi), pmcid=args.pmcid)
        if not eligible(record):
            parser.error("请先核对题名、DOI、版本和书目冲突。")
        if args.via == "openaire" and not access_openaire.supported(record):
            parser.error("请用 --run 选择有年份、署名和期刊资料的初筛候选。缺刊号的 dblp 记录还须具备卷、期和页码。")
        if not args.online:
            print("未联网。确认后加 --online。")
            choice = access_batch.Choice(0, record.title, record.year, norm_doi(record.doi), record.pmid, record.pmcid,
                                         confirm_serial=bool(access_openaire.supplementary_registry(record)),
                                         confirm_byline=bool(access_openaire.byline_registry(record)))
            print(access_batch.preview((choice,), args.via, args.with_pdf, args.check_arxiv, args.check_archives))
            return 0
        report = retrieve(record, ReadingClient(progress=_terminal_progress), args.out_dir,
                          provider=args.via, include_pdf=args.with_pdf, check_arxiv=args.check_arxiv, check_archives=args.check_archives)
    except (ValueError, OSError, NetworkError) as exc:
        parser.error(str(exc))
    print(report["status"], args.out_dir / "access.json")
    if report.get("reason"):
        print(reason(report["reason"], report["pdf"].get("identity_issue")))
    elif report["pdf"].get("reason"):
        print("已取得正文，未取得配套 PDF。", reason(report["pdf"]["reason"], report["pdf"].get("identity_issue")))
    if info := report.get("author_version"):
        from .access_report import author_note
        print(author_note(info), info["url"])
    if info := report.get("archive"):
        from .access_report import archive_note
        print(archive_note(info), info.get("url", ""))
    return 0 if report["status"] == "matched_pending_review" else 1


if __name__ == "__main__":
    raise SystemExit(main())
