"""Serial public reading requests. A publisher cannot redirect the user to an arbitrary URL."""
from __future__ import annotations

import re
import time
from threading import Event, Lock
from typing import Callable
from urllib.parse import parse_qs, urlsplit

from . import access_archive, access_arxiv, access_elife, access_frontiers, access_openaire, access_paper_sites, access_scielo
from . import access_scielo_article
from .access_sources import (
    CONVERTER, EUROPE, OAI, alex_url, converter_url, europe_query, oai_url, plos_file, versions_url,
)
from .core import norm_doi
from .net import HttpClient, NetworkError, Response, ServiceHealth, reject_access_check

MAX_REQUESTS = 12
_ARXIV_LOCK = Lock()
_ARXIV_NEXT: dict[str, float] = {}
_ALEX = "https://api.openalex.org/works/https://doi.org/"
_OJS = re.compile(r"/journals/index\.php/([a-z0-9-]+)/article/download/([0-9]+)/([0-9]+)")
_MDPI = re.compile(r"/[0-9X-]{9}/([0-9]+)/[0-9]+/([0-9]+)/pdf")
_PUBLIC_FILES = {
    "pmc-oa-opendata.s3.amazonaws.com": re.compile(r"/(PMC[1-9][0-9]*\.[1-9][0-9]{0,3})/\1\.(?:xml|txt|json|pdf)"),
    "rrpharmacology.ru": re.compile(r"/(?:article/[0-9]+/download/pdf/|index\.php/journal/article/download/[0-9]+/[0-9]+)"),
    "www.mdpi.com": _MDPI,
    "innovareacademics.in": _OJS,
    "theamericanjournals.com": re.compile(r"/index\.php/tajet/article/download/[1-9][0-9]*/[1-9][0-9]*/[1-9][0-9]*"),
    "www.matec-conferences.org": re.compile(r"/articles/matecconf/pdf/[0-9]{4}/[0-9]+/matecconf_[a-zA-Z0-9_-]+\.pdf"),
    "link.springer.com": re.compile(r"/content/pdf/10\.(?:1007|1186)/[a-zA-Z0-9._-]+\.pdf"),
}


def public_file_url(url: str) -> bool:
    """The URL must be a known direct file endpoint, without a session, proxy or login."""
    if not isinstance(url, str) or not url.isascii() or "#" in url or url.endswith("?") or any(ord(c) <= 32 or ord(c) == 127 for c in url):
        return False
    try:
        parsed = urlsplit(url)
    except ValueError:
        return False
    pattern = _PUBLIC_FILES.get(parsed.netloc)
    return bool(pattern and parsed.scheme == "https" and not parsed.fragment and pattern.fullmatch(parsed.path)
                and (not parsed.query or (parsed.netloc == "www.mdpi.com"
                                            and re.fullmatch("version=[0-9]{1,15}", parsed.query))))


def _plos_doi(url: str, kind: str) -> str:
    if not url.startswith("https://journals.plos.org/"):
        return ""
    parts = parse_qs(urlsplit(url).query)
    doi = parts.get("id", [""])[0]
    return doi if url == plos_file(doi, kind) else ""


def reading_redirect(source: str, target: str) -> bool:
    """Allow one transfer to the same publication's file server, never an identity provider."""
    if not all(isinstance(url, str) and url.isascii() for url in (source, target)):
        return False
    try:
        before, after = urlsplit(source), urlsplit(target)
    except ValueError:
        return False
    if (before.scheme != "https" or after.scheme != "https" or before.fragment or after.fragment
            or any(ord(ch) <= 32 or ord(ch) == 127 or ch == "\\" for ch in source + target)):
        return False
    if after.netloc == "plos-corpus-prod.storage.googleapis.com":
        for kind, suffix in (("manuscript", "xml"), ("printable", "pdf")):
            if doi := _plos_doi(source, kind):
                name = doi.removeprefix("10.1371/journal.")
                return bool(re.fullmatch(f"/{re.escape(doi)}/[1-9][0-9]*/{re.escape(name)}\\.{suffix}", after.path))
    if (access_scielo.redirect(source, target) or access_scielo_article.redirect(source, target)
            or access_frontiers.redirect(source, target)):
        return True
    if not public_file_url(source):
        return False
    if before.netloc == "innovareacademics.in" and after.netloc == "journals.innovareacademics.in":
        return after.path == before.path.removeprefix("/journals")
    if before.netloc == "www.mdpi.com" and after.netloc == "mdpi-res.com":
        volume, article = _MDPI.fullmatch(before.path).groups()
        return bool(re.fullmatch(r"/d_attachment/[a-zA-Z0-9_-]+/([a-zA-Z0-9_-]+-0*" + volume + "-0*" + article
                                 + r")/article_deploy/\1(?:-v[0-9]+)?\.pdf", after.path))
    return False


def _metadata_endpoint(url: str, query: str) -> bool:
    """Rebuild a single identifier request, including all option names and values."""
    if url.startswith(_ALEX):
        doi = norm_doi(url[len("https://api.openalex.org/works/"):])
        return bool(doi and url == alex_url(doi))
    if not url.startswith((CONVERTER + "?", OAI + "?", EUROPE + "search?")):
        return False
    parts = parse_qs(query, strict_parsing=True, max_num_fields=4, errors="strict")
    if url.startswith(CONVERTER):
        key = parts.get("ids", [""])[0]
        if key.startswith("PMC"):
            return url == versions_url(key)
        return bool(key and key == norm_doi(key) and url == converter_url(key))
    if url.startswith(OAI):
        identifier = parts.get("identifier", [""])[0]
        return url == oai_url("PMC" + identifier.rsplit(":", 1)[-1])
    match = re.fullmatch(r'DOI:"([^"]+)"', parts.get("query", [""])[0])
    return bool(match and match[1] == norm_doi(match[1]) and url == europe_query(match[1]))


