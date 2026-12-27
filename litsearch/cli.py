from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import re
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from threading import Event, Lock
from typing import TYPE_CHECKING, Any, Sequence

from . import __version__
from .batch_notices import link_batch_notices
from .core import (
    ID_ONLY_SEPARATE, LIBRARY_COLLISION, LOCATION_CONFLICT, classify_and_score, extract_evidence, has_retraction_label, key_for,
    merge_records, passes_final_scope, record_fingerprint,
)
from .evidence import (
    ReviewDecisionError, apply_review_decisions, build_evidence_cards, read_review_file,
    review_decision_items, write_review_bundle,
)
from .jsonio import MAX_INPUT_JSON_BYTES, loads
from .models import SOURCE_QUARANTINE, AuditEvent, Record
from .net import HttpClient
from .outputs import (
    CheckpointError, RawRecordCheckpoints, _atomic_text_writer, _atomic_write_text, _write_csv, write_outputs,
    write_discovery_provenance, write_records_json, write_run_audit,
)
from .pdfs import PdfTextCache, _sha256_file, download_pdfs, enrich_from_pdfs, link_existing_pdfs
from .reference_export import REFERENCE_FILES
from .review_queue import (SnapshotRanges, preprint_links, write_import_issues, write_publication_dates,
                           write_review_queue)
from .review_overview import write_overview
from .source_notices import typed_notices
from .sources import fetch_europepmc, fetch_openalex, fetch_pubmed
from .topics import KeywordTopic, Topic, keyword_topic, load_topic
from .verification import MetadataStore, SnapshotScope, verify_record

if TYPE_CHECKING:
    from .selected_checks import SelectedChecks

EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="按独立关键词或课题配置检索、核验并整理证据。")
    subject = parser.add_mutually_exclusive_group()
    subject.add_argument("--topic", help="内置 pantothenate（默认）/lysine/glutathione 或课题JSON路径。")
    subject.add_argument("--keyword", action="append", help="只检索给定短语，可重复；不混入默认课题。")
    parser.add_argument("--out-dir", default="", help="新的空输出目录；默认自动生成独立运行目录。")
    parser.add_argument("--pdf-dir", default="pdf_library")
    parser.add_argument("--cache-dir", default=".litsearch-cache", help="权威元数据快照目录；本地可信存储。")
    parser.add_argument("--source", dest="sources", action="append", choices=("europepmc", "openalex", "pubmed"),
                        help="可重复；默认 europepmc（无需API key）。")
    parser.add_argument("--search-max", type=int, default=500, help="Europe PMC 检索预算，超出会报告截断。")
    parser.add_argument("--per-query", type=int, default=100, help="OpenAlex 单页上限1-200，非穷尽检索。")
    parser.add_argument("--pubmed-max", type=int, default=300)
    parser.add_argument("--score-threshold", type=int, default=0, help="仅排序过滤，不是相关性概率；默认不按分数删文。")
    parser.add_argument("--core-only", action="store_true")
    parser.add_argument("--max-pdfs", type=int, default=20, help="新增PDF预算；0表示不限。")
    parser.add_argument("--download-timeout", type=int, default=20)
    parser.add_argument("--max-urls-per-record", type=int, default=4)
    parser.add_argument("--max-pdf-mb", type=int, default=50)
    parser.add_argument("--max-pdf-pages", type=int, default=80)
    parser.add_argument("--download-pdfs", action="store_true", help="明确启用联网PDF获取；默认只关联本地库。")
    parser.add_argument("--skip-download", action="store_true", help="兼容旧命令，关闭下载。")
    parser.add_argument("--skip-pdf-extraction", action="store_true")
    parser.add_argument("--discover-landing-pdfs", action="store_true", help="启用额外的落地页候选发现；链接不代表OA许可或PDF身份。")
    parser.add_argument("--skip-landing-discovery", action="store_true")
    parser.add_argument("--allow-partial-sources", action="store_true")
    inputs = parser.add_mutually_exclusive_group()
    inputs.add_argument("--from-json", default="", help="离线重新审查；默认只用未过期核验缓存，不偷偷联网。")
    inputs.add_argument("--from-library", action="append", metavar="FILE",
                        help="离线导入 PubMed NBIB、EndNote XML、ENW、RIS 或 BibTeX（需 bibtex 扩展）。"
                             "PubMed、ENW 和 RIS 标签文本可用 .txt 后缀。可多次指定。")
    inputs.add_argument("--from-discovery", default="", help="从补检索目录读取计划、候选及来源，默认离线复核。")
    parser.add_argument("--merge-by-id-only", action="store_true",
                        help="导入书目或 JSON 时仅按 DOI 或 PMID 合并。缺少可用编号的记录逐条保留。")
    parser.add_argument("--library-keyword-hints", action="store_true",
                        help="在导入书目时补查关键词字段，只列出题名和摘要未命中的线索，不改变筛选结果。")
    parser.add_argument("--verify-online", action="store_true", help="允许联网核验导入记录的标识符，复用有效快照并补查异常空结果。")
    parser.add_argument("--refresh-verification", action="store_true", help="重新请求核验元数据，跳过缓存。")
    parser.add_argument("--cache-max-age-days", type=int, default=7)
    parser.add_argument("--review-decisions", action="append",
                        help="人工填写的审阅 JSON，可重复指定同一课题互不重叠的分卷。每份最大 10 MiB。")
    parser.add_argument(
        "--supplement-manifest", default="",
        help="可选JSON，显式列出本地补充材料文件及记录角色；不自动发现或下载补充材料。",
    )
    parser.add_argument("--reuse-derived-fields", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--email", default=os.environ.get("LIT_SEARCH_EMAIL", ""))
    parser.add_argument("--openalex-api-key", default=os.environ.get("OPENALEX_API_KEY", ""))
    parser.add_argument("--ncbi-api-key", default=os.environ.get("NCBI_API_KEY", ""))
    parser.add_argument("--network-retries", type=int, default=2)
    parser.add_argument("--verification-workers", type=int, default=3, help="身份核验并发数1-4；共享请求节流。")
    return parser


def _validate_args(parser: argparse.ArgumentParser, args: argparse.Namespace) -> None:
    libraries = _input_paths(args.from_library)
    if any(not path.strip() for path in libraries):
        parser.error("--from-library 需要提供文献文件路径")
    if args.from_library and args.sources:
        parser.error("--from-library 读取本地文献，不能同时用 --source 发起检索")
    if args.merge_by_id_only and not (libraries or args.from_json):
        parser.error("--merge-by-id-only 仅适用于 --from-library 或 --from-json")
    if args.library_keyword_hints and not (libraries and args.keyword):
        parser.error("--library-keyword-hints 需要同时指定 --from-library 和 --keyword")
    if args.from_discovery and (args.topic is not None or args.keyword or args.sources):
        parser.error("--from-discovery 沿用已保存的课题和来源，不能另设 --topic、--keyword 或 --source")
    if args.keyword and args.core_only:
        parser.error("--keyword 没有生产研究分级，不能与 --core-only 同用")
    args.sources = list(dict.fromkeys(args.sources or ["europepmc"]))
    ranges = {"per_query": (1, 200), "pubmed_max": (1, 10_000), "search_max": (1, 100_000),
              "score_threshold": (0, 100), "max_pdfs": (0, 10_000), "download_timeout": (1, 300),
              "max_urls_per_record": (1, 20), "max_pdf_mb": (1, 50), "max_pdf_pages": (1, 2000),
              "network_retries": (0, 10), "cache_max_age_days": (1, 30), "verification_workers": (1, 4)}
    for name, (low, high) in ranges.items():
        if not low <= getattr(args, name) <= high:
            parser.error(f"--{name.replace('_', '-')} 必须在 {low} 到 {high} 之间")
    if not (args.from_json or args.from_discovery or args.from_library):
        if any(source in args.sources for source in ("pubmed", "openalex")) and not EMAIL_RE.fullmatch(args.email):
            parser.error("PubMed/OpenAlex 检索需要有效 --email")
        if "openalex" in args.sources and not args.openalex_api_key:
            parser.error("OpenAlex 需要 --openalex-api-key；也可使用 --source europepmc")
    if args.download_pdfs and not args.skip_download and not EMAIL_RE.fullmatch(args.email):
        parser.error("PDF发现需要有效联系邮箱 --email")
    if args.from_json and not Path(args.from_json).is_file():
        parser.error("--from-json 文件不存在")
    for index, path in enumerate(libraries, 1):
        if not Path(path).is_file():
            parser.error(f"--from-library 第 {index} 份文件不存在")
    if args.from_discovery and not Path(args.from_discovery).is_dir():
        parser.error("--from-discovery 目录不存在")
    if any(not Path(path).is_file() for path in _input_paths(args.review_decisions)):
        parser.error("--review-decisions 文件不存在")
    if args.supplement_manifest and not Path(args.supplement_manifest).is_file():
        parser.error("--supplement-manifest 文件不存在")
    if args.refresh_verification and (args.from_json or args.from_discovery or args.from_library) and not args.verify_online:
        parser.error("--refresh-verification 需要 --verify-online，或在线检索模式")


def _input_paths(value: str | list[str] | None) -> list[str]:
    # Also accept a pre-existing Namespace with the legacy single path.
    return [value] if isinstance(value, str) and value else value or []


def _load_reviews(paths: list[str], topic: Topic) -> tuple[dict, dict]:
    """Read once per part. Validate every topic and overlap before making verification requests."""
    def audit(payload: dict) -> dict:
        canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)
        return {"decisions": len(payload["decisions"]),
                "canonical_json_sha256": hashlib.sha256(canonical.encode("utf-8")).hexdigest()}

    decisions = []
    prior: set[tuple[str, str]] = set()
    parts = []
    total = 0
    for part, path in enumerate(paths, 1):
        try:
            payload, size = read_review_file(Path(path))
            total += size
            if total > MAX_INPUT_JSON_BYTES:
                raise ValueError("人工审阅分卷合计超过 200 MiB")
            rows = review_decision_items(payload, topic)
        except ReviewDecisionError as exc:
            raise exc.in_file(part) from exc
        except ValueError as exc:
            raise ValueError(f"第 {part} 份审阅文件，{exc}") from exc
        if len(paths) == 1:
            return payload, audit(payload)
        current = set()
        for number, row in enumerate(rows, 1):
            key, fingerprint = row.get("record_key"), row.get("record_hash")
            if not isinstance(key, str) or not isinstance(fingerprint, str):
                raise ValueError(f"第 {part} 份审阅文件，第 {number} 条决定，人工审阅分卷缺少记录标识")
            if (key, fingerprint) in prior:
                raise ValueError(f"第 {part} 份审阅文件，第 {number} 条决定，人工审阅分卷中有重复记录，请为每个记录只保留一个决定")
            current.add((key, fingerprint))
        prior.update(current)
        parts.append(audit(payload))
        decisions.extend(rows)
    combined = {"schema_version": 1, "topic_hash": topic.fingerprint, "decisions": decisions}
    return combined, {**audit(combined), "parts": parts}


