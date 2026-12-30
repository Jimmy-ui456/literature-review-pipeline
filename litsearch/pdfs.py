from __future__ import annotations

import csv
import html
import hashlib
import io
import json
import os
import re
import urllib.parse
import uuid
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path

from .access_checks import AccessIssue, OpenFile, _cc_code, safe_for_discovery
from .access_sources import inventory, plos_file, resolve_id, converter_url
from .core import (
    norm_doi, title_key,
    extract_evidence,
    PAGE_MARKER_RE,
    _results_span,
    key_for,
    safe_pdf_name,
    normalize_pdf_text,
)
from .jsonio import loads
from .models import AuditEvent, Record
from .net import HttpClient, NetworkError, redact_url, registry_failed, validate_public_http_url
from .pdf_forms import FormTextHold
from .pdf_identity import (
    BODY_FORM_HOLD, PDF_ISSUES, PdfIdentityHold, checked_first_page, pdf_identity_issue, pdf_matches_record,
)
from .pdf_notation import measurement_text
from .sources import add_pdf_url


def _library_path(path: Path, root: Path | None) -> Path | None:
    try:
        resolved = path.resolve()
        return resolved if root is None or resolved.is_relative_to(root) else None
    except (OSError, RuntimeError, ValueError):
        return None


# safe_pdf_name appends a 16-hex key before the optional content suffix.
# A DOI can itself contain "--", even immediately after a hash-like string.
_VARIANT_SEPARATOR = re.compile(r"_[a-f0-9]{16}(?=--)")


@dataclass
class PdfIndex:
    """Filename candidates only. Every body still needs its own identity check."""
    by_name: dict[str, Path]
    paths: list[Path] = field(default_factory=list)
    excluded_paths: set[str] = field(default_factory=set)
    _root: Path | None = field(default=None, repr=False)
    _exact: dict[str, list[Path]] = field(default_factory=dict, init=False, repr=False)
    _variants: dict[str, list[Path]] = field(default_factory=dict, init=False, repr=False)
    _known: set[Path] = field(default_factory=set, init=False, repr=False)

    def __post_init__(self) -> None:
        for path in self.paths:
            self._register(path)

    def _register(self, path: Path) -> None:
        if path in self._known:
            return
        self._known.add(path)
        name = path.name.lower()
        self.by_name.setdefault(name, path)
        self._exact.setdefault(name, []).append(path)
        for sep in _VARIANT_SEPARATOR.finditer(name):
            self._variants.setdefault(name[:sep.end()], []).append(path)

    @classmethod
    def build(cls, root: Path, *, honor_rejections: bool = True) -> "PdfIndex":
        root_path = root.resolve()
        if not root.exists():
            return cls({}, _root=root_path)
        rejections = _load_pdf_rejections(root) if honor_rejections else {}
        paths: list[Path] = []
        try:
            candidates = sorted(root.rglob("*.[pP][dD][fF]"), key=lambda p: (
                0 if p.parent.name == "_litsearch_accepted" else 1, p.as_posix().casefold(), p.as_posix()
            ))
            for path in candidates:
                resolved = _library_path(path, root_path)
                if resolved is None:
                    continue
                try:
                    if resolved.is_file() and resolved.stat().st_size > 1_000:
                        rejected_hash = rejections.get(str(resolved))
                        if rejected_hash and _sha256_file(resolved) == rejected_hash:
                            continue
                        paths.append(path)
                except OSError:
                    continue
        except OSError:
            pass
        return cls({}, paths, _root=root_path)

    def _named(self, name: str) -> Iterator[Path]:
        preferred = self.by_name.get(name)
        if preferred is not None:
            yield preferred
        for path in self._exact.get(name, ()):
            if path != preferred:
                yield path

    def _candidates(self, record: Record) -> Iterator[Path]:
        current = safe_pdf_name(record).lower()
        yield from self._named(current)
        yield from self._variants.get(current.removesuffix(".pdf"), ())
        legacy = _legacy_pdf_name(record)
        if legacy:
            yield from self._named(legacy)

    def _matches(self, record: Record) -> Iterator[tuple[Path, Path]]:
        # Recheck only the matching shortlist: a link may have moved since build.
        seen: set[Path] = set()
        for path in self._candidates(record):
            resolved = _library_path(path, self._root)
            if resolved is None or resolved in seen or str(resolved) in self.excluded_paths:
                continue
            try:
                if self._root is not None and not resolved.is_file():
                    continue
            except OSError:
                continue
            seen.add(resolved)
            yield path, resolved

    def matching_paths(self, record: Record) -> Iterator[Path]:
        for path, _ in self._matches(record):
            yield path

    def resolved_paths(self, record: Record, root: Path) -> Iterator[Path]:
        for _, resolved in self._matches(record):
            if resolved.is_relative_to(root):
                yield resolved

    def find(self, record: Record) -> Path | None:
        return next(self.matching_paths(record), None)

    def add(self, path: Path) -> None:
        resolved = _library_path(path, self._root)
        if resolved is None:
            return
        self.excluded_paths.discard(str(resolved))
        if path not in self._known:
            self.paths.append(path)
            self._register(path)
        self.by_name[path.name.lower()] = path

    def discard(self, path: Path) -> None:
        resolved = _library_path(path, self._root)
        if resolved is not None:
            self.excluded_paths.add(str(resolved))
        name = path.name.lower()
        if self.by_name.get(name) == path:
            del self.by_name[name]


