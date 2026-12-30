"""Identifier + metadata verification. A missing index hit never proves fabrication."""
from __future__ import annotations

import hashlib
import json
import re
from collections import OrderedDict
from collections.abc import Iterable
from concurrent.futures import Future
from dataclasses import dataclass
from datetime import date, datetime, timezone
from pathlib import Path
from threading import Lock
from typing import Any, NoReturn
from urllib.parse import quote, urlencode

from .core import (CITATION_LABELS, article_number, citation_conflicts, doi_url, key_for, norm_doi, norm_title,
                   registry_label, standard_numbers, title_key, title_notice)
from .article_ids import IdentifierIssue, check_epmc_ids, valid_pmcid, valid_pmid
from .author_checks import lead_matches, registry_disagreements, validate_names
from .jsonio import loads
from .models import OUTSIDE_SNAPSHOT_SCOPE, SOURCE_QUARANTINE, AuditEvent, Record
from .net import HttpClient, NetworkError, registry_failed
from .outputs import _atomic_write_text
from .source_notices import (INCOMPLETE, NON_NOTICE_LINKS, article_link, distinct_links,
                             incomplete_notices, notice_kind, typed_notices)

EPMC_SEARCH = "https://www.ebi.ac.uk/europepmc/webservices/rest/search?"
_CROSSREF_WORKS = "https://api.crossref.org/works"
_CROSSREF_NOTICE_FIELDS = ("updated-by", "update-to")
_EPMC_NOTICE_FIELDS = ("commentCorrectionList", "pubTypeList")


def _epmc_results(data: dict) -> tuple[list[dict], bool]:
    """Validate result structure. An incomplete container can only supply warnings."""
    container = data.get("resultList")
    if (not isinstance(container, dict) or registry_failed(data)
            or "result" in data or any(k in obj for obj in (data, container) for k in _EPMC_NOTICE_FIELDS)):
        raise NetworkError("Europe PMC 返回状态或通知位置无效")
    count, items = data.get("hitCount"), container.get("result")
    if (type(count) is not int or not 0 <= count <= 100 or not isinstance(items, list)
            or len(items) != count or any(not isinstance(item, dict) for item in items)):
        raise NetworkError("Europe PMC 返回结构无效")
    return items, registry_failed(container)


def _failed_empty_check(url: str, data: dict) -> bool:
    """Only retry empty, unusable identity snapshots. Never discard a returned row."""
    if any(data.get(k) for k in (*_CROSSREF_NOTICE_FIELDS, *_EPMC_NOTICE_FIELDS, "items", "result")):
        return False
    if url.startswith(_CROSSREF_WORKS + "/"):
        message = data.get("message")
        if isinstance(message, dict) and registry_failed(message):
            return message.keys() <= {"error", "errors", "errorCode", "errorMessage", "status"}
        return not message or isinstance(message, str)
    if url.startswith(_CROSSREF_WORKS + "?filter=updates%3A") and url.endswith("&rows=100"):
        message = data.get("message")
        if not isinstance(message, dict):
            return not message or isinstance(message, str)
        if any(message.get(field) for field in ("items", *_CROSSREF_NOTICE_FIELDS)):
            return False
        try:
            _crossref_message(data, "work-list")
        except NetworkError:
            return True
        count = message.get("total-results")
        return registry_failed(message) or type(count) is not int or count != 0 or message.get("items") != []
    # The keyword search also uses this store, with a cursor. It must remain
    # subject to its own pagination and retry budgets.
    if (url.startswith((EPMC_SEARCH + "query=DOI%3A", EPMC_SEARCH + "query=EXT_ID%3A"))
            and url.endswith("&format=json&resultType=core&pageSize=100")):
        container = data.get("resultList")
        if not isinstance(container, dict):
            return not container or isinstance(container, str)
        if any(container.get(k) for k in ("result", *_EPMC_NOTICE_FIELDS)):
            return False
        try:
            _, failed = _epmc_results(data)
            return failed
        except NetworkError:
            return True
    return False


def _canonical_bytes(value: Any) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False).encode()


def _digest(value: Any) -> str:
    return hashlib.sha256(_canonical_bytes(value)).hexdigest()


@dataclass(frozen=True)
class _CachedMetadata:
    data: bytes
    fetched_at: str
    digest: str

    def fresh(self, max_age_days: int) -> bool:
        age = (datetime.now(timezone.utc) - datetime.fromisoformat(self.fetched_at)).total_seconds()
        return 0 <= age <= max_age_days * 86400

    def unpack(self, url: str) -> tuple[dict, dict]:
        # Callers may normalize or mutate their copy. No mutable data is shared.
        return json.loads(self.data), {"url": url, "fetched_at_utc": self.fetched_at, "sha256": self.digest}


@dataclass(frozen=True)
class SnapshotScope:
    """The only lookups and acquisition interval allowed for one offline replay."""
    directory: Path
    urls: frozenset[str]
    started: datetime
    completed: datetime