def _apply_reviews(records: list[Record], topic: Topic, payload: dict, audit: dict, checks: list[dict]) -> list[dict]:
    try:
        return apply_review_decisions(records, topic, payload=payload, checks=checks)
    except ReviewDecisionError as exc:
        # The manifest already counts each file, including empty ones. Resolve
        # the local position only on error, without changing the audited inputs.
        number = exc.number
        for part, info in enumerate(audit.get("parts", (audit,)), 1):
            if number <= info["decisions"]:
                raise exc.in_file(part, number) from exc
            number -= info["decisions"]
        raise


def _load_records(path: Path, *, manifest: dict[str, Any] | None = None,
                  comparison_alerts: dict[int, str] | None = None) -> list[Record]:
    if path.stat().st_size > MAX_INPUT_JSON_BYTES:
        raise ValueError("输入JSON超过200MB安全上限")
    raw = path.read_bytes()
    if manifest is not None:
        source = {"path": str(path.resolve()), "sha256": hashlib.sha256(raw).hexdigest()}
    text = raw.decode("utf-8-sig")
    del raw
    payload = loads(text)
    del text
    if isinstance(payload, dict):
        payload = payload.get("records")
    if not isinstance(payload, list):
        raise ValueError("输入JSON必须是记录数组，或含records数组的对象")
    if comparison_alerts is not None:
        from .candidate_diff import _alerts

    records = []
    for index, item in enumerate(payload, 1):
        if not isinstance(item, dict):
            raise ValueError(f"第{index}条记录不是对象")
        try:
            record = Record.from_dict(item)
            # The local comparison can retain fixed caution labels only.
            # Do not retain the original record or restore any trust fields.
            if comparison_alerts is not None and (warning := _alerts(record)):
                comparison_alerts[index - 1] = warning
            record.clear_derived_fields()
            records.append(record)
        except ValueError as exc:
            raise ValueError(f"第{index}条记录无效：{exc}") from exc
    if manifest is not None:
        manifest["input"] = source
    return records


def _load_supplement_manifest(path: Path, records: list[Record]) -> dict[str, list[dict[str, str]]]:
    """Hash explicitly listed local supplement files for their matched records."""
    if path.stat().st_size > 10 * 1024 * 1024:
        raise ValueError("补充材料清单超过10MB")
    payload = loads(path.read_text(encoding="utf-8-sig"))
    if (not isinstance(payload, dict) or type(payload.get("schema_version")) is not int
            or payload.get("schema_version") != 1
            or not isinstance(payload.get("materials"), list)):
        raise ValueError("补充材料清单必须使用schema_version=1和materials数组")

    key_counts: dict[str, int] = {}
    for record in records:
        key = key_for(record)
        key_counts[key] = key_counts.get(key, 0) + 1

    dependencies: dict[str, list[dict[str, str]]] = {}
    for index, item in enumerate(payload["materials"], 1):
        if not isinstance(item, dict) or set(item) != {"record_key", "role", "path"}:
            raise ValueError(
                f"补充材料 {index} 必须且只能包含record_key、role、path；SHA-256由CLI计算"
            )
        record_key, role, material_path = item["record_key"], item["role"], item["path"]
        if not isinstance(record_key, str) or not record_key:
            raise ValueError(f"补充材料 {index} 缺少record_key")
        if key_counts.get(record_key, 0) != 1:
            raise ValueError(f"补充材料 {index} 的record_key不存在或不唯一")
        if not isinstance(role, str) or not role:
            raise ValueError(f"补充材料 {index} 缺少role")
        if not isinstance(material_path, str) or not material_path:
            raise ValueError(f"补充材料 {index} 缺少本地path")

        local_path = Path(material_path)
        if not local_path.is_absolute():
            local_path = path.parent / local_path
        if not local_path.is_file():
            raise ValueError(f"补充材料 {index} 的本地文件不存在")
        dependencies.setdefault(record_key, []).append({"role": role, "sha256": _sha256_file(local_path)})
    return dependencies


def _safe_args(args: argparse.Namespace) -> dict[str, Any]:
    hidden = {"email", "openalex_api_key", "ncbi_api_key"}
    return {k: v for k, v in vars(args).items() if k not in hidden} | {
        key + "_configured": bool(getattr(args, key)) for key in hidden
    }


def _fetch_sources(args: argparse.Namespace, topic: Topic, client: HttpClient, store: MetadataStore,
                   checkpoints: RawRecordCheckpoints, events: list[AuditEvent], counts: dict[str, int]) -> None:
    common = dict(client=client, topic=topic, events=events, on_batch=checkpoints.append)
    functions = {
        "europepmc": lambda: fetch_europepmc(args.search_max, store=store, **common),
        "openalex": lambda: fetch_openalex(args.per_query, api_key=args.openalex_api_key, email=args.email, **common),
        "pubmed": lambda: fetch_pubmed(args.pubmed_max, email=args.email, api_key=args.ncbi_api_key, **common),
    }
    succeeded = 0
    for source in args.sources:
        before = len(checkpoints.records)
        try:
            functions[source]()
        except (Exception, KeyboardInterrupt) as exc:
            received = len(checkpoints.records) - before
            if received:
                counts[source] = received
            events.append(AuditEvent("search", "failed", f"{type(exc).__name__}: {exc}", source=source))
            if isinstance(exc, (CheckpointError, KeyboardInterrupt)):
                raise
            if not args.allow_partial_sources:
                raise RuntimeError(f"{source}检索失败，已保留收到的原始记录；重试或明确 --allow-partial-sources") from exc
        else:
            succeeded += 1
            counts[source] = len(checkpoints.records) - before
            events.append(AuditEvent("search", "success", f"读取{counts[source]}条", source=source))
    if not succeeded:
        raise RuntimeError("全部检索源失败，不能把空结果报告为成功")