def _legacy_pdf_name(record: Record) -> str:
    if not record.doi:
        return ""
    return re.sub(r"[^A-Za-z0-9._-]+", "_", record.doi.replace("/", "_").replace(":", "_")).lower() + ".pdf"


_PDF_REJECTIONS = ".litsearch_pdf_rejections.json"


def _load_pdf_rejections(root: Path) -> dict[str, str]:
    path = root / _PDF_REJECTIONS
    try:
        if path.is_symlink():
            return {}
        payload = loads(path.read_text(encoding="utf-8"))
        if isinstance(payload, dict):
            return {str(key): value for key, value in payload.items()
                    if isinstance(key, str) and isinstance(value, str)}
    except (OSError, ValueError):
        pass
    return {}


def _remember_pdf_rejection(root: Path, path: Path, digest: str) -> None:
    """Keep invalid historical files out of later filename-only library lookups."""
    if not digest or not path.is_file():
        return
    entries = _load_pdf_rejections(root)
    if entries.get(str(path)) == digest:
        return
    entries[str(path)] = digest
    _atomic_write_bytes((root / _PDF_REJECTIONS),
                        json.dumps(entries, ensure_ascii=False, sort_keys=True).encode("utf-8"))


def _sha256_file(path: Path, *, max_bytes: int | None = None) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        buffer = memoryview(bytearray(64 * 1024))
        while size := handle.readinto(buffer):
            if max_bytes is not None:
                max_bytes -= size
                if max_bytes < 0:
                    raise ValueError("PDF 已超出读取上限。")
            digest.update(buffer[:size])
    return digest.hexdigest()


def _clear_pdf_issues(record: Record) -> None:
    record.processing_warnings[:] = [s for s in record.processing_warnings if s not in PDF_ISSUES.values()]


def _note_pdf_issue(record: Record, issue: str) -> None:
    if issue in PDF_ISSUES.values():
        record.pdf_identity_status = "mismatch_or_unconfirmed"
        if issue not in record.processing_warnings:
            record.processing_warnings.append(issue)


def _clear_pdf_derivatives(record: Record) -> None:
    record.processing_warnings[:] = [s for s in record.processing_warnings if s != BODY_FORM_HOLD]
    record.corresponding_author = ""
    record.results_excerpt = ""
    record.results_pages = []
    record.pdf_identity_status = "unverified"
    record.pdf_sha256 = ""
    record.invalidate_evidence()


class PdfTextCache:
    """Run-local text only. Never cache a record's match or evidence status."""

    def __init__(self, *, max_chars: int = 4_000_000):
        self._remaining = max_chars
        self._texts: dict[tuple[str, int], str] = {}

    def extract(self, data: bytes, max_pages: int, record: Record | None = None) -> str:
        key = (hashlib.sha256(data).hexdigest(), max_pages)
        if key in self._texts:
            return self._texts[key]
        text = extract_text_from_pdf(data, max_pages=max_pages, for_identity=True, expected_record=record)
        if text and len(text) <= self._remaining and len(self._texts) < 256:
            self._texts[key] = text
            self._remaining -= len(text)
        return text


def _identity_text(record: Record, data: bytes, max_pages: int, cache: PdfTextCache | None) -> str:
    if cache is not None:
        return cache.extract(data, max_pages, record)
    return extract_text_from_pdf(data, max_pages=max_pages, for_identity=True, expected_record=record)