class MetadataStore:
    """Share concurrent fetches per URL, with bounded, immutable in-memory payloads."""
    def __init__(self, directory: Path, client: HttpClient | None, *, offline: bool = False,
                 refresh: bool = False, max_age_days: int = 7, memory_bytes: int = 8 * 1024 * 1024,
                 scope: SnapshotScope | None = None) -> None:
        if type(memory_bytes) is not int or memory_bytes < 0:
            raise ValueError("memory_bytes must be a non-negative integer")
        if scope is not None and (not offline or client is not None or refresh or max_age_days > 7
                                  or directory != scope.directory):
            raise ValueError("旧核验快照只能在原目录中离线读取，有效期最多 7 天。")
        self.scope = scope
        self.directory, self.client = directory, client
        self.offline, self.refresh, self.max_age_days = offline, refresh, max_age_days
        self._memory_limit = memory_bytes
        self._memory_size = 0
        self._memory: OrderedDict[str, _CachedMetadata] = OrderedDict()
        self._in_flight: dict[str, Future[_CachedMetadata]] = {}
        self._refreshed: dict[str, tuple[str, str]] = {}
        self._failed_checks_seen: set[str] = set()
        self._lock = Lock()
        self._counts = dict(network=0, disk_hits=0, memory_hits=0, coalesced=0, offline_misses=0,
                            incomplete_rechecks=0)
        if scope is not None:
            self._counts["outside_selection"] = 0

    def stats(self) -> dict[str, int]:
        with self._lock:
            return {**self._counts, "memory_bytes": self._memory_size, "memory_limit": self._memory_limit}

    def get(self, url: str) -> tuple[dict, dict]:
        if self.scope is not None and url not in self.scope.urls:
            self._miss(outside=True)
        key = hashlib.sha256(url.encode()).hexdigest()
        with self._lock:
            cached = self._memory.get(key)
            if cached is not None and cached.fresh(self.max_age_days):
                self._memory.move_to_end(key)
                self._counts["memory_hits"] += 1
            else:
                if cached is not None:
                    self._memory_size -= len(self._memory.pop(key).data)
                cached = None
                pending = self._in_flight.get(key)
                owner = pending is None
                if owner:
                    pending = self._in_flight[key] = Future()
                else:
                    self._counts["coalesced"] += 1
        # Neither the local filesystem nor the network is accessed under the lock.
        if cached is not None:
            return cached.unpack(url)
        if not owner:
            return pending.result().unpack(url)
        try:
            loaded = self._load(url, key)
            with self._lock:
                size = len(loaded.data)
                if size <= self._memory_limit:
                    while len(self._memory) >= 256 or self._memory_size + size > self._memory_limit:
                        self._memory_size -= len(self._memory.popitem(last=False)[1].data)
                    self._memory[key] = loaded
                    self._memory_size += size
            pending.set_result(loaded)
        except BaseException as exc:
            pending.set_exception(exc)
            raise
        finally:
            with self._lock:
                del self._in_flight[key]
        return loaded.unpack(url)

    def _miss(self, *, outside: bool = False) -> NoReturn:
        with self._lock:
            self._counts["offline_misses"] += 1
            if outside:
                self._counts["outside_selection"] += 1
        if outside:
            raise NetworkError(OUTSIDE_SNAPSHOT_SCOPE, category="cache_miss")
        raise NetworkError("没有未过期、校验完整的本地元数据快照，身份保持未核实", category="cache_miss")

    def _load(self, url: str, key: str) -> _CachedMetadata:
        path = self.directory / f"{key}.json"
        if self.scope is not None:
            from .discovery_bridge import _redirected
            try:
                if _redirected(path):
                    self._miss()
            except OSError:
                self._miss()
        incomplete = None
        with self._lock:
            refreshed = self._refreshed.get(key)
            can_recheck = (not self.offline and not self.refresh and self.client is not None
                           and key not in self._failed_checks_seen)
        if (not self.refresh or refreshed) and path.is_file():
            try:
                if path.stat().st_size > 30 * 1024 * 1024:
                    raise ValueError("snapshot too large")
                saved = loads(path.read_bytes())
                if saved["url"] != url or not isinstance(saved["data"], dict):
                    raise ValueError("snapshot metadata mismatch")
                if self.scope is not None:
                    captured = datetime.fromisoformat(saved["fetched_at_utc"])
                    if not self.scope.started <= captured <= self.scope.completed:
                        raise ValueError("snapshot outside the selected run")
                raw = _canonical_bytes(saved["data"])
                cached = _CachedMetadata(raw, saved["fetched_at_utc"], hashlib.sha256(raw).hexdigest())
                if (cached.digest == saved["sha256"] and cached.fresh(self.max_age_days)
                        and (not self.refresh or refreshed == (cached.fetched_at, cached.digest))):
                    if can_recheck and _failed_empty_check(url, saved["data"]):
                        incomplete = saved
                    else:
                        with self._lock:
                            self._counts["disk_hits"] += 1
                        return cached
            except (ValueError, OSError, KeyError, TypeError, OverflowError):
                pass  # Corrupt or expired snapshots cannot support a verification.
        if self.offline or self.client is None:
            self._miss()
        with self._lock:
            self._counts["network"] += 1
            if incomplete is not None:
                self._counts["incomplete_rechecks"] += 1
                self._failed_checks_seen.add(key)
        data = self.client.get_json(url)
        if not isinstance(data, dict):
            raise NetworkError("注册服务未返回有效的元数据对象")
        if can_recheck and incomplete is None and _failed_empty_check(url, data):
            # A fresh failure may be retried on the next run, never in a loop
            # on a duplicate record or after eviction from the memory cache.
            with self._lock:
                self._failed_checks_seen.add(key)
        raw = _canonical_bytes(data)
        digest = hashlib.sha256(raw).hexdigest()
        if incomplete is not None and digest == incomplete["sha256"]:
            # The same service failure should not create copies or extend its lifetime.
            return _CachedMetadata(raw, incomplete["fetched_at_utc"], digest)
        cached = _CachedMetadata(raw, datetime.now(timezone.utc).isoformat(), digest)
        snapshot = {"url": url, "fetched_at_utc": cached.fetched_at, "sha256": cached.digest, "data": data}
        self.directory.mkdir(parents=True, exist_ok=True)
        if incomplete is not None:
            archive = self.directory / "incomplete" / f"{_digest(incomplete)}.json"
            archive.parent.mkdir(exist_ok=True)
            _atomic_write_text(archive, json.dumps(incomplete, ensure_ascii=False, allow_nan=False, separators=(",", ":")))
        _atomic_write_text(path, json.dumps(snapshot, ensure_ascii=False, allow_nan=False, separators=(",", ":")))
        if self.refresh:
            with self._lock:
                self._refreshed[key] = (cached.fetched_at, cached.digest)
        return cached


