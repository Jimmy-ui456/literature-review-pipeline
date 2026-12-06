from __future__ import annotations

import csv
import html
import hashlib
import io
import json
import os
import re
import tempfile
import urllib.parse
import uuid
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path

from .core import (
    extract_evidence,
    _results_span,
    key_for,
    norm_doi,
    safe_pdf_name,
    title_key,
    normalize_pdf_text,
)
from .models import AuditEvent, Record
from .net import HttpClient, NetworkError, redact_url
from .sources import add_pdf_url


@dataclass
class PdfIndex:
    by_name: dict[str, Path]
    paths: list[Path] = field(default_factory=list)
    excluded_paths: set[str] = field(default_factory=set)

    @classmethod
    def build(cls, root: Path, *, honor_rejections: bool = True) -> "PdfIndex":
        by_name: dict[str, Path] = {}
        paths: list[Path] = []
        if not root.exists():
            return cls(by_name, paths)
        rejections = _load_pdf_rejections(root) if honor_rejections else {}
        root_path = root.resolve() if not honor_rejections else None
        try:
            candidates = sorted(root.rglob("*.pdf"), key=lambda p: (
                0 if p.parent.name == "_litsearch_accepted" else 1, p.as_posix().casefold()
            ))
            for path in candidates:
                try:
                    if root_path is not None and not path.resolve().is_relative_to(root_path):
                        continue
                    if path.is_file() and path.stat().st_size > 1_000:
                        path_key = str(path.resolve())
                        rejected_hash = rejections.get(path_key)
                        if rejected_hash and _sha256_file(path) == rejected_hash:
                            continue
                        paths.append(path)
                        by_name.setdefault(path.name.lower(), path)
                except (OSError, RuntimeError):
                    continue
        except OSError:
            pass
        return cls(by_name, paths)

    def matching_paths(self, record: Record) -> Iterator[Path]:
        current = safe_pdf_name(record).lower()
        suffix_prefix = Path(current).stem + "--"
        legacy = _legacy_pdf_name(record)
        yield from (path for path in self.paths if path.name.lower() == current)
        yield from (path for path in self.paths if path.name.lower().startswith(suffix_prefix))
        if legacy:
            yield from (path for path in self.paths if path.name.lower() == legacy)

    def find(self, record: Record) -> Path | None:
        current_name = safe_pdf_name(record).lower()
        current = self.by_name.get(current_name)
        if current and str(current.resolve()) not in self.excluded_paths:
            return current
        # New accepted files get a content suffix when a historical filename
        # already exists; recognize those without treating rejected artifacts as PDFs.
        current_stem = Path(current_name).stem + "--"
        for path in self.paths:
            if str(path.resolve()) not in self.excluded_paths and path.name.lower().startswith(current_stem):
                return path
        # Migration lookup only; a legacy filename never proves PDF identity.
        legacy_path = self.by_name.get(_legacy_pdf_name(record))
        if legacy_path and str(legacy_path.resolve()) not in self.excluded_paths:
            return legacy_path
        return None

    def add(self, path: Path) -> None:
        if path not in self.paths:
            self.paths.append(path)
        self.by_name[path.name.lower()] = path

    def discard(self, path: Path) -> None:
        resolved = str(path.resolve())
        self.excluded_paths.add(resolved)
        self.by_name = {name: candidate for name, candidate in self.by_name.items()
                        if str(candidate.resolve()) != resolved}


def _legacy_pdf_name(record: Record) -> str:
    if not record.doi:
        return ""
    return re.sub(r"[^A-Za-z0-9._-]+", "_", record.doi.replace("/", "_").replace(":", "_")).lower() + ".pdf"


_PDF_REJECTIONS = ".litsearch_pdf_rejections.json"


def _load_pdf_rejections(root: Path) -> dict[str, str]:
    path = root / _PDF_REJECTIONS
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(payload, dict):
            return {str(key): value for key, value in payload.items()
                    if isinstance(key, str) and isinstance(value, str)}
    except (OSError, ValueError):
        pass
    return {}