def _pdf_rejection_reason(record: Record, path: Path | bytes, max_pages: int = 80, *,
                          text_cache: PdfTextCache | None = None) -> str:
    try:
        data = path if isinstance(path, bytes) else _read_pdf_snapshot(path)
        if not data:
            return "PDF为空、不可读取或超过读取上限"
        if len(data) < 1_000 or not data.startswith(b"%PDF"):
            return "响应不是有效PDF开头或小于1KB"
        text = _identity_text(record, data, max_pages, text_cache)
    except PdfIdentityHold as exc:
        return str(exc)
    except Exception as exc:
        return f"PDF读取失败：{type(exc).__name__}: {exc}"
    if not text.strip():
        return "PDF解析失败或未提取到文本"
    return pdf_identity_issue(record, text)


def _store_candidate_pdf(pdf_dir: Path, record: Record, body: bytes, *, accepted: bool, attempt: int) -> Path:
    target_dir = pdf_dir / ("_litsearch_accepted" if accepted else "_litsearch_rejected")
    if _library_path(target_dir, pdf_dir) != target_dir:
        raise ValueError("PDF目标子目录已重定向，未写入")
    target_dir.mkdir(parents=True, exist_ok=True)
    if accepted:
        base_name = safe_pdf_name(record)
        base = target_dir / base_name
        digest = hashlib.sha256(body).hexdigest()
        if not base.is_symlink() and base.is_file() and _sha256_file(base) == digest:
            return base
        if not base.is_symlink() and not base.exists():
            target = base
        else:
            target = target_dir / f"{Path(base_name).stem}--{digest[:16]}.pdf"
            if not target.is_symlink() and target.is_file() and _sha256_file(target) == digest:
                return target
            while target.is_symlink() or target.exists():
                target = target.with_name(f"{target.stem}-{uuid.uuid4().hex[:8]}{target.suffix}")
    else:
        target = target_dir / f"{Path(safe_pdf_name(record)).stem}--{attempt}-{uuid.uuid4().hex}.rejected"
    _atomic_write_bytes(target, body)
    return target


def _accept_pdf(record: Record, path: Path, digest: str) -> None:
    # The snapshot used for the identity check must still be the file we link.
    if _library_path(path, path.parent) != path or _sha256_file(path) != digest:
        raise ValueError("PDF内容在解析期间发生变化，请重新核对")
    _clear_pdf_issues(record)
    record.pdf_file = str(path)
    record.pdf_identity_status = "matched"
    record.pdf_sha256 = digest


def find_existing_pdf(record: Record, pdf_dir: Path, index: PdfIndex | None = None) -> Path | None:
    return (index or PdfIndex.build(pdf_dir)).find(record)


def link_existing_pdfs(records: list[Record], pdf_dir: Path, index: PdfIndex | None = None) -> PdfIndex:
    pdf_index = index or PdfIndex.build(pdf_dir)
    root = pdf_dir.resolve()
    for record in records:
        if record.pdf_file:
            path = _library_path(Path(record.pdf_file), root)
            try:
                if path is not None and path.is_file() and path.stat().st_size > 1_000:
                    continue
            except OSError:
                pass
            record.processing_warnings.append("旧JSON中的PDF路径已失效或不在指定PDF库内，已清除。")
            record.pdf_file = ""
        candidate = next(pdf_index.resolved_paths(record, root), None)
        if candidate:
            record.pdf_file = str(candidate)
    return pdf_index


def _discovered_file(url: str, files: dict[str, OpenFile]) -> bool:
    """An article reader is not a programmatic file endpoint. Bind PMC bytes to the fresh inventory."""
    if not isinstance(url, str) or url != url.strip():
        return False
    try:
        parts = urllib.parse.urlsplit(validate_public_http_url(url))
    except (NetworkError, TypeError, ValueError):
        return False
    host = parts.hostname.rstrip(".").lower()
    if host.startswith("pmc-oa-opendata.") or parts.path.startswith("/pmc-oa-opendata/"):
        return url in files
    if host == "pmc.ncbi.nlm.nih.gov" or (host in {"ncbi.nlm.nih.gov", "www.ncbi.nlm.nih.gov"}
                                          and parts.path.casefold().startswith("/pmc/")):
        return False
    return True