def epmc_record(item: dict) -> Record:
    check_epmc_ids(item)
    publication = item.get("pubTypeList")
    types = publication.get("pubType") if isinstance(publication, dict) else None
    journal_info = item.get("journalInfo") or {}
    journal = journal_info.get("journal") or {}
    author_items = (item.get("authorList") or {}).get("author") or []
    authors = [str(author.get("fullName") or author.get("collectiveName")
                   or " ".join(filter(None, [author.get("firstName"), author.get("lastName")])))
               for author in author_items if isinstance(author, dict)]
    rec = Record(title=norm_title(item.get("title") or ""), doi=norm_doi(item.get("doi")),
                 year=str(item.get("pubYear") or ""), abstract=norm_title(item.get("abstractText") or ""),
                 authors=[a for a in authors if a], journal=str(journal.get("title") or ""),
                 volume=str(journal_info.get("volume") or ""), issue=str(journal_info.get("issue") or ""),
                 pages=str(item.get("pageInfo") or ""),
                 standard_numbers=standard_numbers([journal.get("issn"), journal.get("essn")]),
                 pmid=str(item.get("id") or "") if item.get("source") == "MED" else "",
                 pmcid=(item.get("pmcid") or (item["id"] if item.get("source") == "PMC" else "")).upper(),
                 publication_types=[t for t in types if isinstance(t, str) and t.strip()] if isinstance(types, list) else [],
                 source_ids=[f"EuropePMC:{item.get('source', '')}:{item.get('id', '')}"])
    # Check the first observation as well as any subsequent registry lookup.
    # A later empty result cannot repair a malformed source relationship.
    related = []
    _, _, complete = _publication_signals(item, "europepmc", related=related)
    for row in related:
        link = article_link("europepmc", row["type"], row.get("pmid"), rec.pmid)
        if link is not None:
            rec.source_notices.append(link)
        else:
            complete = False
    if not complete:
        rec.source_notices.append({"source": "europepmc", "type": INCOMPLETE})
    rec.source_notices = distinct_links(rec.source_notices)
    rec.url = doi_url(rec.doi) if rec.doi else (
        f"https://europepmc.org/article/{item.get('source', '')}/{item.get('id', '')}")
    for link in (item.get("fullTextUrlList") or {}).get("fullTextUrl") or []:
        if link.get("documentStyle", "").lower() == "pdf" and link.get("availabilityCode") == "OA":
            if isinstance(link.get("url"), str):
                rec.pdf_urls.append(link["url"])
    return rec


def _identity_title(title: str) -> str:
    key = title_key(title)
    # XML subscript spacing: B5, B 5 and B(5) are the same typography.
    # Do not remove arbitrary words, chapter numbers, or allow fuzzy titles.
    return re.sub(r"\b([a-z])\s+(\d+)\b", r"\1\2", key)


def _calendar_date(parts: list) -> str:
    """Validate the supplied precision without inventing a missing month or day."""
    if not 1 <= len(parts) <= 3 or any(type(p) is not int or not 1 <= p <= 9999 for p in parts):
        return ""
    try:
        checked = date(*(parts + [1] * (3 - len(parts))))
    except ValueError:
        return ""
    return checked.isoformat()[:4 + 3 * (len(parts) - 1)]


def crossref_date(field: object) -> str:
    parts = field.get("date-parts") if isinstance(field, dict) else None
    if not isinstance(parts, list) or len(parts) != 1 or not isinstance(parts[0], list):
        return ""
    return _calendar_date(parts[0])


def indexed_date(field: object) -> str:
    if type(field) is int and 1000 <= field <= 9999:
        return str(field)
    if isinstance(field, str) and re.fullmatch(r"[0-9]{4}(?:-[0-9]{2}){0,2}", field):
        return _calendar_date([int(n) for n in field.split("-")])
    return ""


def _publication_years(payload: dict, source: str = "") -> set[str]:
    dates = set()
    if source in ("", "crossref"):
        dates.update(crossref_date(payload.get(k))
                     for k in ("published", "published-print", "published-online", "issued"))
    if source in ("", "europepmc"):
        dates.update(indexed_date(payload.get(k))
                     for k in ("pubYear", "firstPublicationDate", "electronicPublicationDate"))
        journal = payload.get("journalInfo")
        if isinstance(journal, dict):
            dates.update(indexed_date(journal.get(k)) for k in ("yearOfPublication", "printPublicationDate"))
    return {value[:4] for value in dates if value}