def _remember_pdf_rejection(root: Path, path: Path) -> None:
    """Keep invalid historical files out of later filename-only library lookups."""
    if not path.is_file():
        return
    entries = _load_pdf_rejections(root)
    entries[str(path.resolve())] = _sha256_file(path)
    _atomic_write_bytes((root / _PDF_REJECTIONS),
                        json.dumps(entries, ensure_ascii=False, sort_keys=True).encode("utf-8"))


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _clear_pdf_derivatives(record: Record) -> None:
    record.results_excerpt = ""
    record.results_pages = []
    record.pdf_identity_status = "unverified"
    record.pdf_sha256 = ""
    record.evidence = []


def _pdf_rejection_reason(record: Record, path: Path, max_pages: int = 80) -> str:
    try:
        with path.open("rb") as handle:
            header = handle.read(5)
        if path.stat().st_size < 1_000 or not header.startswith(b"%PDF"):
            return "响应不是有效PDF开头或小于1KB"
        text = extract_text_from_pdf(path, max_pages=max_pages)
    except Exception as exc:
        return f"PDF读取失败：{type(exc).__name__}: {exc}"
    if not text.strip():
        return "PDF解析失败或未提取到文本"
    if not pdf_matches_record(record, text):
        if re.search(r"(?i)supplementary (?:material|information)|supporting information|additional file", text[:1500]):
            return "检测到补充材料标记，不能作为正文"
        return "PDF首页题名及DOI/PMID身份未同时匹配"
    return ""


def _store_candidate_pdf(pdf_dir: Path, record: Record, body: bytes, *, accepted: bool, attempt: int) -> Path:
    if accepted:
        target_dir = pdf_dir / "_litsearch_accepted"
        base_name = safe_pdf_name(record)
        base = target_dir / base_name
        if base.is_file() and _sha256_file(base) == hashlib.sha256(body).hexdigest():
            return base
        if not base.exists():
            target = base
        else:
            target = target_dir / f"{Path(base_name).stem}--{hashlib.sha256(body).hexdigest()[:16]}.pdf"
            if target.is_file() and _sha256_file(target) == hashlib.sha256(body).hexdigest():
                return target
            while target.exists():
                target = target.with_name(f"{target.stem}-{uuid.uuid4().hex[:8]}{target.suffix}")
    else:
        target_dir = pdf_dir / "_litsearch_rejected"
        target = target_dir / f"{Path(safe_pdf_name(record)).stem}--{attempt}-{uuid.uuid4().hex}.rejected"
    target_dir.mkdir(parents=True, exist_ok=True)
    _atomic_write_bytes(target, body)
    return target


def _accept_pdf(record: Record, path: Path) -> None:
    record.pdf_file = str(path.resolve())
    record.pdf_identity_status = "matched"
    record.pdf_sha256 = _sha256_file(path)


def find_existing_pdf(record: Record, pdf_dir: Path, index: PdfIndex | None = None) -> Path | None:
    return (index or PdfIndex.build(pdf_dir)).find(record)


def link_existing_pdfs(records: list[Record], pdf_dir: Path, index: PdfIndex | None = None) -> PdfIndex:
    pdf_index = index or PdfIndex.build(pdf_dir)
    for record in records:
        if record.pdf_file:
            try:
                path = Path(record.pdf_file).resolve()
                if path.is_relative_to(pdf_dir.resolve()) and path.is_file() and path.stat().st_size > 1_000:
                    continue
            except OSError:
                pass
            record.processing_warnings.append("旧JSON中的PDF路径已失效或不在指定PDF库内，已清除。")
            record.pdf_file = ""
        candidate = pdf_index.find(record)
        if candidate and candidate.resolve().is_relative_to(pdf_dir.resolve()):
            record.pdf_file = str(candidate.resolve())
    return pdf_index