def _source_pdf_urls(record: Record, data: dict, source: str) -> list[str]:
    """Extract publication links only from a matching work with explicit access information."""
    from .verification import _publication_signals

    if not isinstance(data, dict) or registry_failed(data):
        return []
    doi, title = norm_doi(record.doi), title_key(record.title)
    if source == "unpaywall":
        if (data.get("is_oa") is not True or norm_doi(data.get("doi")) != doi
                or not isinstance(data.get("title"), str) or title_key(data["title"]) != title):
            return []
        locations = data.get("oa_locations", [])
        if not isinstance(locations, list):
            return []
        return [item["url_for_pdf"] for item in [data.get("best_oa_location"), *locations]
                if isinstance(item, dict) and not registry_failed(item) and item.get("version") == "publishedVersion"
                and isinstance(item.get("url_for_pdf"), str)]
    work = data.get("message")
    if (not isinstance(work, dict) or registry_failed(work) or norm_doi(work.get("DOI")) != doi
            or _publication_signals(work, "crossref") != (False, False, True)):
        return []
    titles, licenses, links = work.get("title"), work.get("license"), work.get("link")
    if (not isinstance(titles, list) or len(titles) != 1 or not isinstance(titles[0], str)
            or title_key(titles[0]) != title or not isinstance(licenses, list) or not isinstance(links, list)):
        return []
    if not any(isinstance(item, dict) and not registry_failed(item) and item.get("content-version") == "vor"
               and isinstance(item.get("URL"), str) and _cc_code(item["URL"]) for item in licenses):
        return []
    return [link["URL"] for link in links if isinstance(link, dict) and not registry_failed(link)
            and link.get("content-version") == "vor" and isinstance(link.get("URL"), str)
            and (str(link.get("content-type")).lower() == "application/pdf" or link["URL"].lower().endswith(".pdf"))]


def add_candidate_pdf_urls(
    record: Record,
    *,
    client: HttpClient,
    email: str,
    timeout: int = 12,
    include_landing: bool = False,
    _files: dict[str, OpenFile] | None = None,
) -> list[AuditEvent]:
    events: list[AuditEvent] = []
    files = _files if _files is not None else {}
    record.pdf_urls = [u for u in record.pdf_urls if _discovered_file(u, files)]
    doi = norm_doi(record.doi)
    record_key = key_for(record)

    def hold(source: str, reason: str) -> list[AuditEvent]:
        # Preserve user-provided links for inspection. Do not queue another host after a conflict.
        events.append(AuditEvent(stage="pdf_discovery", status="rejected", source=source, record_key=record_key,
                                 message=f"书目、版本或出版通知待核对，暂停获取该文 PDF（{reason}）。"))
        return events

    if not safe_for_discovery(record):
        return hold("record", "ineligible")
    if not doi:
        return events

    discovery_calls: list[tuple[str, str]] = []
    if not record.pmcid:
        discovery_calls.append(("pmc", converter_url(doi)))
    if email:
        discovery_calls.append(("unpaywall", f"https://api.unpaywall.org/v2/{urllib.parse.quote(doi)}?"
                                + urllib.parse.urlencode({"email": email})))
    else:
        events.append(AuditEvent(stage="pdf_discovery", status="skipped", source="unpaywall",
                                 record_key=record_key, message="缺少联系邮箱，按 Unpaywall API 规则跳过。"))
    discovery_calls.append(("crossref", f"https://api.crossref.org/works/{urllib.parse.quote(doi)}?"
                            + urllib.parse.urlencode({"mailto": email})))

    for source, url in discovery_calls:
        try:
            data = client.get_json(url, timeout=timeout)
            if source == "pmc":
                record.pmcid = resolve_id(data, record)
            else:
                if source == "crossref" and isinstance(data, dict) and isinstance(data.get("message"), dict):
                    from .verification import _publication_signals
                    work = data["message"]
                    if (norm_doi(work.get("DOI")) == doi
                            and any(_publication_signals(work, "crossref")[:2])):
                        return hold(source, "notice")
                for link in _source_pdf_urls(record, data, source):
                    if _discovered_file(link, files):
                        add_pdf_url(record, link)
        except Exception as exc:
            if isinstance(exc, AccessIssue) and exc.code == "identifier_conflict":
                return hold(source, exc.code)
            events.append(AuditEvent(stage="pdf_discovery", status="failed", source=source, record_key=record_key,
                                     url=redact_url(url), message=getattr(exc, "code", type(exc).__name__)))

    preferred = [plos_file(doi, "printable")]
    if record.pmcid:
        try:
            pub = inventory(record, record.pmcid, client, timeout)
            if "pdf" in pub.files:
                entry = pub.files["pdf"]
                files[entry.url] = entry
                preferred.append(entry.url)
        except Exception as exc:
            if isinstance(exc, AccessIssue) and exc.code in {
                    "identifier_conflict", "retracted", "notice", "title_conflict", "version_conflict"}:
                return hold("pmc_open_data", exc.code)
            events.append(AuditEvent(stage="pdf_discovery", status="failed", source="pmc_open_data",
                                     record_key=record_key, message=getattr(exc, "code", type(exc).__name__)))
    if any(preferred):
        record.pdf_urls = list(dict.fromkeys([url for url in preferred if url] + record.pdf_urls))

    if include_landing:
        landing_url = "https://doi.org/" + urllib.parse.quote(doi, safe="/")
        try:
            page, final_url = client.get_text(landing_url, timeout=timeout)
            patterns = (
                r'<meta[^>]+name=["\']citation_pdf_url["\'][^>]+content=["\']([^"\']+)["\']',
                r'<meta[^>]+content=["\']([^"\']+)["\'][^>]+name=["\']citation_pdf_url["\']',
                r'href=["\']([^"\']+\.pdf(?:\?[^"\']*)?)["\']',
            )
            for pattern in patterns:
                for match in re.findall(pattern, page, flags=re.I):
                    add_pdf_url(record, urllib.parse.urljoin(final_url, html.unescape(match)))
        except Exception as exc:
            events.append(
                AuditEvent(
                    stage="pdf_discovery",
                    status="failed",
                    source="doi_landing",
                    record_key=record_key,
                    url=landing_url,
                    message=type(exc).__name__,
                )
            )
    record.pdf_urls = [u for u in record.pdf_urls if _discovered_file(u, files)]
    return events