def _display_dates(payload: dict, source: str) -> dict[str, str]:
    """Keep the reported precision and distinguish online, print and generic publication dates."""
    if source == "crossref":
        dates = {"online": crossref_date(payload.get("published-online")),
                 "print": crossref_date(payload.get("published-print"))}
    else:
        journal = payload.get("journalInfo")
        dates = {"online": indexed_date(payload.get("electronicPublicationDate")),
                 "print": indexed_date(journal.get("printPublicationDate")) if isinstance(journal, dict) else ""}
    return {key: value for key, value in dates.items() if value}


def _identity_issues(rec: Record, remote: Record, known_years: set[str] | None, *, remote_parts=()) -> dict[str, str]:
    issues = {}
    if not _identity_title(remote.title) or _identity_title(rec.title) != _identity_title(remote.title):
        issues["title"] = "标识符对应的标题不一致（含小差异也须人工校正，不自动猜测）"
    elif rec.title != remote.title and title_notice(rec.title) != title_notice(remote.title):
        issues["title"] = "题名中的撤回或更正通知标记不一致，请核对原文及通知"
    for field in ("doi", "pmid", "pmcid"):
        left, right = getattr(rec, field), getattr(remote, field)
        if field == "pmcid" and left and right:
            left, right = left.upper(), right.upper()
        if left and right and left != right:
            issues[field] = f"{field} 与权威记录不一致"
    if rec.year and (remote.year or known_years) and rec.year not in (known_years or {remote.year}):
        # Online-first / print years can differ. Keep this visible and conservative.
        issues["year"] = "年份不一致，可能是在线/印刷年份差异；须核实版本"
    if not lead_matches(rec.authors, remote.authors, right_parts=remote_parts):
        issues["authors"] = "首位作者未能交叉匹配，请核对原始署名及顺序"
    return issues


def _metadata_conflicts(rec: Record, remote: Record, known_years: set[str] | None = None) -> list[str]:
    return list(_identity_issues(rec, remote, known_years).values())


def _crossref_message(data: dict, expected: str) -> dict:
    """A response explicitly reporting an error is never evidence of zero updates."""
    if (not isinstance(data, dict) or registry_failed(data) or data.get("status", "ok") != "ok"
            or data.get("message-type", expected) != expected or not isinstance(data.get("message"), dict)):
        raise NetworkError("Crossref 返回的状态或消息类型无效")
    message = data["message"]
    if any(k in data for k in ("items", *_CROSSREF_NOTICE_FIELDS)):
        raise NetworkError("Crossref 通知或条目位于错误层级")
    if expected == "work-list" and any(k in message for k in _CROSSREF_NOTICE_FIELDS):
        raise NetworkError("Crossref 更新查询状态或通知位置无效")
    return message


def _reverse_updates(message: dict, doi: str) -> tuple[int, bool]:
    count, items = message.get("total-results"), message.get("items")
    if (type(count) is not int or count < 0 or not isinstance(items, list)
            or len(items) != min(count, 100) or any(not isinstance(item, dict) for item in items)):
        raise NetworkError("Crossref 更新查询返回结构无效")
    retracted = False
    for notice in items:
        if registry_failed(notice):
            raise NetworkError("Crossref 更新通知带有错误状态")
        updates = notice.get("update-to")
        if not isinstance(updates, list) or not updates:
            raise NetworkError("Crossref 更新通知缺少目标")
        attached = False
        for update in updates:
            if (not isinstance(update, dict) or registry_failed(update) or not norm_doi(update.get("DOI"))
                    or not isinstance(update.get("type"), str) or not update["type"].strip()):
                raise NetworkError("Crossref 更新通知缺少有效的 DOI 或类型")
            if norm_doi(update["DOI"]) == doi:
                attached = True
                retracted |= "retract" in update["type"].casefold()
        if not attached:
            raise NetworkError("Crossref 更新通知与待核查 DOI 不符")
    return count, retracted


_HINT_TYPES = {"retraction", "correction", "corrigendum", "erratum", "expression of concern", "withdrawal", "addendum"}


def _unconfirmed_updates(data: object, target: str) -> dict:
    """Salvage locators for manual lookup only. Never change a decision or a checked count."""
    if not isinstance(data, dict) or data.get("message-type", "work-list") != "work-list":
        return {}
    message = data.get("message")
    items = message.get("items") if isinstance(message, dict) else None
    if not isinstance(items, list):
        return {}
    pairs = set()
    for notice in items[:100]:
        if not isinstance(notice, dict) or not isinstance(notice.get("update-to"), list):
            continue
        doi = norm_doi(notice.get("DOI"))
        if not doi or doi == target or len(doi) > 512:
            continue
        for link in notice["update-to"]:
            if not isinstance(link, dict) or norm_doi(link.get("DOI")) != target:
                continue
            kind = link.get("type")
            if isinstance(kind, str) and len(kind) <= 64 and (label := notice_kind(kind)) in _HINT_TYPES:
                pairs.add((doi, label))
    if not pairs:
        return {}
    return {"unconfirmed_notice_pairs": [{"doi": doi, "type": kind} for doi, kind in sorted(pairs)]}


def _notice_details(links: Iterable[tuple[object, object]]) -> dict:
    """Keep pairings even if the flattened columns have different lengths."""
    pairs = {(norm_doi(doi), kind.strip() if isinstance(kind, str) else "") for doi, kind in links}
    return {"notice_dois": sorted({doi for doi, _ in pairs if doi}),
            "notice_types": sorted({kind for _, kind in pairs if kind}),
            "notice_pairs": [{"doi": doi, "type": kind} for doi, kind in sorted(pairs) if doi or kind]}