def _verify_candidates(candidates: list[Record], store: MetadataStore, workers: int,
                       events: list[AuditEvent]) -> None:
    """At most one active task per worker. Emit the audit in candidate order."""
    total = len(candidates)

    def progress(count: int) -> None:
        if count % 10 == 0:
            print(f"身份核验 {count}/{total}", file=sys.stderr)

    if workers == 1 or total <= 1 or not any(rec.doi or rec.pmid for rec in candidates):
        for count, record in enumerate(candidates, 1):
            events.extend(verify_record(record, store))
            progress(count)
        return

    remaining = iter(enumerate(candidates))
    lock = Lock()
    stop = Event()
    audits: list[list[AuditEvent] | None] = [None] * total
    completed = 0

    def worker() -> None:
        nonlocal completed
        try:
            while not stop.is_set():
                with lock:
                    item = next(remaining, None)
                if item is None:
                    break
                index, record = item
                audits[index] = verify_record(record, store)
                with lock:
                    completed += 1
                    progress(completed)
        except BaseException:
            stop.set()
            raise

    try:
        with ThreadPoolExecutor(max_workers=workers) as executor:
            try:
                tasks = [executor.submit(worker) for _ in range(min(workers, total))]
                for task in tasks:
                    task.result()
            finally:
                stop.set()
    finally:
        for audit in audits:
            if audit:
                events.extend(audit)


def screening_lists(merged: list[Record], *, threshold: int = 0, core_only: bool = False,
                    requested: set[str] | None = None) -> tuple[list[Record], list[Record]]:
    """Use the same scope for the desktop picker, verification and evidence processing."""
    candidates, notice_audits = [], []
    for rec in merged:
        requested_by_reviewer = requested and record_fingerprint(rec) in requested
        if rec.relevance_status == "excluded_document" and has_retraction_label(rec):
            # Retain a locator for the reason an original article was pulled.
            # It must not enter the normal PDF or evidence processing lists.
            if (rec.doi or rec.pmid) and (requested_by_reviewer or rec.relevance_score >= max(threshold, 1)):
                notice_audits.append(rec)
        elif requested_by_reviewer or (rec.relevance_score >= threshold
                                       and passes_final_scope(rec, include_auxiliary=not core_only)):
            candidates.append(rec)
    return candidates, notice_audits