def _atomic_write_bytes(path: Path, data: bytes) -> None:
    temporary = path.with_name(path.name + f".{uuid.uuid4().hex}.part")
    temporary.write_bytes(data)
    os.replace(temporary, path)


def download_pdfs(
    records: list[Record],
    pdf_dir: Path,
    *,
    client: HttpClient,
    email: str,
    max_pdfs: int | None = None,
    timeout: int = 20,
    max_urls_per_record: int = 4,
    max_pdf_bytes: int = 50 * 1024 * 1024,
    include_landing: bool = False,
    log_path: Path | None = None,
    text_cache: PdfTextCache | None = None,
) -> list[AuditEvent]:
    pdf_dir.mkdir(parents=True, exist_ok=True)
    pdf_dir = pdf_dir.resolve()
    # A rejection for another article is not proof against this one. Use the
    # full candidate index here; filename-only lookups still honor the ledger.
    index = PdfIndex.build(pdf_dir, honor_rejections=False)
    downloaded = 0
    events: list[AuditEvent] = []
    for record in records:
        _clear_pdf_derivatives(record)
        _clear_pdf_issues(record)
        for path in _candidate_pdf_paths(record, pdf_dir, index, events):
            snapshot = _read_pdf_snapshot(path)
            digest = hashlib.sha256(snapshot).hexdigest() if snapshot else ""
            reason = _pdf_rejection_reason(record, snapshot, text_cache=text_cache)
            if not reason:
                try:
                    _accept_pdf(record, path, digest)
                except (OSError, ValueError) as exc:
                    reason = f"PDF复查失败：{exc}"
                else:
                    events.append(AuditEvent(
                        stage="pdf_identity", status="success", source="existing_pdf",
                        record_key=key_for(record), url=str(path),
                        message=f"已解析并匹配题名及标识，复用正文；文件={path}",
                    ))
                    break
            _note_pdf_issue(record, reason)
            try:
                _remember_pdf_rejection(pdf_dir, path, digest)
            except OSError as exc:
                reason += f"；拒绝索引登记失败：{type(exc).__name__}: {exc}"
            events.append(AuditEvent(
                stage="pdf_identity", status="rejected", source="existing_pdf",
                record_key=key_for(record), url=str(path),
                message=f"{reason}；历史文件保留且不覆盖；文件={path}",
            ))
            record.pdf_file = ""
        if record.pdf_identity_status == "matched":
            continue
        if max_pdfs is not None and downloaded >= max_pdfs:
            continue
        files: dict[str, OpenFile] = {}
        discovery_events = add_candidate_pdf_urls(record, client=client, email=email, timeout=min(timeout, 12),
                                                  include_landing=include_landing, _files=files)
        events.extend(discovery_events)
        if any(event.status == "rejected" for event in discovery_events):
            continue
        for attempt, url in enumerate(record.pdf_urls[:max_urls_per_record], 1):
            try:
                response = client.get_bytes(url, timeout=timeout, max_bytes=max_pdf_bytes)
                if url in files:
                    try:
                        files[url].check(response.body)
                    except AccessIssue:
                        events.append(AuditEvent(stage="pdf_download", status="rejected", source="pmc_open_data",
                                                 record_key=key_for(record), url=url,
                                                 message="PDF 与开放清单的校验值不一致，未保存。"))
                        continue
                reason = _pdf_rejection_reason(record, response.body, text_cache=text_cache)
                if reason:
                    _note_pdf_issue(record, reason)
                    rejected_path = _store_candidate_pdf(pdf_dir, record, response.body,
                                                         accepted=False, attempt=attempt)
                    events.append(AuditEvent(
                        stage="pdf_download", status="rejected", source="candidate_url",
                        record_key=key_for(record), url=redact_url(url),
                        message=(f"{reason}；Content-Type={response.content_type}; "
                                 f"request_url={redact_url(url)}; final_url={redact_url(response.final_url)}; "
                                 f"saved_file={rejected_path.resolve()}"),
                    ))
                    continue
                accepted_path = _store_candidate_pdf(pdf_dir, record, response.body,
                                                     accepted=True, attempt=attempt)
                _accept_pdf(record, accepted_path, hashlib.sha256(response.body).hexdigest())
                index.add(accepted_path)
                downloaded += 1
                events.append(
                    AuditEvent(
                        stage="pdf_download",
                        status="success",
                        source="candidate_url",
                        record_key=key_for(record),
                        url=redact_url(response.final_url),
                        message=(f"正文解析并匹配题名及标识；请求URL={redact_url(url)}; "
                                 f"最终URL={redact_url(response.final_url)}; 文件={accepted_path.resolve()}; "
                                 f"下载 {len(response.body)} 字节"),
                    )
                )
                break
            except (NetworkError, OSError, ValueError) as exc:
                events.append(
                    AuditEvent(
                        stage="pdf_download",
                        status="failed",
                        source="candidate_url",
                        record_key=key_for(record),
                        url=redact_url(url),
                        message=("PDF 目标子目录已重定向，未写入。" if isinstance(exc, ValueError)
                                 and "重定向" in str(exc) else type(exc).__name__),
                    )
                )
    if log_path:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        with log_path.open("w", encoding="utf-8-sig", newline="") as handle:
            fields = ["stage", "status", "source", "record_key", "url", "message"]
            writer = csv.DictWriter(handle, fieldnames=fields)
            writer.writeheader()
            from .outputs import excel_safe
            writer.writerows({k: excel_safe(v) for k, v in event.to_dict().items()} for event in events)
    return events