def _direct_notice_details(work: dict) -> dict:
    """Keep the notice locator even when the rest of this work cannot be parsed."""
    # update-to links point at earlier works, not notices about this work.
    links = work.get("updated-by")
    if not isinstance(links, list) or not links:
        return {}
    return _notice_details((link.get("DOI"), link.get("type")) for link in links if isinstance(link, dict))


# PubMed links are directional. "Retraction of" belongs to a notice,
# whereas "Retraction in" belongs to the paper it withdraws.
# https://www.nlm.nih.gov/bsd/policy/errata.html
_EPMC_NOTICES = frozenset({
    "retraction of", "retraction of publication", "retraction notice",
    "retracted and republished from", "partial retraction",
})
_EPMC_VERSIONS = frozenset({
    "update in", "update of", "republished in", "republished from", "reprint in", "reprint of",
    "addendum in", "addendum to", "duplicate publication",
})
_UPDATE_MARKERS = ("erratum", "correction", "republished", "corrigendum", "concern", "withdraw")


def _publication_signals(payload: dict, source: str, *, related: list[dict] | None = None) -> tuple[bool, bool, bool]:
    """Inspect notices independently of author, date and abstract parsing."""
    complete = True
    if source == "crossref":
        types = [payload["type"]] if "type" in payload else []
        lists = {name: payload.get(name, []) for name in _CROSSREF_NOTICE_FIELDS}
    else:
        publication = payload.get("pubTypeList", {"pubType": []})
        types = publication.get("pubType") if isinstance(publication, dict) else None
        links = payload.get("commentCorrectionList", {"commentCorrection": []})
        lists = {"commentCorrection": links.get("commentCorrection") if isinstance(links, dict) else None}
        if ("commentCorrection" in payload or "pubType" in payload
                or any(isinstance(obj, dict) and registry_failed(obj) for obj in (publication, links))):
            complete = False
    if not isinstance(types, list):
        complete, types = False, []
    signals = []
    for kind in types:
        if isinstance(kind, str) and kind.strip():
            signals.append(notice_kind(kind))
        else:
            complete = False
    warning = False
    for field, items in lists.items():
        if not isinstance(items, list):
            complete = False
            continue
        for item in items:
            if isinstance(item, dict) and registry_failed(item):
                complete = False
            kind = item.get("type") if isinstance(item, dict) else None
            if not isinstance(kind, str) or not kind.strip():
                complete = False
                continue
            normalized = notice_kind(kind)
            if source == "europepmc":
                if normalized in NON_NOTICE_LINKS:
                    continue
                if (normalized not in _EPMC_VERSIONS and "retract" not in normalized
                        and not any(token in normalized for token in _UPDATE_MARKERS)):
                    complete = False
                    continue
                if related is not None:
                    link = {"type": kind.strip()}
                    identifier = item.get("id")
                    if (item.get("source") == "MED" and isinstance(identifier, str)
                            and re.fullmatch(r"[1-9][0-9]*", identifier)):
                        link["pmid"] = identifier
                    related.append(link)
            elif field == "update-to" and related is not None:
                target = norm_doi(item.get("DOI"))
                if target and target != norm_doi(payload.get("DOI")):
                    related.append({"type": kind.strip(), "doi": target})
            warning = True
            # A notice pointing at an earlier article is not itself the
            # retracted article. Both remain outside the approval pathway.
            if field != "update-to":
                signals.append(normalized)
    if source == "europepmc":
        warning |= any(kind in _EPMC_NOTICES or kind in _EPMC_VERSIONS for kind in signals)
        signals = [kind for kind in signals if kind not in _EPMC_NOTICES]
    flagged = any("retract" in kind for kind in signals)
    warning |= any(term in kind for kind in signals for term in _UPDATE_MARKERS)
    return flagged, warning, complete


def _failed_response(exc: Exception, provenance: dict) -> dict:
    """Keep the received snapshot separate from a failed transport attempt."""
    info = {**provenance, "reason": str(exc),
            "failure_category": "invalid_response" if provenance else getattr(exc, "category", "network_error")}
    code = getattr(exc, "status", None)
    if type(code) is int and 100 <= code <= 599:
        info["http_status"] = code
    return info


def _author_parts(payload: dict, source: str, authors: list[str]) -> list[dict[str, str]]:
    """Carry explicit family and group names into export without guessing name order."""
    raw = (payload.get("author") if source == "crossref"
           else (payload.get("authorList") or {}).get("author"))
    if not isinstance(raw, list) or len(raw) != len(authors):
        return []
    result = []
    for author in raw:
        if not isinstance(author, dict):
            return []
        keys = (("family", "given", "name") if source == "crossref"
                else ("lastName", "firstName", "collectiveName"))
        person = {key: author[tag].strip() for key, tag in
                  zip(("family", "given", "literal", "suffix"), (*keys, "suffix"), strict=True)
                  if isinstance(author.get(tag), str) and author[tag].strip()}
        if source == "europepmc" and "family" in person:
            initials = author.get("initials")
            if isinstance(initials, str) and initials.strip():
                # A separate initials field can contain a middle initial absent
                # from firstName. Preserve the supplied name for citation export.
                key = "initials" if "given" in person else "given"
                person[key] = initials.strip()
            elif "given" not in person and authors[len(result)] != person["family"]:
                person = {}  # Fall back to the full name, do not lose initials.
        result.append(person)
    return result