def run(args: argparse.Namespace, *, selection: SelectedChecks | None = None,
        previous_round: tuple[int, dict] | None = None, local_terms: tuple[str, ...] = (),
        source_baseline: dict | None = None, collection=None,
        snapshot_scope: SnapshotScope | None = None) -> dict[str, Any]:
    local_pdf = selection.local_pdf if selection is not None else None
    if local_pdf is not None and (
        snapshot_scope is None or args.skip_pdf_extraction or args.download_pdfs
        or args.cache_max_age_days > 7 or Path(args.pdf_dir) != local_pdf.root
        or local_terms != selection.selection.search.local_terms or previous_round is not None
        or source_baseline is not None
    ):
        raise ValueError("单篇 PDF 只能与原选篇和有效的本地核验快照一起核对。")
    if local_pdf is not None:
        # Reject network and redirected paths before the general output
        # directory guard can resolve the library.
        local_pdf.checked_path()
    # A single, explicitly bound PDF never enables library discovery.
    skip_library = args.skip_pdf_extraction or local_pdf is not None
    if snapshot_scope is not None and not (
        args.from_discovery and args.skip_download and skip_library
        and not (args.verify_online or args.refresh_verification or args.review_decisions
                 or args.supplement_manifest or collection)
        and (selection is None or (selection.client is None
                                   and selection.selection.outgoing().keys() == snapshot_scope.urls))
    ):
        raise ValueError("核验快照只用于公开检索的离线重放，不能同时联网或导入审核决定。")
    if selection is not None and not (
        args.from_discovery and (snapshot_scope is not None or
                                 (args.verify_online and args.refresh_verification and selection.client is not None))
        and args.skip_download and skip_library and args.verification_workers == 1
        and not (args.from_library or args.from_json or args.review_decisions or args.supplement_manifest)
    ):
        raise ValueError("选篇核验仅适用于单次公开检索，不支持下载或导入审核决定。")
    raw_records: list[Record] = []
    provenance = None
    query_coverage = None
    versions = None
    if collection is not None:
        if (args.from_discovery or args.from_library or args.from_json or args.verify_online or args.download_pdfs
                or not args.skip_download or not args.skip_pdf_extraction or args.review_decisions
                or args.supplement_manifest or args.keyword or args.topic or args.score_threshold):
            raise ValueError("合并只支持在本机按原检索词重新初筛。")
        topic, raw_records, provenance = collection.topic, collection.records, collection.provenance
    elif args.from_discovery:
        from .discovery_bridge import load_discovery_run
        topic, raw_records, provenance = load_discovery_run(Path(args.from_discovery))
    else:
        topic = keyword_topic(args.keyword) if args.keyword else load_topic(args.topic or "pantothenate")
    if local_terms:
        from .local_spellings import expand
        if (not args.from_discovery or not isinstance(topic, KeywordTopic) or args.score_threshold
                or args.review_decisions or args.supplement_manifest or args.merge_by_id_only
                or not args.skip_download or not skip_library or (args.verify_online and selection is None)):
            raise ValueError("补筛仅适用于原始公开关键词检索。")
        original_topic = topic
        topic = expand(original_topic, local_terms)
    if isinstance(topic, KeywordTopic) and args.core_only:
        raise ValueError("独立关键词课题不适用 --core-only")
    if previous_round is not None or source_baseline is not None:
        if (not args.from_discovery or not isinstance(topic, KeywordTopic) or args.verify_online
                or args.review_decisions or args.supplement_manifest or args.score_threshold):
            raise ValueError("续查对照仅适用于公开检索的本机初筛。")
        from .discovery import Discovery
        from .discovery_bridge import replay_records

        if source_baseline is not None:
            if previous_round is not None:
                raise ValueError("请分别比较新增来源和续查页面。")
            page, earlier, inspect = None, source_baseline, Discovery.inspect_sources
        else:
            page, earlier = previous_round
            inspect = Discovery.inspect_prefix
        prior = replay_records(inspect(Path(args.from_discovery), provenance["plan"], earlier))
        old = merge_records((r for r in prior if SOURCE_QUARANTINE not in r.processing_warnings),
                            topic, shared_titles={})
        previous, _ = screening_lists(old)
        withheld = {value for c in provenance["candidates"] if c["withheld"] for value in c["identifiers"]}
        del prior, old
    started = datetime.now(timezone.utc)
    out_dir = Path(args.out_dir or f"outputs_v3/{topic.id}/{started.strftime('%Y%m%dT%H%M%S_%fZ')}")
    pdf_dir = Path(args.pdf_dir)
    if out_dir.exists() and any(out_dir.iterdir()):
        raise ValueError("输出目录不是空目录；请换一个目录，以免覆盖历史审查或残留旧产物")
    if out_dir.resolve() in {pdf_dir.resolve(), Path(args.cache_dir).resolve()}:
        raise ValueError("输出目录不能与PDF库/核验缓存相同")
    out_dir.mkdir(parents=True, exist_ok=True)
    library = _input_paths(getattr(args, "from_library", None))
    offline = bool((args.from_json or args.from_discovery or library or collection is not None) and not args.verify_online)
    active_pdf_download = args.download_pdfs and not args.skip_download
    client = None
    if selection is not None:
        client = selection.client
    elif not offline or active_pdf_download:
        client = HttpClient(email=args.email, retries=args.network_retries)
    store = MetadataStore(Path(args.cache_dir), client, offline=offline,
                          refresh=args.refresh_verification, max_age_days=args.cache_max_age_days,
                          scope=snapshot_scope)
    events: list[AuditEvent] = []
    source_counts: dict[str, int] = {}
    _atomic_write_text(out_dir / "topic_snapshot.json", json.dumps(topic.to_dict(), ensure_ascii=False, indent=2))
    manifest: dict[str, Any] = {
        "schema_version": 3, "pipeline_version": __version__, "status": "running",
        "started_at_utc": started.isoformat(), "arguments": _safe_args(args),
        "topic": topic.to_dict(), "topic_hash": topic.fingerprint, "python": sys.version,
        "platform": platform.platform(), "queries": {source: topic.query(source) for source in args.sources},
    }
    if snapshot_scope is not None:
        manifest["offline_verification"] = {
            "started_at_utc": snapshot_scope.started.astimezone(timezone.utc).isoformat(),
            "completed_at_utc": snapshot_scope.completed.astimezone(timezone.utc).isoformat(),
        }
    if collection is not None:
        collection.describe(manifest)
        if provenance["input_status"] == "partial":
            events.append(AuditEvent("collection", "truncated", "合并仅使用通过校验的页面。请回原检索目录核对缺口。"))
        if provenance["counts"]["unresolved_observations"] or provenance["original_unresolved_references"]:
            events.append(AuditEvent("collection", "rejected", "部分原始条目需要核对，见未导入清单。"))
    elif provenance is not None:
        plan = provenance["plan"]
        manifest["arguments"]["sources"] = plan["sources"]
        manifest["queries"] = {source: plan.get("queries" if source == "europepmc" else f"{source}_queries", [])
                               for source in plan["sources"]}
        manifest["input"] = {"path": str((Path(args.from_discovery) / "discovery.json").resolve()),
                             "sha256": provenance["source_sha256"], "status": provenance["input_status"],
                             "plan_sha256": provenance["input_metadata"].get("plan_sha256"),
                             "counts": provenance["counts"]}
        if "paused_sources" in plan:
            manifest["input"]["paused_sources"] = plan["paused_sources"]
        if "crossref_filter" in plan:
            manifest["input"]["crossref_filter"] = plan["crossref_filter"]
        if "crossref_publisher_extra" in plan:
            manifest["input"]["crossref_publisher_extra"] = plan["crossref_publisher_extra"]
        if "europepmc_open_extra" in plan:
            manifest["input"]["europepmc_open_extra"] = plan["europepmc_open_extra"]
        if "openalex_filter" in plan:
            manifest["input"]["openalex_filter"] = plan["openalex_filter"]
        if "dblp_fields" in plan:
            from .dblp_keyword import CREDIT as DBLP_CREDIT
            manifest["input"]["dblp_fields"] = plan["dblp_fields"]
            manifest["input"]["dblp_attribution"] = DBLP_CREDIT
        if "doaj_fields" in plan:
            from .doaj_keyword import CREDIT as DOAJ_CREDIT
            manifest["input"]["doaj_fields"] = plan["doaj_fields"]
            manifest["input"]["doaj_attribution"] = DOAJ_CREDIT
        if "openaire_filter" in plan:
            from .openaire_keyword import CREDIT
            manifest["input"]["openaire_filter"] = plan["openaire_filter"]
            manifest["input"]["openaire_attribution"] = CREDIT
        if provenance["input_status"] == "partial":
            events.append(AuditEvent("discovery_import", "truncated", "补检索覆盖不完整，详见 discovery_provenance.json"))
        if "plan_sha256" not in provenance["input_metadata"]:
            events.append(AuditEvent("discovery_import", "rejected", "旧结果仅能核对课题指纹，缺少完整检索计划指纹"))
        if provenance["counts"]["unresolved_observations"] or provenance["original_unresolved_references"]:
            events.append(AuditEvent("discovery_import", "rejected", "存在无法转换的观察或引文，已保留供复核"))
    write_run_audit(out_dir, events, manifest)
    try:
        if args.from_json or provenance is not None or library:
            if library:
                from .library_check import write_field_checks
                from .library_import import LibraryKeywordHints, read_libraries

                manifest["queries"] = {}
                manifest["arguments"]["sources"] = []
                hints = LibraryKeywordHints(topic.products) if getattr(args, "library_keyword_hints", False) else None
                raw_records, info, issues = read_libraries([Path(p) for p in library], keyword_hints=hints)
                manifest["input"] = info
                if checks := write_field_checks(out_dir, info):
                    info["field_checks"] = checks
                    events.append(AuditEvent("library_import", "needs_review",
                                             f"题录内部有 {checks} 处字段冲突，见 library_field_checks.csv"))
                if len(library) == 1:
                    manifest["arguments"]["from_library"] = library[0]
                for part in info.get("files", [info]):
                    fmt = part["format"]
                    source_counts[fmt] = source_counts.get(fmt, 0) + part["imported"]
                    if "duplicate_of" in part:
                        events.append(AuditEvent("library_import", "needs_review",
                                      f"第 {part['index']} 份书目与第 {part['duplicate_of']} 份内容完全相同"))
                if issues:
                    columns = ["文件内序号", "未导入原因"]
                    if len(library) > 1:
                        columns.insert(0, "文件序号")
                    _write_csv(out_dir / "library_import_issues.csv", issues, columns)
                    events.append(AuditEvent("library_import", "rejected", f"跳过 {len(issues)} 条，见 library_import_issues.csv"))
            elif provenance is not None:
                write_discovery_provenance(out_dir / "discovery_provenance.json", provenance)
                if provenance["counts"]["unresolved_observations"] or provenance["original_unresolved_references"]:
                    manifest["import_issues"] = write_import_issues(out_dir, provenance)
                if count := write_publication_dates(out_dir, provenance, raw_records):
                    manifest["publication_dates"] = count
                if isinstance(topic, KeywordTopic):
                    from .query_coverage import QueryCoverage
                    query_coverage = QueryCoverage.from_provenance(provenance)
                versions = preprint_links(provenance)
                del provenance
            else:
                raw_records = _load_records(Path(args.from_json), manifest=manifest)
            write_records_json(out_dir / "raw_records.json", raw_records)
        else:
            checkpoints = RawRecordCheckpoints(out_dir, raw_records)
            try:
                _fetch_sources(args, topic, client, store, checkpoints, events, source_counts)
            finally:
                checkpoints.finish()
        quarantined = sum(SOURCE_QUARANTINE in record.processing_warnings for record in raw_records)
        if quarantined:
            events.append(AuditEvent("source_quarantine", "rejected",
                                     f"已隔离 {quarantined} 条异常来源记录，保留在 raw_records.json"))
        shared_titles = {}
        id_only = getattr(args, "merge_by_id_only", False)
        merged = merge_records((r for r in raw_records if SOURCE_QUARANTINE not in r.processing_warnings),
                               topic, shared_titles=shared_titles, identifiers_only=id_only)
        if id_only:
            missing = sum(ID_ONLY_SEPARATE in r.processing_warnings for r in merged)
            manifest["id_only_separate"] = missing
            if missing:
                events.append(AuditEvent("deduplication", "needs_review", f"{ID_ONLY_SEPARATE} {missing} 条"))
        if separate := sum(LOCATION_CONFLICT in r.processing_warnings for r in merged):
            manifest["separate_publications"] = separate
            events.append(AuditEvent("deduplication", "needs_review", f"{separate} 条记录因文献类型、刊名或卷期页码等有差异而分开保留"))
        if repeated := sum(LIBRARY_COLLISION in r.processing_warnings for r in merged):
            manifest["unnumbered_repetitions"] = repeated
            events.append(AuditEvent("deduplication", "needs_review", f"{repeated} 条记录需核对。{LIBRARY_COLLISION}"))
        if shared_titles:
            index_path = out_dir / "same_title_groups.json"
            with _atomic_text_writer(index_path, newline="\n") as handle:
                json.dump(shared_titles, handle, ensure_ascii=False, sort_keys=True, indent=2)
                handle.write("\n")
            manifest["shared_titles"] = {
                "file": index_path.name, "groups": len(shared_titles),
                "sha256": _sha256_file(index_path),
            }
        del shared_titles
        supplemental_dependencies = (
            _load_supplement_manifest(Path(args.supplement_manifest), merged)
            if args.supplement_manifest else {}
        )
        requested = set()
        review = None
        if args.review_decisions:
            review, manifest["review_input"] = _load_reviews(_input_paths(args.review_decisions), topic)
            requested = {d.get("record_hash") for d in review["decisions"]
                         if d.get("decision") == "include" and isinstance(d.get("record_hash"), str)}
        candidates, notice_audits = screening_lists(merged, threshold=args.score_threshold, core_only=args.core_only,
                                                    requested=requested)
        if local_terms:
            from .local_spellings import differences

            baseline = merge_records((r for r in raw_records if SOURCE_QUARANTINE not in r.processing_warnings),
                                     original_topic, shared_titles={})
            initial, _ = screening_lists(baseline)
            manifest["local_spelling"] = differences(out_dir, original_topic, local_terms, initial, candidates)
            del baseline, initial
        to_verify = candidates + notice_audits if notice_audits else candidates
        checked_notices = len(notice_audits)
        if selection is None:
            _verify_candidates(to_verify, store, args.verification_workers, events)
        else:
            to_verify = selection.targets(merged, candidates, notice_audits)
            excluded_ids = {id(r) for r in notice_audits}
            checked_notices = sum(id(r) in excluded_ids for r in to_verify)
            for rec in to_verify:
                events.extend(verify_record(rec, store, follow_new_doi=False))
        if checked_notices:
            manifest["notice_audits"] = {"excluded_articles_checked": checked_notices}
        # A matched registry record may have supplied the missing DOI or PMID.
        # Include notices filtered out by relevance, before building any cards.
        link_batch_notices(merged, use_checks=True)
        affected = sum(any(link["source"] == "batch" for link in rec.source_notices) for rec in merged)
        if affected:
            manifest["batch_notice_records"] = affected
            events.append(AuditEvent("batch_notices", "needs_review",
                                     f"{affected} 条记录的编号出现在同批通知中，暂停引用并核对通知"))
        for rec in candidates:
            # The desktop picker skips registry work on unselected articles. A
            # notice already present in the capture still applies to them.
            if (selection is not None and rec.identity_status == "unverified" and not rec.identity_checks
                    and typed_notices(rec.source_notices)):
                rec.identity_status = "publication_update"
                events.append(AuditEvent("source_notices", "needs_review", "原检索结果已有更新通知，未联网核验",
                                         record_key=key_for(rec)))
            # Identifier-free records still get an audit event. Their metadata
            # cannot be enriched by verify_record, so their screening is current.
            if rec.doi or rec.pmid:
                classify_and_score(rec, topic)
        if selection is not None and isinstance(topic, KeywordTopic):
            candidates.extend(selection.recover(to_verify, topic, args.score_threshold))
        # Re-screen authoritative abstracts. Keep ALL records and identity failures in
        # the audit instead of letting a conflict disappear behind relevance filtering.
        write_records_json(out_dir / "pre_download_records.json", candidates)
        offline_pdf_recovery = offline and not skip_library and not active_pdf_download
        pdf_text_cache = PdfTextCache() if active_pdf_download and not args.skip_pdf_extraction else None
        if local_pdf is not None:
            events.extend(local_pdf.extract(selection.selection, merged, candidates, args.max_pdf_pages))
            manifest["selected_pdf"] = {"number": local_pdf.number, "doi": local_pdf.doi, "sha256": local_pdf.sha256}
        elif active_pdf_download:
            verified = [rec for rec in candidates if rec.identity_status == "verified"]
            # download_pdfs validates serialized paths itself; preserve them until
            # that check so even undersized historical PDFs receive a rejection record.
            unverified = [rec for rec in candidates if rec.identity_status != "verified"]
            if unverified:
                link_existing_pdfs(unverified, pdf_dir)
            events.extend(download_pdfs(verified, pdf_dir, client=client, email=args.email,
                          text_cache=pdf_text_cache,
                          max_pdfs=args.max_pdfs or None, timeout=args.download_timeout,
                          max_urls_per_record=args.max_urls_per_record, max_pdf_bytes=args.max_pdf_mb * 1024 * 1024,
                          include_landing=args.discover_landing_pdfs and not args.skip_landing_discovery,
                          log_path=out_dir / "pdf_download_log.csv"))
        elif not offline_pdf_recovery:
            link_existing_pdfs(candidates, pdf_dir)
        if not skip_library:
            if offline_pdf_recovery:
                events.extend(enrich_from_pdfs(candidates, max_pages=args.max_pdf_pages, offline_pdf_dir=pdf_dir))
            else:
                events.extend(enrich_from_pdfs(candidates, max_pages=args.max_pdf_pages, text_cache=pdf_text_cache))
        for rec in candidates:
            build_evidence_cards(
                rec,
                topic,
                supplemental_dependencies=supplemental_dependencies.get(key_for(rec), []),
            )
        # Use all screened rows so human reviewers can rescue relevant rule false-negatives.
        # Rescued rows still need identity and evidence verification on a subsequent run.
        checks: list[dict] = []
        approved = (_apply_reviews(merged, topic, review, manifest["review_input"], checks)
                    if args.review_decisions else apply_review_decisions(merged, topic, None))
        for rec in merged:
            extract_evidence(rec, topic)
        manifest["review_templates"] = write_review_bundle(out_dir, merged, topic, approved, checks=checks)
        blocked = sum(r.review_status == "blocked_quantity" for r in merged)
        manifest["claim_checks"] = {
            "claims": len({r["claim_id"] for r in checks}), "links": len(checks),
            "flagged_claims": len({r["claim_id"] for r in checks if r["issues"]}),
            "withheld_records": blocked, "file": "review_claim_checks.csv",
            "sha256": _sha256_file(out_dir / "review_claim_checks.csv"),
        }
        if blocked:
            events.append(AuditEvent("claim_checks", "needs_review",
                                     f"{blocked} 篇的数值或归属需重核，详见 review_claim_checks.csv"))
        del checks
        manifest["reference_exports"] = {
            "records": len(approved), "source": "review_ready.json",
            "sha256": {name: _sha256_file(out_dir / name) for name in ("review_ready.json", *REFERENCE_FILES)},
        }
        library_groups = None
        if library:
            from .library_check import write_library_coverage

            library_groups = write_library_coverage(out_dir, manifest["input"], raw_records, merged, candidates,
                                                    keyword_hints=hints)
            basis = manifest["input"]["merge_basis"]
            if basis["sparse"] or basis["metadata"]:
                events.append(AuditEvent("library_import", "needs_review",
                              f'{basis["sparse"] + basis["metadata"]} 个合并组有原始记录缺少 DOI 和 PMID，见 library_records.csv'))
            if differing := manifest["input"]["differing_records"]:
                events.append(AuditEvent("library_import", "needs_review",
                              f"{differing} 条合并记录存在字段差异，见 library_field_changes.csv"))
        snapshot_ranges = SnapshotRanges()
        manifest["review_queue"] = write_review_queue(out_dir, merged, candidates, library_groups=library_groups,
                                                     check_selection=to_verify if selection is not None else None,
                                                     versions=versions, snapshot_ranges=snapshot_ranges)
        if selection is not None:
            manifest["selected_checks"] = selection.report(out_dir, to_verify, candidates)
        if isinstance(topic, KeywordTopic):
            from .keyword_gaps import keyword_reports

            manifest.update(keyword_reports(out_dir, topic, merged, candidates))
        if query_coverage is not None:
            manifest["query_coverage"] = query_coverage.write(out_dir, merged, candidates)
        if collection is not None:
            manifest["batch_changes"] = collection.report(out_dir, candidates)
        if previous_round is not None or source_baseline is not None:
            from .candidate_diff import write_page_changes
            key = "source_changes" if source_baseline is not None else "page_changes"
            manifest[key] = write_page_changes(out_dir, page, previous, merged, candidates, withheld)
            if source_baseline is not None:
                manifest[key]["previous_sources"] = source_baseline["sources"]
                manifest[key]["previous_open_extra"] = "europepmc_open_extra" in source_baseline
                if "crossref_publisher_extra" in source_baseline:
                    manifest[key]["previous_publisher_extra"] = True
        manifest["counts"] = {
            "by_source": source_counts, "raw": len(raw_records), "source_quarantined": quarantined,
            "deduplicated": len(merged),
            "retained": len(candidates), "identity_verified": sum(r.identity_status == "verified" for r in candidates),
            "identity_conflicts": sum(r.identity_status == "metadata_conflict" for r in candidates),
            "with_pdf": sum(bool(r.pdf_file) for r in candidates),
            "with_results": sum(bool(r.results_excerpt) for r in candidates), "review_ready": len(approved),
        }
        final_events = write_outputs(candidates, out_dir, all_screened_records=merged, events=events,
                                     keyword_only=isinstance(topic, KeywordTopic))
        events = final_events
        # These are the three inputs to offline coverage and screening audits.
        # Detect accidental changes even when the number of rows stays the same.
        manifest["record_files_sha256"] = {
            name: _sha256_file(out_dir / name)
            for name in ("raw_records.json", "all_screened_records.json", "literature_records.json")
        }
        failed_outputs = sum(e.stage == "output" and e.status == "failed" for e in events)
        warnings = any(e.status in {"failed", "truncated", "rejected", "needs_review"} for e in events)
        manifest["status"] = "failed" if failed_outputs else ("completed_with_warnings" if warnings else "completed")
        if failed_outputs:
            raise RuntimeError("有输出文件生成失败，见 events.jsonl")
        manifest["metadata_cache"] = store.stats()
        if selection is not None and selection.client is not None:
            stats = manifest["metadata_cache"]
            stats["not_sent"] = stats["network"] - selection.client.attempts
            stats["network"] = selection.client.attempts
        manifest["overview_file"] = write_overview(out_dir, topic.name, manifest, snapshot_ranges=snapshot_ranges)
    except (Exception, KeyboardInterrupt) as exc:
        manifest["status"] = "failed"
        manifest.setdefault("counts", {"raw_before_failure": len(raw_records), "by_source": source_counts})
        events.append(AuditEvent("pipeline", "failed", f"{type(exc).__name__}: {exc}"))
        raise
    finally:
        completed = datetime.now(timezone.utc)
        manifest["completed_at_utc"] = completed.isoformat()
        if "metadata_cache" not in manifest:
            manifest["metadata_cache"] = store.stats()
        manifest["duration_seconds"] = round((completed - started).total_seconds(), 3)
        write_run_audit(out_dir, events, manifest)
    summary = {**manifest["counts"], "status": manifest["status"], "out_dir": str(out_dir.resolve()),
               "overview_file": manifest["overview_file"]}
    if snapshot_scope is not None:
        summary["metadata_cache"] = manifest["metadata_cache"]
    if manifest["claim_checks"]["claims"]:
        summary["claim_checks"] = manifest["claim_checks"]
    if collection is not None:
        summary["batch_changes"] = manifest["batch_changes"]
    if source_baseline is not None:
        summary["source_changes"] = manifest["source_changes"]
    if local_terms:
        summary["local_spelling"] = manifest["local_spelling"]
    if isinstance(topic, KeywordTopic) and manifest.get("keyword_gaps"):
        summary["keyword_gaps"] = manifest["keyword_gaps"]
    if selection is not None:
        summary["selected_checks"] = manifest["selected_checks"]
    if library:
        summary["library_skipped"] = manifest["input"]["skipped"]
        if queue := manifest.get("review_queue"):
            summary["source_notice_records"] = queue.get("source_notice_records", 0)
        if checked := manifest["input"].get("keyword_hints"):
            summary["library_keyword_groups"] = checked["groups"]
    if len(manifest["review_templates"]) > 1:
        summary["review_templates"] = manifest["review_templates"]
    return summary


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    _validate_args(parser, args)
    try:
        summary = run(args)
    except (OSError, ValueError, RuntimeError) as exc:
        parser.exit(2, f"错误：{exc}\n")
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