_MAX_PDF_READ_BYTES = 50 * 1024 * 1024
_PDF_READ_CHUNK_BYTES = 128 * 1024


def _read_pdf_snapshot(path: Path) -> bytes:
    chunks: list[bytes] = []
    remaining = _MAX_PDF_READ_BYTES
    try:
        with path.open("rb") as handle:
            while chunk := handle.read(min(_PDF_READ_CHUNK_BYTES, remaining + 1)):
                remaining -= len(chunk)
                if remaining < 0:
                    return b""
                chunks.append(chunk)
        return b"".join(chunks)
    except (OSError, MemoryError):
        return b""


class PageMarkerConflict(ValueError):
    """The printed text contains the same delimiters used for physical pages."""


class _OpeningOnly(str):
    """Keep the first-page identity check and the body hold together on cache hits."""
    held_page: int


def extract_text_from_pdf(path: Path | bytes, max_pages: int = 80, *, for_identity: bool = False,
                          expected_record: Record | None = None) -> str:
    """Read physical pages. An optional first-page check can reject a wrong file early."""
    data = path if isinstance(path, bytes) else _read_pdf_snapshot(path)
    if not data or len(data) > _MAX_PDF_READ_BYTES:
        return ""
    try:
        from pypdf import PdfReader
    except ImportError:
        return ""
    try:
        stream = io.BytesIO(data)
    except (MemoryError, TypeError, ValueError, OverflowError):
        return ""
    # Pages read lazily. Reader cycles can otherwise keep this entire snapshot
    # alive after the text has been returned or a page has been rejected.
    with stream:
        try:
            reader = PdfReader(stream)
        except Exception:
            return ""
        try:
            return _extract_pdf_pages(reader, max_pages, for_identity, expected_record)
        finally:
            if close := getattr(reader, "close", None):
                close()