def crossref_urls(doi: str) -> tuple[str, str]:
    """The work and the reverse update lookup for one normalized DOI."""
    return (_CROSSREF_WORKS + "/" + quote(doi, safe=""),
            _CROSSREF_WORKS + "?" + urlencode({"filter": f"updates:{doi}", "rows": 100}))


def epmc_lookups(doi: str, pmid: str) -> list[tuple[str, str]]:
    """Keep the consent preview and the exact registry requests in sync."""
    queries = []
    if doi:
        escaped = doi.replace('"', '\\"')
        queries.append(("doi", f'DOI:"{escaped}"'))
    if pmid:
        queries.append(("pmid", f"EXT_ID:{pmid} AND SRC:MED"))
    return [(kind, EPMC_SEARCH + urlencode({"query": query, "format": "json",
                                            "resultType": "core", "pageSize": 100}))
            for kind, query in queries]


def verify_record(rec: Record, store: MetadataStore, *, follow_new_doi: bool = True) -> list[AuditEvent]:
    rec.invalidate_evidence()
    rec.identity_status, rec.identity_checks, rec.verified_abstract = "unverified", [], ""
    if SOURCE_QUARANTINE in rec.processing_warnings:
        rec.identity_status = "invalid_identifier"
        return [AuditEvent("identity", "rejected", SOURCE_QUARANTINE, record_key=key_for(rec))]
    doi = norm_doi(rec.doi)
    if ((rec.doi and not doi) or (rec.pmid and not valid_pmid(rec.pmid))
            or (rec.pmcid and not valid_pmcid(rec.pmcid))):
        rec.identity_status = "invalid_identifier"
        return [AuditEvent("identity", "rejected", "标识符格式无效", record_key=key_for(rec))]
    if not doi and not rec.pmid:
        return [AuditEvent("identity", "skipped", "缺少 DOI/PMID；不能用相似标题替代身份核实", record_key=key_for(rec))]
    rec.doi = doi
    checks: list[dict] = []
    remote_records: list[Record] = []
    matched, conflicts, retracted = False, False, False
    if rec.input_conflicts:
        checks.append({"source": "input", "status": "conflict", "reasons": rec.input_conflicts})
    update_warning = typed_notices(rec.source_notices)
    if rec.source_notices:
        checks.append({"source": "source_notices", "status": "needs_review",
                       "publication_links": [dict(link) for link in rec.source_notices]})
    matched_doi, matched_pmid = not bool(doi), not bool(rec.pmid)
    updates_checked = not bool(doi)
    complete_notices = not incomplete_notices(rec.source_notices)
    discovered_dois: set[str] = set()
    epmc_abstracts: set[str] = set()
    epmc_pmcids: set[str] = set()

    def inspect_notices(payload: dict, source: str) -> dict:
        nonlocal complete_notices, retracted, update_warning
        related: list[dict] = []
        flagged, warning, complete = _publication_signals(payload, source, related=related)
        if source == "europepmc" and payload.get("doi") not in (None, "") and not norm_doi(payload["doi"]):
            complete = False
        complete_notices &= complete
        retracted |= flagged
        update_warning |= warning
        details = {"retracted_flag": flagged, "notice_fields_complete": complete}
        if related:
            details["publication_links"] = related
        return details

    def check_remote(remote: Record, provenance: dict, source: str, payload: dict,
                     notices: dict) -> None:
        nonlocal matched, conflicts, matched_doi, matched_pmid
        validate_names(payload, source)
        remote = Record.from_dict(remote.to_dict())
        if source == "europepmc" and remote.pmcid:
            epmc_pmcids.add(remote.pmcid)
        publication_years = _publication_years(payload, source)
        parts = _author_parts(payload, source, remote.authors)
        issues = _identity_issues(rec, remote, publication_years, remote_parts=parts)
        reasons = list(issues.values())
        labels = list(issues)
        fields = citation_conflicts([rec, remote], journals=False)
        if fields:
            labels.extend(fields)
            reasons.append("书目定位信息不一致，请核对" + "、".join(CITATION_LABELS[k] for k in fields))
        if remote.year and (len(remote.year) != 4 or not indexed_date(remote.year)):
            labels.append("year")
            reasons.append("来源的发表年份格式无效，请核对书目")
        # Crossref supplies the full container title. Do not compare Europe PMC
        # abbreviations, or silently overwrite an incorrect supplied journal.
        # Unresolved abbreviations are also held for explicit correction.
        if (source == "crossref" and rec.journal and remote.journal
                and title_key(rec.journal) != title_key(remote.journal)):
            labels.append("journal")
            reasons.append("期刊名称与Crossref不一致；缩写或曾用名也须明确核对")
        conflict = bool(reasons)
        conflicts |= conflict
        matched |= not conflict
        if not conflict:
            matched_doi |= bool(doi and remote.doi == doi)
            matched_pmid |= bool(rec.pmid and remote.pmid == rec.pmid)
            if source == "europepmc" and not doi and remote.doi and remote.pmid == rec.pmid:
                discovered_dois.add(remote.doi)
            if source == "europepmc" and remote.abstract:
                epmc_abstracts.add(hashlib.sha256(remote.abstract.encode()).hexdigest())
            if remote.abstract and (source == "europepmc" or not rec.verified_abstract):
                rec.verified_abstract = remote.abstract
            rec.publication_types = sorted(set(rec.publication_types + remote.publication_types))
        remote_records.append(remote)
        checks.append({**provenance, "source": source, "status": "conflict" if conflict else "matched",
                       **({"citation_conflicts": fields} if fields else {}),
                       **({"conflict_fields": list(dict.fromkeys(labels))} if labels else {}),
                       "publication_dates": _display_dates(payload, source),
                       "reasons": reasons, "remote_title": remote.title, "remote_year": remote.year,
                       "remote_doi": remote.doi, "remote_authors": remote.authors,
                       **({"remote_pmid": remote.pmid} if remote.pmid else {}),
                       **({"remote_pmcid": remote.pmcid} if remote.pmcid else {}),
                       "remote_author_parts": parts,
                       "remote_publication_types": remote.publication_types,
                       "remote_publisher": remote.publisher, "remote_article_number": remote.article_number,
                       "remote_standard_numbers": remote.standard_numbers,
                       "publication_years": sorted(publication_years),
                       "typography_or_date_note": "已按公开发表日期/字母数字排版核对" if (
                           rec.year != remote.year or title_key(rec.title) != title_key(remote.title)) and not conflict else "",
                       "remote_journal": remote.journal, "remote_volume": remote.volume,
                       "remote_issue": remote.issue, "remote_pages": remote.pages, **notices})

    def check_crossref(target: str) -> None:
        nonlocal retracted, update_warning, updates_checked, conflicts, complete_notices
        updates_checked = False
        url, updates_url = crossref_urls(target)
        provenance = {}
        details = {}
        try:
            data, provenance = store.get(url)
            msg = _crossref_message(data, "work")
            if norm_doi(msg.get("DOI")) != target:
                conflicts = True
                raise NetworkError("Crossref 返回了非请求 DOI")
            notices = inspect_notices(msg, "crossref")
            details = _direct_notice_details(msg)
            # Preserve an explicit notice even when the work itself reports an error.
            if registry_failed(msg):
                raise NetworkError("Crossref 书目返回错误状态")
            if not isinstance(msg.get("title"), list):
                raise NetworkError("Crossref 返回结构无效")
            year = ""
            for key in ("published", "issued"):
                publication = msg.get(key)
                if publication is None or publication == {"date-parts": [[None]]}:
                    continue
                year = crossref_date(publication)[:4]
                if not year:
                    raise NetworkError("Crossref 发表日期格式无效")
                break
            remote = Record(title=norm_title(" ".join(msg["title"])), doi=target,
                            year=year,
                            authors=[" ".join(str(a.get(k) or "") for k in ("given", "family")).strip()
                                     or str(a.get("name") or "").strip()
                                     for a in msg.get("author") or []],
                            publication_types=[str(msg.get("type") or "")],
                            journal=registry_label(" ".join(msg.get("container-title") or [])),
                            volume=str(msg.get("volume") or ""), issue=str(msg.get("issue") or ""),
                            pages=str(msg.get("page") or ""),
                            publisher=registry_label(msg["publisher"]) if isinstance(msg.get("publisher"), str) else "",
                            article_number=article_number(msg.get("article-number")),
                            standard_numbers=standard_numbers(
                                n for tag in ("ISSN", "ISBN") if isinstance(msg.get(tag), list) for n in msg[tag]
                            ),
                            abstract=norm_title(msg.get("abstract") or ""))
            check_remote(remote, {**provenance, **details}, "crossref", msg, notices)
        except (NetworkError, ValueError, TypeError, KeyError, AttributeError, IndexError) as exc:
            not_indexed = getattr(exc, "status", None) == 404
            # A valid empty reverse search cannot replace a broken direct
            # response: only the latter may carry an updated-by link.
            if not not_indexed:
                complete_notices = False
            checks.append({**_failed_response(exc, provenance), **details, "source": "crossref",
                           "status": "not_indexed" if not_indexed else "unavailable", "notice_fields_complete": False})
        # Original articles do not necessarily list update notices in /works/{doi}.
        # Query reverse updates explicitly; any correction/concern blocks automatic release.
        provenance = {}
        details = {}
        response = None
        try:
            response, provenance = store.get(updates_url)
            message = _crossref_message(response, "work-list")
            count, notice_retracted = _reverse_updates(message, target)
            details = _notice_details((item.get("DOI"), link["type"]) for item in message["items"]
                                      for link in item["update-to"] if norm_doi(link["DOI"]) == target)
            # Exact links still warn the reader, but a partial list never clears the check.
            retracted |= notice_retracted
            update_warning |= count > 0
            if registry_failed(message):
                raise NetworkError("Crossref 更新查询返回错误状态")
            updates_checked = count <= 100
            checks.append({**provenance, "source": "crossref_updates", "checked_doi": target,
                           "status": "checked" if updates_checked else "truncated", "notice_count": count,
                           **details})
        except (NetworkError, ValueError, TypeError, KeyError, AttributeError, IndexError) as exc:
            if not details:
                details = _unconfirmed_updates(response, target)
            checks.append({**_failed_response(exc, provenance), **details, "source": "crossref_updates",
                           "checked_doi": target, "status": "unavailable"})

    if doi:
        check_crossref(doi)
    # When both identifiers are present, query BOTH to catch mismatched DOI/PMID pairs.
    for kind, url in epmc_lookups(doi, rec.pmid):
        if kind == "pmid" and matched_pmid:
            continue  # DOI response already corroborated this exact PMID.
        provenance = {}
        try:
            data, provenance = store.get(url)
            items, result_failed = _epmc_results(data)
            exact = [item for item in items if (norm_doi(item.get("doi")) == doi if kind == "doi"
                                              else item.get("source") == "MED" and str(item.get("id")) == rec.pmid)]
            if items and not exact:
                raise NetworkError("Europe PMC 返回了记录，但标识符均与请求不符")
            if not exact:
                if result_failed:
                    raise NetworkError("Europe PMC 结果列表报告错误")
                checks.append({**provenance, "source": "europepmc", "status": "not_indexed"})
            med_ids = {item["id"] for item in exact if item.get("source") == "MED" and valid_pmid(item.get("id"))}
            if len(med_ids) > 1:
                conflicts = True
                checks.append({**provenance, "source": "europepmc", "status": "conflict",
                               "reasons": ["同一 DOI 对应多个 PMID"], "pmids": sorted(med_ids)})
            for item in exact:
                notices = inspect_notices(item, "europepmc")
                try:
                    if result_failed or registry_failed(item):
                        raise ValueError("Europe PMC 匹配条目报告错误")
                    source, identifier = item.get("source"), item.get("id")
                    if (not isinstance(source, str) or not source.strip()
                            or not isinstance(identifier, str) or not identifier.strip()):
                        raise ValueError("Europe PMC 来源或记录编号无效")
                    check_remote(epmc_record(item), provenance, "europepmc", item, notices)
                except IdentifierIssue as exc:
                    complete_notices = False
                    conflicts |= exc.conflict
                    checks.append({**provenance, **notices, "source": "europepmc",
                                   "status": "conflict" if exc.conflict else "unavailable",
                                   "notice_fields_complete": False, "identifier_issue": str(exc),
                                   "failure_category": "invalid_response"})
                except (ValueError, TypeError, KeyError, AttributeError, IndexError) as exc:
                    complete_notices = False
                    checks.append({**provenance, **notices, "source": "europepmc", "status": "unavailable",
                                   "notice_fields_complete": False, "failure_category": "invalid_response",
                                   "reason": f"匹配条目的元数据异常：{type(exc).__name__}"})
        except (NetworkError, ValueError, TypeError, KeyError, AttributeError, IndexError) as exc:
            complete_notices = False
            checks.append({**_failed_response(exc, provenance), "source": "europepmc",
                           "status": "unavailable", "notice_fields_complete": False})
    if len(epmc_pmcids) > 1:
        conflicts = True
        checks.append({"source": "europepmc", "status": "conflict",
                       "reasons": ["同一标识符对应多个 PMCID，请核对全文版本"],
                       "pmcids": sorted(epmc_pmcids)})
    if len(epmc_abstracts) > 1:
        # Several versions can share a DOI. Never select an abstract by
        # response order, even when the title and authors also match.
        conflicts = True
        rec.verified_abstract = ""
        checks.append({"source": "europepmc", "status": "conflict",
                       "reasons": ["同一标识符对应多个不同摘要，请核对版本"],
                       "abstract_sha256": sorted(epmc_abstracts)})
    # A PMID-only input can acquire a DOI from a corroborated MED hit. Check
    # that DOI too, without changing the record key used by human reviewers.
    if len(discovered_dois) > 1:
        conflicts = True
        checks.append({"source": "europepmc", "status": "conflict", "reasons": ["同一 PMID 对应多个 DOI"]})
    elif discovered_dois and not conflicts and not follow_new_doi:
        # The desktop user confirmed only a PMID. A newly learned DOI has
        # never been disclosed to Crossref or checked for reverse notices.
        updates_checked = False
        checks.append({"source": "crossref_updates", "status": "not_requested",
                       "discovered_doi": next(iter(discovered_dois))})
    elif discovered_dois and not conflicts:
        check_crossref(next(iter(discovered_dois)))
    # A local conflict prevents approval, but should not suppress a
    # retraction check on the DOI established by a valid PMID response.
    conflicts |= bool(rec.input_conflicts)
    # A sparse input can agree with two mutually inconsistent registry
    # entries. Check the whole set, independent of response order.
    differences, position = registry_disagreements(checks)
    if differences:
        conflicts = True
        names = {"authors": "作者名单或顺序", "year": "发表年份"}
        checks.append({"source": "bibliography", "status": "conflict", "conflict_fields": differences,
                       **({"author_position": position} if position else {}),
                       "reasons": ["来源之间的" + "、".join(names[k] for k in differences) + "不一致，请核对原文"]})
    if fields := citation_conflicts(remote_records):
        conflicts = True
        checks.append({"source": "bibliography", "status": "conflict", "citation_conflicts": fields,
                       "reasons": ["来源之间的书目定位信息不一致，请核对" + "、".join(CITATION_LABELS[k] for k in fields)]})
    if conflicts:
        rec.verified_abstract = ""
    if retracted:
        rec.identity_status = "retracted"
    elif conflicts:
        rec.identity_status = "metadata_conflict"
    elif update_warning:
        rec.identity_status = "publication_update"
    elif matched and matched_doi and matched_pmid:
        rec.identity_status = "verified" if updates_checked and complete_notices else "verified_updates_unknown"
    elif any(c["status"] == "unavailable" for c in checks):
        rec.identity_status = "unverified"
    else:
        rec.identity_status = "not_indexed"
    rec.identity_checks = checks
    return [AuditEvent("identity", "success" if rec.identity_status == "verified" else "rejected",
                       rec.identity_status, record_key=key_for(rec))]