def _endpoint(url: str) -> bool:
    if not isinstance(url, str) or not url.isascii() or "#" in url or len(url) > 8192:
        return False
    try:
        p = urlsplit(url)
        if p.fragment or any(ord(c) <= 32 or c == "\\" for c in url) or ".." in p.path.split("/"):
            return False
        return bool(public_file_url(url) or access_elife.endpoint(url) or access_arxiv.endpoint(url)
                    or access_frontiers.endpoint(url) or access_paper_sites.endpoint(url) or access_openaire.endpoint(url)
                    or access_scielo_article.endpoint(url)
                    or _metadata_endpoint(url, p.query) or access_archive.endpoint(url) or access_scielo.endpoint(url)
                    or re.fullmatch(re.escape(EUROPE) + r"PMC[1-9][0-9]*/fullTextXML", url)
                    or _plos_doi(url, "manuscript") or _plos_doi(url, "printable"))
    except (ValueError, TypeError):
        return False


class ReadingClient(HttpClient):
    """One instance per job, shared across selections. Includes redirects in the budget."""

    def __init__(self, cancelled: Event | None = None, *, progress: Callable[[str], None] | None = None):
        super().__init__(email="", retries=0, redirect_policy=self._redirect)
        self.cancelled = cancelled if cancelled is not None else Event()
        self.progress = progress
        self._health = ServiceHealth()
        self.paused = self._health.paused
        self._next: dict[str, float] = {}
        self.request_count = 0
        self._host = ""

    def begin_record(self):
        self.request_count = 0

    def _before(self, url: str):
        host = urlsplit(url).netloc
        if self.cancelled.is_set():
            raise NetworkError("stopped", category="cancelled")
        if self.request_count >= MAX_REQUESTS:
            raise NetworkError("record request limit", category="request_limit")
        if host in self.paused:
            raise NetworkError("service temporarily unavailable", category="provider_paused")
        wait = self._next.get(host, 0.0) - time.monotonic()
        if wait > 0 and self.cancelled.wait(wait):
            raise NetworkError("stopped", category="cancelled")
        interval = 2.2 if host in {"zenodo.org", "api.archives-ouvertes.fr", "api.openaire.eu"} else 1.0
        if host in {access_frontiers.HOST, access_scielo_article.HOST, "joss.theoj.org", "aclanthology.org"}:
            interval = 5.2
        self._next[host] = time.monotonic() + interval
        self.request_count += 1
        self._host = host

    def _redirect(self, source: str, target: str) -> bool:
        if not reading_redirect(source, target):
            return False
        self._before(target)
        return True

    def _read_bounded(self, response, max_bytes: int) -> bytes:
        # A socket timeout alone does not stop a server trickling a few bytes at a time.
        start = time.monotonic()
        deadline = start + 240
        next_notice = start + 1.5

        def check():
            if self.cancelled.is_set():
                raise NetworkError("stopped during transfer", category="cancelled")
            if time.monotonic() >= deadline:
                raise NetworkError("file read budget elapsed", category="timeout")

        def received(size: int, expected: int | None):
            nonlocal next_notice
            now = time.monotonic()
            if now < next_notice or now >= deadline or self.cancelled.is_set():
                return
            next_notice = now + 1.5
            count = f"{size:,}" if expected is None else f"{size:,} / {expected:,}"
            self.progress(f"本次请求已接收 {count} 字节，尚未核对。")

        body = super()._read_bounded(response, max_bytes, before_read=check,
                                     progress=received if self.progress is not None else None)
        check()
        return body

    def request(self, url: str, *, scielo_article: access_scielo_article.Version | None = None, **kwargs) -> Response:
        selected = (_endpoint(url) if scielo_article is None else access_scielo_article.valid_file(scielo_article, url))
        if kwargs.get("data") is not None or not selected:
            raise NetworkError("not a public reading service", category="outside_selection")
        if access_openaire.endpoint(url):
            kwargs["max_bytes"] = min(kwargs.get("max_bytes", 2 * 1024 * 1024), 2 * 1024 * 1024)
        if access_arxiv.endpoint(url):
            return self._arxiv(url, **kwargs)
        self._before(url)
        return self._send(url, **kwargs)

    def arxiv_titles(self, term: str, size: int) -> Response:
        """Use only the title query builder, never accept a URL from a capture."""
        from . import arxiv_feed

        return self._arxiv(arxiv_feed.url(term, size), timeout=30, accept="application/atom+xml",
                           max_bytes=arxiv_feed.LIMIT)

    def arxiv_ids(self, identifiers: tuple[str, ...]) -> Response:
        from . import arxiv_feed

        return self._arxiv(arxiv_feed.ids_url(identifiers), timeout=30, accept="application/atom+xml",
                           max_bytes=arxiv_feed.LIMIT)

    def _arxiv(self, url: str, **kwargs) -> Response:
        # Search and author-copy checks share the provider quota within this process.
        host = urlsplit(url).netloc
        with _ARXIV_LOCK:
            self._next[host] = _ARXIV_NEXT.get(host, 0)
            self._before(url)
            _ARXIV_NEXT[host] = time.monotonic() + (16 if host == "arxiv.org" else 3.2)
            return self._send(url, **kwargs)

    def _send(self, url: str, **kwargs) -> Response:
        try:
            response = super().request(url, **kwargs)
            reject_access_check(response.body)
        except NetworkError as exc:
            self._health.observe(self._host, exc)
            raise
        self._health.observe(self._host)
        return response