def _extract_pdf_pages(reader, max_pages: int, for_identity: bool, expected_record: Record | None) -> str:
    try:
        pages = reader.pages[:max_pages]
    except Exception:
        return ""
    chunks: list[str] = []
    opening = ""
    for page_number, page in enumerate(pages, 1):
        try:
            if for_identity or expected_record is not None:
                content = (checked_first_page(reader, page) if page_number == 1 else measurement_text(page)) or ""
            else:
                content = page.extract_text() or ""
        except PdfIdentityHold:
            raise
        except FormTextHold:
            partial = _OpeningOnly(opening)
            partial.held_page = page_number
            return partial
        except Exception:
            if page_number == 1 and expected_record is not None:
                return ""
            continue
        if content.strip():
            if re.search(r"\[\[PAGE \d+]]", normalize_pdf_text(content)):
                raise PageMarkerConflict(f"PDF第{page_number}页含与页码标记冲突的文字，需人工核对。")
            chunks.append(f"\n\n[[PAGE {page_number}]]\n{content}")
            if page_number == 1:
                opening = chunks[0]
        if page_number == 1 and expected_record is not None:
            if not chunks:
                return ""
            # Later pages cannot establish opening-page identity. Callers also
            # check the returned text so a cache hit is evaluated for each record.
            if issue := pdf_identity_issue(expected_record, chunks[0]):
                raise PdfIdentityHold(issue)
    return "".join(chunks)


def _pages_for_excerpt(full_text: str, excerpt: str) -> list[int]:
    if not excerpt:
        return []
    normalized_full_text = normalize_pdf_text(full_text)
    start = normalized_full_text.find(excerpt)
    if start < 0:
        return []
    return _pages_for_span(normalized_full_text, start, start + len(excerpt))


def _pages_for_span(normalized_full_text: str, start: int, end: int) -> list[int]:
    markers = ((m.start(), int(m.group(1))) for m in PAGE_MARKER_RE.finditer(normalized_full_text))
    current_page = 0
    pages: list[int] = []
    for position, page in markers:
        if position <= start:
            current_page = page
        elif position < end:
            if current_page and current_page not in pages:
                pages.append(current_page)
            current_page = page
        else:
            break
    if current_page and current_page not in pages:
        pages.append(current_page)
    return pages


def parse_corresponding_author(record: Record, full_text: str) -> None:
    if not full_text:
        return
    text = re.sub(r"\s+", " ", full_text[:16_000])
    patterns = (
        r"(?i)(?:correspondence|corresponding author)[^.;]{0,220}(?:to|:)\s*([^.;]{3,140})",
        r"(?i)\*\s*corresponding author[^.;]{0,180}",
    )
    for pattern in patterns:
        match = re.search(pattern, text)
        if not match:
            continue
        snippet = match.group(0).strip()
        emails = re.findall(r"[\w.\-+]+@[\w.\-]+\.\w+", snippet)
        names = []
        for author in record.authors:
            last_name = author.split()[-1].lower() if author.split() else ""
            if last_name and contains_ascii_word(snippet.lower(), last_name):
                names.append(author)
        if names:
            record.corresponding_author = "英文全名：" + "; ".join(dict.fromkeys(names))
        elif emails:
            record.corresponding_author = "未可靠解析姓名；邮箱：" + ", ".join(emails)
        else:
            record.corresponding_author = snippet[:180]
        return


def contains_ascii_word(text: str, word: str) -> bool:
    return bool(re.search(rf"(?<![a-z0-9]){re.escape(word)}(?![a-z0-9])", text, re.I))


def _candidate_pdf_paths(record: Record, root: Path, index: PdfIndex, events: list[AuditEvent]) -> Iterator[Path]:
    tried: set[Path] = set()
    if record.pdf_file:
        historical = _library_path(Path(record.pdf_file), root)
        warning = ""
        if historical is None:
            warning = "旧JSON中的PDF路径已失效或不在指定PDF库内，已清除。"
        else:
            try:
                if not historical.is_file():
                    warning = "旧JSON中的PDF路径不存在或不是普通文件，已清除。"
            except OSError:
                # Let extraction audit a file whose existence could not be checked.
                pass
        if warning:
            record.processing_warnings.append(warning)
            events.append(AuditEvent("pdf_identity", "rejected", warning, source="existing_pdf",
                                     record_key=key_for(record), url=record.pdf_file))
            record.pdf_file = ""
        elif historical is not None:
            tried.add(historical)
            yield historical
    for resolved in index.resolved_paths(record, root):
        if resolved not in tried:
            tried.add(resolved)
            yield resolved


def _read_for_enrichment(record: Record, path: Path, max_pages: int,
                         text_cache: PdfTextCache | None, expected_sha256: str | None) -> tuple[str, str, str]:
    # Hash the bytes we parsed and release them before opening another candidate.
    data = _read_pdf_snapshot(path)
    if expected_sha256 is not None and (not data or hashlib.sha256(data).hexdigest() != expected_sha256):
        raise ValueError("指定 PDF 与给定的 SHA-256 不符或不可读取。")
    text = _identity_text(record, data, max_pages, text_cache) if data else ""
    issue = pdf_identity_issue(record, text) if text else ""
    digest = (expected_sha256 or hashlib.sha256(data).hexdigest()) if text and not issue else ""
    return text, issue, digest


