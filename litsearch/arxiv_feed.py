"""Bounded title and identifier searches for arXiv e-prints, separate from publication discovery."""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime
from urllib.parse import urlencode

from .access_arxiv import _ATOM, _AX, _HOLD, _SEARCH, _VERSION, Version, _value
from .access_checks import AccessIssue, parse_xml
from .article_ids import valid_arxiv_id
from .core import norm_doi, title_key, title_notice

MAX_IDS = 10
LIMIT = 2 * 1024 * 1024
API = "https://export.arxiv.org/api/query?"
# Use the official query grammar. No link from a received feed is used as a request URL.
# https://info.arxiv.org/help/api/user-manual.html


def url(term: str, size: int) -> str:
    if (not isinstance(term, str) or not re.fullmatch(r"[^\W_][\w .+\-]{0,119}", term)
            or " ".join(term.split()) != term or not title_key(term)
            or type(size) is not int or size not in (20, 50)):
        raise ValueError("arXiv 仅支持每行一个公开短语，可含空格、点、加号和连字符。")
    return API + urlencode({"search_query": f'ti:"{term}"', "start": 0, "max_results": size,
                            "sortBy": "relevance", "sortOrder": "descending"})


def ids_url(identifiers: tuple[str, ...]) -> str:
    """Look up current versions in one official request. Only caller-selected base IDs."""
    if (not isinstance(identifiers, tuple) or not 1 <= len(identifiers) <= MAX_IDS
            or any(not valid_arxiv_id(k) for k in identifiers)
            or len(set(identifiers)) != len(identifiers)):
        raise ValueError(f"请给出 1 至 {MAX_IDS} 个不同的 arXiv 编号，如 arXiv:2305.12345。不要带版本号或链接。")
    return API + urlencode({"id_list": ",".join(identifiers), "max_results": len(identifiers)})


@dataclass(frozen=True)
class Paper:
    identifier: str
    title: str
    authors: tuple[str, ...]
    submitted: str
    updated: str
    doi: str  # Third-party reference only. Never asserted to be a publisher match.
    notice: bool

    @property
    def version(self) -> Version:
        return Version(self.identifier, False)


@dataclass(frozen=True)
class Page:
    total: int
    entries: tuple[Paper, ...]


def _date(value: str) -> str:
    if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z", value):
        raise ValueError("invalid timestamp")
    datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ")
    return value


def _identifier(node) -> str:
    match = re.fullmatch(r"https?://arxiv\.org/abs/(" + _VERSION + ")", _value(node, _ATOM + "id"))
    if not match:
        raise ValueError("invalid version")
    return match[1]


def _paper(node) -> Paper:
    version = Version(_identifier(node), False)
    title = _value(node, _ATOM + "title")
    authors = tuple(_value(a, _ATOM + "name") for a in node.findall(_ATOM + "author"))
    submitted = _date(_value(node, _ATOM + "published"))
    updated = _date(_value(node, _ATOM + "updated"))
    if (not title_key(title) or len(title) > 2000 or not 1 <= len(authors) <= 500
            or any(len(a) > 256 for a in authors) or submitted > updated):
        raise ValueError("incomplete citation")
    comment = _value(node, _AX + "comment") if node.findall(_AX + "comment") else ""
    notice = bool(title_notice(title) or _HOLD.search(" ".join((title, comment, _value(node, _ATOM + "summary")))))
    doi = _value(node, _AX + "doi") if node.findall(_AX + "doi") else ""
    if doi and (not norm_doi(doi) or norm_doi(doi) != doi.casefold() or len(doi) > 256):
        raise ValueError("ambiguous DOI")
    expected = {("alternate", "text/html", "", version.page),
                ("related", "application/pdf", "pdf", version.pdf)}
    if doi:
        expected.add(("related", "", "doi", "https://doi.org/" + doi))
    links = [(a.get("rel"), a.get("type", ""), a.get("title", ""), a.get("href"))
             for a in node.findall(_ATOM + "link")]
    if len(links) != len(expected) or set(links) != expected:
        raise ValueError("version link mismatch")
    return Paper(version.identifier, title, authors, submitted, updated, norm_doi(doi), notice)


def _envelope(body: bytes, label: str, size: int) -> tuple[int, list]:
    if len(body) > LIMIT or b"<!DOCTYPE" in body:
        raise ValueError("unexpected arXiv XML")
    feed = parse_xml(body)
    total = _value(feed, _SEARCH + "totalResults")
    if (feed.tag != _ATOM + "feed" or _value(feed, _ATOM + "title") != label
            or not re.fullmatch(r"(?:0|[1-9][0-9]{0,8})", total)
            or _value(feed, _SEARCH + "startIndex") != "0"
            or _value(feed, _SEARCH + "itemsPerPage") != str(size)):
        raise AccessIssue("invalid_metadata", "arXiv 检索词、数量或页码不符")
    nodes = feed.findall(_ATOM + "entry")
    if len(nodes) != min(size, int(total)):
        raise ValueError("incomplete page")
    return int(total), nodes


def parse(body: bytes, term: str, size: int) -> Page:
    """Validate the response envelope even when the result set is empty."""
    label = f'arXiv Query: search_query=ti:"{term}"&id_list=&start=0&max_results={size}'
    total, nodes = _envelope(body, label, size)
    papers = tuple(_paper(node) for node in nodes)
    if len({p.identifier.split("v")[0] for p in papers}) != len(papers):
        raise ValueError("duplicate arXiv entries")
    return Page(total, papers)


def parse_ids(body: bytes, identifiers: tuple[str, ...]) -> tuple[Page, dict[str, str]]:
    """Validate the complete set first. A bad citation can only hold its own unambiguous ID."""
    ids_url(identifiers)
    size = len(identifiers)
    label = f'arXiv Query: search_query=&id_list={",".join(identifiers)}&start=0&max_results={size}'
    total, nodes = _envelope(body, label, size)
    by_id = {_identifier(node).split("v")[0]: node for node in nodes}
    if total != size or set(by_id) != set(identifiers):
        raise ValueError("arXiv 返回的编号与本次指定的编号不完全一致")
    entries, held = [], {}
    for key in identifiers:
        try:
            paper = _paper(by_id[key])
        except ValueError:
            held[key] = "书目、关联 DOI 或版本链接无效"
            continue
        if paper.notice:
            held[key] = "可能有撤回或出版通知"
        else:
            entries.append(paper)
    return Page(total, tuple(entries)), held


def combine(pages: dict[str, Page]) -> tuple[list[tuple[Paper, tuple[str, ...]]], dict[str, str]]:
    """One unambiguous version per base ID. A notice in any result takes precedence."""
    seen = {}
    matches: dict[str, list[str]] = {}
    held = {}
    for term, page in pages.items():
        phrase = title_key(term)
        for paper in page.entries:
            key = paper.identifier.split("v")[0]
            if seen.setdefault(key, paper) != paper:
                held.setdefault(key, "同一编号的版本或题录不一致")
            if paper.notice:
                held[key] = "可能有撤回或出版通知"
            if phrase and re.search(r"(?<!\w)" + re.escape(phrase) + r"s?(?!\w)", title_key(paper.title)):
                matches.setdefault(key, []).append(term)
    rows = []
    for key, paper in seen.items():
        if key not in matches:
            held.setdefault(key, "题名未匹配检索短语")
        if key not in held:
            rows.append((paper, tuple(matches[key])))
    return rows, held