def add_candidate_pdf_urls(
    record: Record,
    *,
    client: HttpClient,
    email: str,
    timeout: int = 12,
    include_landing: bool = False,
) -> list[AuditEvent]:
    events: list[AuditEvent] = []
    if not record.doi:
        return events
    doi = record.doi
    record_key = key_for(record)

    discovery_calls: list[tuple[str, str]] = [
        (
            "pmc",
            "https://www.ncbi.nlm.nih.gov/pmc/utils/idconv/v1.0/?"
            + urllib.parse.urlencode({"ids": doi, "format": "json"}),
        ),
        (
            "crossref",
            f"https://api.crossref.org/works/{urllib.parse.quote(doi)}?"
            + urllib.parse.urlencode({"mailto": email}),
        ),
    ]
    if email:
        discovery_calls.insert(
            1,
            (
                "unpaywall",
                f"https://api.unpaywall.org/v2/{urllib.parse.quote(doi)}?"
                + urllib.parse.urlencode({"email": email}),
            ),
        )
    else:
        events.append(
            AuditEvent(
                stage="pdf_discovery",
                status="skipped",
                source="unpaywall",
                record_key=record_key,
                message="缺少联系邮箱，按 Unpaywall API 规则跳过。",
            )
        )

    for source, url in discovery_calls:
        try:
            data = client.get_json(url, timeout=timeout)
            if source == "pmc":
                for item in data.get("records") or []:
                    pmcid = item.get("pmcid")
                    if pmcid:
                        record.pmcid = record.pmcid or str(pmcid)
                        add_pdf_url(record, f"https://pmc.ncbi.nlm.nih.gov/articles/{pmcid}/pdf/")
            elif source == "unpaywall":
                best = data.get("best_oa_location") or {}
                add_pdf_url(record, best.get("url_for_pdf"))
                for location in data.get("oa_locations") or []:
                    add_pdf_url(record, location.get("url_for_pdf"))
            else:
                message = data.get("message") or {}
                for link in message.get("link") or []:
                    target = link.get("URL")
                    content_type = str(link.get("content-type") or "").lower()
                    if target and ("pdf" in content_type or str(target).lower().endswith(".pdf")):
                        add_pdf_url(record, target)
        except Exception as exc:
            events.append(
                AuditEvent(
                    stage="pdf_discovery",
                    status="failed",
                    source=source,
                    record_key=record_key,
                    url=url,
                    message=f"{type(exc).__name__}: {exc}",
                )
            )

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
                    message=f"{type(exc).__name__}: {exc}",
                )
            )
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
) -> list[AuditEvent]:
    pdf_dir.mkdir(parents=True, exist_ok=True)
    historical_files = {id(record): record.pdf_file for record in records}
    index = link_existing_pdfs(records, pdf_dir)
    downloaded = 0
    events: list[AuditEvent] = []
    for record in records:
        if max_pdfs is not None and downloaded >= max_pdfs:
            break
        # A serialized path is a candidate, not proof. Re-establish PDF identity
        # before reusing it, and clear derived evidence while that check runs.
        _clear_pdf_derivatives(record)
        historical = historical_files.get(id(record), "")
        historical_path = Path(historical).resolve() if historical else None
        if historical_path and historical_path.is_relative_to(pdf_dir.resolve()):
            candidate_path = historical_path
        else:
            candidate_path = Path(record.pdf_file) if record.pdf_file else index.find(record)
        accepted_existing = False
        while candidate_path:
            reason = _pdf_rejection_reason(record, candidate_path)
            if not reason:
                _accept_pdf(record, candidate_path)
                events.append(AuditEvent(
                    stage="pdf_identity", status="success", source="existing_pdf",
                    record_key=key_for(record), url=str(candidate_path.resolve()),
                    message=f"已解析并匹配题名及标识，复用正文；文件={candidate_path.resolve()}",
                ))
                accepted_existing = True
                break
            try:
                _remember_pdf_rejection(pdf_dir, candidate_path)
            except OSError as exc:
                reason += f"；拒绝索引登记失败：{type(exc).__name__}: {exc}"
            index.discard(candidate_path)
            events.append(AuditEvent(
                stage="pdf_identity", status="rejected", source="existing_pdf",
                record_key=key_for(record), url=str(candidate_path.resolve()),
                message=f"{reason}；历史文件保留且不覆盖；文件={candidate_path.resolve()}",
            ))
            record.pdf_file = ""
            candidate_path = index.find(record)
        if accepted_existing:
            continue
        events.extend(
            add_candidate_pdf_urls(
                record,
                client=client,
                email=email,
                timeout=min(timeout, 12),
                include_landing=include_landing,
            )
        )
        for attempt, url in enumerate(record.pdf_urls[:max_urls_per_record], 1):
            try:
                response = client.get_bytes(url, timeout=timeout, max_bytes=max_pdf_bytes)
                with tempfile.TemporaryDirectory(prefix="litsearch-pdf-") as staging:
                    staged_pdf = Path(staging) / "candidate.pdf"
                    staged_pdf.write_bytes(response.body)
                    reason = _pdf_rejection_reason(record, staged_pdf)
                if reason:
                    rejected_path = _store_candidate_pdf(pdf_dir, record, response.body,
                                                         accepted=False, attempt=attempt)
                    events.append(AuditEvent(
                        stage="pdf_download", status="rejected", source="candidate_url",
                        record_key=key_for(record), url=url,
                        message=(f"{reason}；Content-Type={response.content_type}; "
                                 f"request_url={redact_url(url)}; final_url={redact_url(response.final_url)}; "
                                 f"saved_file={rejected_path.resolve()}"),
                    ))
                    continue
                accepted_path = _store_candidate_pdf(pdf_dir, record, response.body,
                                                     accepted=True, attempt=attempt)
                _accept_pdf(record, accepted_path)
                index.add(accepted_path)
                downloaded += 1
                events.append(
                    AuditEvent(
                        stage="pdf_download",
                        status="success",
                        source="candidate_url",
                        record_key=key_for(record),
                        url=response.final_url,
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
                        url=url,
                        message=f"{type(exc).__name__}: {exc}",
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


def extract_text_from_pdf(path: Path | bytes, max_pages: int = 80) -> str:
    data = path if isinstance(path, bytes) else _read_pdf_snapshot(path)
    if not data or len(data) > _MAX_PDF_READ_BYTES:
        return ""
    try:
        from pypdf import PdfReader
    except ImportError:
        return ""
    try:
        reader = PdfReader(io.BytesIO(data))
        pages = reader.pages[:max_pages]
    except Exception:
        return ""
    chunks: list[str] = []
    for page_number, page in enumerate(pages, 1):
        try:
            content = page.extract_text() or ""
            if content.strip():
                chunks.append(f"\n\n[[PAGE {page_number}]]\n{content}")
        except Exception:
            continue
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
    markers = [
        (match.start(), int(match.group(1)))
        for match in re.finditer(r"\[\[PAGE (\d+)]]", normalized_full_text)
    ]
    current_page = 0
    pages: list[int] = []
    for position, page in markers:
        if position <= start:
            current_page = page
        elif position <= end:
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


def pdf_matches_record(record: Record, text: str) -> bool:
    """Both identifier and full title must appear in the opening page, not references."""
    opening = re.split(r"\[\[PAGE (?:[2-9]|\d{2,})]]", text, maxsplit=1)[0][:12_000]
    opening = re.split(r"(?im)^\s*(?:\d+[. ]+)?(?:references|bibliography)\s*$", opening, maxsplit=1)[0]
    if re.search(r"(?i)supplementary (?:material|information)|supporting information|additional file", opening[:1500]):
        return False
    normalized = title_key(opening).replace(" ", "")
    title = title_key(record.title).replace(" ", "")
    if len(title) < 25 or title not in normalized or normalized.find(title) > 2000:
        return False
    if record.doi:
        expected = norm_doi(record.doi)
        doi_text = re.sub(r"[‐‑‒–—−]", "-", opening)
        closing_brackets = {")": "(", "]": "[", "}": "{", ">": "<"}
        closing_quotes = {'"': '"', "'": "'", "“": "”", "‘": "’"}
        for match in re.finditer(
            r"""(?<![\w.])(?P<quote>["'“‘])?(?P<url>https?://(?:dx\.)?doi\.org/)?"""
            r"(?P<doi>10\.\d{4,9}/[^\s\x00-\x1f]+)",
            doi_text, re.I,
        ):
            candidate = match["doi"]
            if match["url"]:
                # URL delimiters are meaningful before percent decoding the path.
                path_and_tail = re.split(r"[?#]", candidate, maxsplit=1)
                if len(path_and_tail) == 2:
                    if expected and norm_doi(path_and_tail[0]) == expected:
                        return True
                    continue
            closing_quote = closing_quotes.get(match["quote"])
            while candidate:
                if expected and norm_doi(candidate) == expected:
                    return True
                last = candidate[-1]
                opener = closing_brackets.get(last)
                # Strip prose punctuation and unmatched wrapping brackets only at the end.
                if last == closing_quote:
                    candidate = candidate[:-1]
                    closing_quote = None
                elif last in ".,;:!。；，：！？" or (opener and candidate.count(last) > candidate.count(opener)):
                    candidate = candidate[:-1]
                else:
                    break
        return False
    return bool(record.pmid and re.search(r"(?i)PMID\s*:?\s*" + re.escape(record.pmid) + r"\b", opening))


def _offline_pdf_paths(record: Record, root: Path, index: PdfIndex, events: list[AuditEvent]) -> Iterator[Path]:
    def inside_library(path: Path) -> Path | None:
        try:
            resolved = path.resolve()
        except (OSError, RuntimeError, ValueError):
            return None
        return resolved if resolved.is_relative_to(root) else None

    tried: set[Path] = set()
    if record.pdf_file:
        historical = inside_library(Path(record.pdf_file))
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
    for candidate in index.matching_paths(record):
        resolved = inside_library(candidate)
        if resolved is not None and resolved not in tried:
            tried.add(resolved)
            yield resolved


def enrich_from_pdfs(records: list[Record], max_pages: int = 80, *,
                     offline_pdf_dir: Path | None = None) -> list[AuditEvent]:
    events: list[AuditEvent] = []
    offline_root = offline_pdf_dir.resolve() if offline_pdf_dir is not None else None
    # An old path/hash rejection is not evidence against a different record.
    offline_index = PdfIndex.build(offline_root, honor_rejections=False) if offline_root is not None else None
    for record in records:
        if offline_root is not None and offline_index is not None:
            _clear_pdf_derivatives(record)
            paths = _offline_pdf_paths(record, offline_root, offline_index, events)
        else:
            record.results_excerpt, record.results_pages = "", []
            record.pdf_identity_status, record.pdf_sha256 = "unverified", ""
            paths = iter([Path(record.pdf_file)] if record.pdf_file else [])
        failure_warning = ""
        for attempt, path in enumerate(paths):
            data = _read_pdf_snapshot(path)
            text = extract_text_from_pdf(data, max_pages=max_pages) if data else ""
            if text and pdf_matches_record(record, text):
                record.pdf_identity_status = "matched"
                record.pdf_sha256 = hashlib.sha256(data).hexdigest()
                if offline_root is not None:
                    record.pdf_file = str(path)
                    events.append(AuditEvent("pdf_identity", "success", "已解析并匹配库内PDF",
                                             source="existing_pdf", record_key=key_for(record), url=str(path)))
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
            elif text:
                if attempt == 0:
                    record.pdf_identity_status = "mismatch_or_unconfirmed"
                    failure_warning = "PDF首页未同时匹配题名和DOI/PMID；不提取为该文证据，需人工核对。"
                events.append(AuditEvent("pdf_identity", "rejected", "PDF身份未确认", record_key=key_for(record),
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
            if failure_warning:
                record.processing_warnings.append(failure_warning)
        if not record.corresponding_author and record.authors:
            record.corresponding_author = (
                "未由全文确认通讯作者；作者候选：" + "; ".join(record.authors[:3])
            )
        extract_evidence(record)
    return events