def enrich_from_pdfs(records: list[Record], max_pages: int = 80, *,
                     offline_pdf_dir: Path | None = None,
                     text_cache: PdfTextCache | None = None,
                     expected_sha256: str | None = None) -> list[AuditEvent]:
    if expected_sha256 is not None and (
        offline_pdf_dir is not None or len(records) != 1 or not records[0].pdf_file
        or not isinstance(expected_sha256, str) or not re.fullmatch("[a-f0-9]{64}", expected_sha256)
    ):
        raise ValueError("指定 SHA-256 时只能核对一条记录和一份明确指定的 PDF。")
    events: list[AuditEvent] = []
    offline_root = offline_pdf_dir.resolve() if offline_pdf_dir is not None else None
    # An old path/hash rejection is not evidence against a different record.
    offline_index = PdfIndex.build(offline_root, honor_rejections=False) if offline_root is not None else None
    for record in records:
        _clear_pdf_derivatives(record)
        if offline_root is not None or record.pdf_file:
            _clear_pdf_issues(record)
        elif any(issue in record.processing_warnings for issue in PDF_ISSUES.values()):
            # A failed download may have left a rejection and no PDF to extract.
            record.pdf_identity_status = "mismatch_or_unconfirmed"
        if offline_root is not None and offline_index is not None:
            paths = _candidate_pdf_paths(record, offline_root, offline_index, events)
        else:
            paths = iter([Path(record.pdf_file)] if record.pdf_file else [])
        failure_warning = ""
        for attempt, path in enumerate(paths):
            try:
                text, issue, digest = _read_for_enrichment(record, path, max_pages, text_cache, expected_sha256)
            except PdfIdentityHold as exc:
                text, issue = "", str(exc)
            except PageMarkerConflict as exc:
                failure_warning = str(exc)
                events.append(AuditEvent("pdf_extract", "failed", failure_warning,
                                         source="pypdf", record_key=key_for(record), url=str(path)))
                continue
            if text and not issue:
                _clear_pdf_issues(record)
                record.pdf_identity_status = "matched"
                record.pdf_sha256 = digest
                if offline_root is not None:
                    record.pdf_file = str(path)
                    events.append(AuditEvent("pdf_identity", "success", "已解析并匹配库内PDF",
                                             source="existing_pdf", record_key=key_for(record), url=str(path)))
                if isinstance(text, _OpeningOnly):
                    record.processing_warnings.append(BODY_FORM_HOLD)
                    events.append(AuditEvent("pdf_extract", "held", f"第{text.held_page}页：{BODY_FORM_HOLD}",
                                             source="pypdf", record_key=key_for(record), url=str(path)))
                    break
                normalized = normalize_pdf_text(text)
                span = _results_span(normalized)
                if span:
                    start, end = span
                    record.results_excerpt = normalized[start:end]
                    record.results_pages = _pages_for_span(normalized, start, end)
                parse_corresponding_author(record, text)
                if not record.results_excerpt:
                    record.processing_warnings.append("PDF可解析，但没有可靠定位 Results 标题。")
                break
            elif issue:
                _note_pdf_issue(record, issue)
                if attempt == 0:
                    record.pdf_identity_status = "mismatch_or_unconfirmed"
                    failure_warning = issue
                events.append(AuditEvent("pdf_identity", "rejected", issue, record_key=key_for(record),
                                         url=str(path) if offline_root is not None else ""))
            else:
                if attempt == 0:
                    failure_warning = ("PDF文本提取失败；可能需要OCR或PDF不可读取。" if offline_root is not None
                                       else "PDF存在，但文本提取失败；可能需要OCR或PDF已损坏。")
                events.append(
                    AuditEvent(
                        stage="pdf_extract",
                        status="failed",
                        source="pypdf",
                        record_key=key_for(record),
                        url=str(path),
                        message="未提取到文本",
                    )
                )
        else:
            if failure_warning and failure_warning not in record.processing_warnings:
                record.processing_warnings.append(failure_warning)
        if not record.corresponding_author and record.authors:
            record.corresponding_author = (
                "未由全文确认通讯作者；作者候选：" + "; ".join(record.authors[:3])
            )
        extract_evidence(record)
    return events
