"""Read a completed run without promoting saved candidates or writing to the run."""
from __future__ import annotations

import hashlib
import json
import re
from collections import Counter
from dataclasses import dataclass, field, replace
from pathlib import Path

from .article_ids import valid_pmid
from .batch_notices import _identifiers as _checked_ids
from .batch_notices import _outgoing
from .core import has_retraction_label, key_for, norm_doi, record_fingerprint, screening_abstract
from .evidence import (EVIDENCE_EXTRACTOR_VERSION, _reference_fields, apply_review_decisions,
                       bound_review_reference, text_hash)
from .jsonio import MAX_INPUT_JSON_BYTES, loads, read_bounded
from .models import SOURCE_QUARANTINE, Record
from .outputs import recheck_screen_copy
from .reading_groups import _RowSignatures, _signed_rows
from .review_queue import _step
from .topics import Topic, _parse_topic

REVIEW_HOLDS = frozenset({"retracted", "retraction_label", "publication_update", "metadata_conflict",
                          "ambiguous", "updates_unknown", "document_type", "recheck_claim", "recheck_quantity"})
MAX_SYNTHESIS_JSON_BYTES = 16 * 1024 * 1024


def digest(value: object) -> str:
    return text_hash(json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False))


def read_json(path: Path, limit: int = MAX_SYNTHESIS_JSON_BYTES):
    return loads(read_bounded(path, limit, f"{path.name} 超出读取上限，请拆分后重试"))


@dataclass
class Claim:
    uid: str
    paper: dict
    data: dict
    runs: list[int]
    caution: str = ""

    @property
    def key(self) -> str:
        return self.paper["record_key"]

    @property
    def pdf(self) -> bool:
        for card in self.data["evidence"]:
            if card["source_kind"] == "pdf_results":
                return True
        return False

    @property
    def locations(self) -> list[str]:
        parts = []
        for card in self.data["evidence"]:
            if card["source_kind"] == "pdf_results":
                numbers = card["pages"]
                pages = str(numbers[0]) if len(numbers) == 1 else "、".join(map(str, numbers))
                place = f"PDF 第 {pages} 页" if pages else "PDF 页码待核对"
            else:
                place = "已核验摘要"
            parts.append(f'{place} · 字符 {card["start"]}–{card["end"]}')
        return parts

    @property
    def location(self) -> str:
        # The editor uses this separator only when every visible quote has a location.
        # Locations contain fixed labels and numeric offsets, never quotation text.
        return " / ".join(self.locations)

    @property
    def text(self) -> str:
        return " ".join(self.data["text"].split())


@dataclass
class Lead:
    """A pointer into the original review queue. It cannot be used as a claim."""
    run: int
    number: int
    candidate: int | None
    title: str
    abstract: str
    doi: str
    pmid: str
    step: str
    background: bool
    caution: str = ""
    copy_key: tuple[bytes, str] | None = field(default=None, repr=False)


@dataclass
class Catalog:
    claims: dict[str, Claim] = field(default_factory=dict)
    runs: list[dict] = field(default_factory=list)
    # Display only. The runs above are part of the saved draft's version.
    partial_runs: set[int] = field(default_factory=set, init=False)
    topics: list[Topic] = field(default_factory=list)
    leads: list[Lead] = field(default_factory=list)


@dataclass(frozen=True, slots=True)
class _SingleIdReview:
    run: int
    key: str
    signature: str
    quantity_hold: bool


def _review_signature(row: Record) -> str:
    """Require four complete, exact fields. Never substitute an unverified abstract."""
    if row.identity_status != "verified" or not row.verified_abstract.strip():
        return ""
    reference = _reference_fields(row)
    title, year, authors = reference["title"], reference["year"], reference["authors"]
    if not isinstance(authors, list) or not authors:
        return ""
    if any(not isinstance(s, str) or not s.strip() for s in (title, year, *authors)):
        return ""
    return digest([title, year, authors, text_hash(row.verified_abstract)])


@dataclass
class _SourceChecks:
    """Index holds across runs without retaining full records or changing their identifiers."""

    blocked: set[str] = field(default_factory=set)
    signatures: _RowSignatures = field(default_factory=_RowSignatures)
    # (topic, retained file, full screen) -> lead range and retained count, in one catalog only.
    pending_screens: dict[tuple[str, str, str], tuple[int, int, int]] = field(default_factory=dict, init=False)
    aliases: dict[str, str] = field(default_factory=dict)
    separate_reviews: list[_SingleIdReview] = field(default_factory=list)
    quantity_runs: dict[str, set[int]] = field(default_factory=dict)

    def observe(self, row: Record, step: str, *, run: int | None = None) -> None:
        # Replay only forward links, including notices from runs with no decisions.
        # Incoming links and synthetic batch warnings must never relay a hold.
        for link in _outgoing(row, use_checks=True):
            if not link.target or link.target == link.sender:
                continue
            if link.provider == "crossref":
                self.blocked.add("doi:" + link.target)
            elif valid_pmid(link.target):
                self.blocked.add("pmid:" + link.target)
                if link.related_doi:
                    self.blocked.add("doi:" + link.related_doi)

        hold = (row.source_notices or row.input_conflicts or row.review_status.startswith("blocked_")
                or step in {"excluded", "retracted", "retraction_label", "publication_update",
                            "metadata_conflict", "updates_unknown", "document_type"}
                or any(c.get("status") == "conflict" or c.get("retracted_flag") is True
                       or (c.get("source") == "crossref_updates" and c.get("notice_count"))
                       or (c.get("status") == "matched" and c.get("publication_links"))
                       for c in row.identity_checks))
        if not hold and row.identity_status != "verified":
            return
        ids = {f"{kind}:{value}" for kind, value in _checked_ids(row, use_checks=True)}
        if run is not None and row.review_status == "blocked_quantity":
            for key in ids:
                self.quantity_runs.setdefault(key, set()).add(run)
        if (run is not None and len(ids) == 1 and bool(row.doi) != bool(row.pmid)
                and row.review_status in {"approved", "blocked_quantity"}):
            if signature := _review_signature(row):
                self.separate_reviews.append(_SingleIdReview(
                    run, next(iter(ids)), signature, row.review_status == "blocked_quantity"))
        if hold or len(ids) > 2:
            self.blocked.update(ids)
        elif len(ids) == 2:
            # Only a verified, unambiguous pair can connect a DOI-only review to
            # a PMID-only warning. A second partner makes all three unsafe.
            left, right = ids
            for key, other in ((left, right), (right, left)):
                previous = self.aliases.setdefault(key, other)
                if previous != other:
                    self.blocked.update((key, other, previous))

    def expand(self, ids: set[str]) -> set[str]:
        return ids | {self.aliases[key] for key in ids if key in self.aliases}

    def possible_quantity_copies(self) -> dict[str, set[int]]:
        """Map a possible copy to the runs with the original warning. Never create an alias."""
        # A later run can establish either a common identity or two distinct
        # identities. Let verified links take precedence over text similarity.
        held_in: dict[tuple[str, str], set[int]] = {}
        for row in self.separate_reviews:
            if row.quantity_hold and row.key not in self.aliases:
                other = "pmid" if row.key.startswith("doi:") else "doi"
                held_in.setdefault((row.signature, other), set()).add(row.run)
        suspects: dict[str, set[int]] = {}
        if not held_in:
            return suspects
        for row in self.separate_reviews:
            if row.quantity_hold or row.key in self.aliases:
                continue
            runs = held_in.get((row.signature, row.key.partition(":")[0]))
            if runs and (row.run not in runs or len(runs) > 1):
                suspects.setdefault(row.key, set()).update(runs - {row.run})
        return suspects


def _decision(item: dict) -> dict:
    return {**{key: item[key] for key in ("reviewer", "reason", "role", "claims",
                                          "reference_sha256", "record_key", "record_hash")},
            "decision": "include"}


def _check_approvals(rows: list[Record], items: list[dict], topic: Topic, *, batch: int) -> None:
    """Replay the *same* review checks against the checksummed screened snapshot.

    This is a consistency check, not authentication of a reviewer or a fresh
    verification against live registries. Never return the mutable records.
    """
    actual = {(key_for(r), record_fingerprint(r)): r for r in rows if r.review_status == "approved"}
    if len(actual) != len(items) or sum(r.review_status == "approved" for r in rows) != len(items):
        raise ValueError("筛选记录中的通过条目与审核清单不一致")
    if not items:
        return
    for i, item in enumerate(items, 1):
        if not bound_review_reference(item, topic.fingerprint):
            raise ValueError(f"第 {i} 条的课题、文献或证据绑定已失效")
        record = actual.get((item["record_key"], item["record_hash"]))
        if (record is None or record.topic_hash != topic.fingerprint
                or SOURCE_QUARANTINE in record.processing_warnings
                or record.review_notes != f"{item['reviewer']}: {item['reason']}"):
            raise ValueError(f"第 {i} 条人工决定与筛选快照不符")
        if any(card["extractor_version"] != EVIDENCE_EXTRACTOR_VERSION
               for claim in item["claims"] for card in claim["evidence"]):
            raise ValueError("证据提取版本有变化，请用当前版本重新核对")
    payload = {"schema_version": 1, "topic_hash": topic.fingerprint, "decisions": [_decision(i) for i in items]}
    checked = apply_review_decisions(rows, topic, payload=payload)
    if len(checked) != len(items):
        # Replay updates the in-memory records. Locate only papers that were
        # approved in this file and now fail the numerical check.
        held = [i for i, item in enumerate(items, 1)
                if actual[item["record_key"], item["record_hash"]].review_status == "blocked_quantity"]
        if held:
            positions = "、".join(map(str, held[:5]))
            raise ValueError(f"第 {batch} 批有 {len(held)} 篇已审论文的数值或归属需复核。"
                             f"请先看 review_ready.json 第 {positions} 篇，对照原文核实人工决定。"
                             "重新运行该批审核，在新目录的 review_claim_checks.csv 查看逐条结果。")
        raise ValueError("已审论点、引用材料或证据原句与筛选快照不一致，请重新核对")
    for original, rebuilt in zip(items, checked):
        # Earlier exports omitted generated IDs and numeric checks. Only fill
        # absent fields *after* rechecking the original claims and quotations.
        for prior, current in zip(original["claims"], rebuilt["claims"]):
            for name in ("claim_id", "quantity_check"):
                if name in current and name not in prior:
                    prior[name] = current[name]
        if digest(rebuilt) != digest(original):
            raise ValueError("已审论点、引用材料或证据原句与筛选快照不一致，请重新核对")


def _copy_key(row: Record, signature: bytes | None) -> tuple[bytes, str] | None:
    """Only unverified, unflagged candidate copies may share a lookup in the optional index."""
    if (row.identity_status != "unverified" or row.review_status != "pending"
            or row.source_notices or row.processing_warnings
            or not (row.doi or row.pmid) or (row.doi and not norm_doi(row.doi))
            or (row.pmid and not valid_pmid(row.pmid))):
        return None
    # Check the same registry fields even when a draft needs no reading index.
    reference = _reference_fields(row)
    if signature is None:
        return None
    # A canonical match must not hide a third input's conflicting original fields.
    original = {k: getattr(row, k) for k in reference if hasattr(row, k)}
    return signature, digest([reference, original, row.abstract, row.verified_abstract, row.pmcid])


def _pending_key(manifest: dict) -> tuple[str, str, str] | None:
    hashes = manifest.get("record_files_sha256")
    if isinstance(hashes, dict):
        retained = hashes.get("literature_records.json")
        screened = hashes.get("all_screened_records.json")
        if isinstance(retained, str) and isinstance(screened, str):
            return manifest["topic_hash"], retained, screened
    return None


def _copy_pending_leads(folder: Path, manifest: dict, catalog: Catalog, checks: _SourceChecks,
                        key: tuple[str, str, str], n: int) -> bool:
    """Use previously verified positions, never another run's approvals or metadata."""
    if key not in checks.pending_screens:
        return False
    start, stop, kept = checks.pending_screens[key]
    _, retained, screened = key
    recheck_screen_copy(folder, manifest, retained, kept, retained=True)
    recheck_screen_copy(folder, manifest, screened, stop - start, retained=False)
    # Each batch needs its own pointers. Cautions are added after reading all runs.
    catalog.leads.extend(replace(catalog.leads[i], run=n) for i in range(start, stop))
    return True


def _read_run(folder: Path, n: int, catalog: Catalog, checks: _SourceChecks, *,
              multiple: bool, reading_details: bool) -> list[dict]:
    manifest = read_json(folder / "run_manifest.json")
    topic = _parse_topic(read_json(folder / "topic_snapshot.json"))
    if (not isinstance(manifest, dict) or manifest.get("schema_version") != 3
            or manifest.get("status") not in ("completed", "completed_with_warnings")
            or manifest.get("topic_hash") != topic.fingerprint
            or digest(manifest.get("topic")) != digest(topic.to_dict())):
        raise ValueError("只接受正常完成且课题一致的主管线结果目录")
    counts, exports = manifest.get("counts"), manifest.get("reference_exports")
    source = "review_ready.json"
    if (not isinstance(counts, dict) or type(counts.get("review_ready")) is not int
            or not isinstance(exports, dict) or type(exports.get("records")) is not int
            or exports.get("source") != source or exports["records"] != counts["review_ready"]
            or not isinstance(exports.get("sha256"), dict)):
        raise ValueError("运行清单缺少审核计数或校验值")
    raw = read_bounded(folder / source, MAX_INPUT_JSON_BYTES, "审核清单超出 200 MiB 上限")
    checksum = hashlib.sha256(raw).hexdigest()
    if checksum != exports["sha256"].get(source):
        raise ValueError("review_ready.json 与运行时校验值不一致")
    items = loads(raw)
    del raw
    if not isinstance(items, list) or len(items) != exports["records"]:
        raise ValueError("审核清单格式或数量有误")
    review = manifest.get("review_input")
    if items and (not isinstance(review, dict) or type(review.get("decisions")) is not int
                  or review["decisions"] < len(items)
                  or not re.fullmatch(r"[a-f0-9]{64}", str(review.get("canonical_json_sha256")))):
        raise ValueError("运行清单缺少人工审阅记录")
    # Check exact membership of the retained list, not just its DOI values.
    # Capture next steps before replay resets the in-memory review status.
    rows = []
    reuse = checks.signatures if multiple else None
    start = len(catalog.leads)
    key = _pending_key(manifest) if multiple and not items else None
    copied = key is not None and _copy_pending_leads(folder, manifest, catalog, checks, key, n)
    screen = () if copied else _signed_rows(folder, manifest, reuse=reuse)
    no_cards = Counter()
    for number, candidate, row, signature in screen:
        # These pending rows can only add to the shared blocked set. A verified
        # identity or a review can introduce aliases or batch-specific holds.
        verified = row.identity_status == "verified"
        if verified or row.review_status != "pending":
            key = None
        cards = no_cards
        if verified:
            cards = Counter(c.get("source_kind") for c in row.evidence if c.get("eligible") is True)
        step = _step(row, candidate is not None, cards)
        if row.relevance_score <= 0 and has_retraction_label(row):
            step = "retraction_label"
        checks.observe(row, step, run=n if multiple else None)
        if step != "approved":
            if row.review_status == "approved":
                raise ValueError("审核记录仍有身份、候选资格或通知问题")
            title, abstract = (row.title, screening_abstract(row)) if reading_details else ("", "")
            lead = Lead(n, number, candidate, title, abstract, norm_doi(row.doi), row.pmid, step,
                        row.relevance_status == "background_review")
            if multiple and step == "verify" and candidate is not None:
                lead.copy_key = _copy_key(row, signature if reading_details else None)
            catalog.leads.append(lead)
        if items or row.review_status == "approved":
            rows.append(row)
    _check_approvals(rows, items, topic, batch=n)
    if (key is not None and not copied and len(checks.pending_screens) < 128
            and len(catalog.leads) - start == counts["deduplicated"] > 0):
        checks.pending_screens[key] = (start, len(catalog.leads), counts["retained"])
    info = {"topic": topic.name, "topic_hash": topic.fingerprint, "status": manifest["status"],
            "approved": len(items), "review_sha256": checksum,
            "screened_sha256": manifest["record_files_sha256"]["all_screened_records.json"],
            "retained_sha256": manifest["record_files_sha256"]["literature_records.json"]}
    catalog.runs.append(info)
    source_info = manifest.get("input")
    if isinstance(source_info, dict) and source_info.get("status") == "partial":
        catalog.partial_runs.add(n)
    catalog.topics.append(topic)
    return items


def _identifiers(doi: str, pmid: str) -> set[str]:
    return {p + v for p, v in (("doi:", norm_doi(doi)), ("pmid:", pmid)) if v}


def load_catalog(folders: list[Path], *, reading_details: bool = True) -> Catalog:
    """Replay every review. Draft checks only need lead identifiers, locations and holds."""
    catalog = Catalog()
    checks = _SourceChecks()
    if len(set(p.resolve() for p in folders)) != len(folders):
        raise ValueError("同一结果目录请只选一次")
    for n, folder in enumerate(folders, 1):
        try:
            items = _read_run(folder, n, catalog, checks, multiple=len(folders) > 1, reading_details=reading_details)
        except ValueError as exc:
            # Numerical replay already identifies the batch and individual papers.
            if len(folders) == 1 or str(exc).startswith(f"第 {n} 批"):
                raise
            raise ValueError(f"第 {n} 批未通过校验。{exc}") from exc
        except (TypeError, AttributeError, KeyError, IndexError) as exc:
            raise ValueError(f"第 {n} 组审核数据格式异常，请回查原始结果") from exc
        for paper in items:
            for data in paper["claims"]:
                # A position in the claims array is not an identity. Reordering
                # or adding other claims must not silently rebind a sentence.
                uid = data.get("claim_id")
                if not isinstance(uid, str) or not re.fullmatch("[a-f0-9]{24}", uid):
                    raise ValueError("已审论点编号格式有误")
                if uid in catalog.claims:
                    prior = catalog.claims[uid]
                    if (prior.paper["role"] != paper["role"] or prior.key != paper["record_key"]
                            or digest(prior.data) != digest(data)):
                        prior.caution = "多轮审核的同一论点用途或证据不一致"
                    if n not in prior.runs:
                        prior.runs.append(n)
                else:
                    catalog.claims[uid] = Claim(uid, paper, data, [n])
    # Build the version index after all batches, since a later batch can
    # establish that two otherwise disjoint identifiers refer to one paper.
    versions: dict[str, set[str]] = {}
    for claim in catalog.claims.values():
        for key in checks.expand(_identifiers(claim.paper["doi"], claim.paper["pmid"])):
            versions.setdefault(key, set()).add(claim.paper["reference_sha256"])

    possible_copies = checks.possible_quantity_copies()

    def quantity_hint(runs: set[int]) -> str:
        labels = "、".join(map(str, sorted(runs)))
        return f"请查看第 {labels} 批的 review_claim_checks.csv，核对数值和归属"

    def caution(doi: str, pmid: str) -> str:
        ids = checks.expand(_identifiers(doi, pmid))
        if ids & checks.blocked:
            runs = {n for key in ids for n in checks.quantity_runs.get(key, ())}
            if runs:
                return "同一篇论文有数值疑点。" + quantity_hint(runs) + "，并检查其他排除、冲突或更新通知"
            return "同一编号另有排除、冲突或更新通知，需核对"
        if any(len(versions.get(i, ())) > 1 for i in ids):
            return "同一编号存在不同书目版本，需核对"
        suspect_runs = {n for key in ids for n in possible_copies.get(key, ())}
        if suspect_runs:
            return "与另一批数值存疑的论文可能是同一篇，请核对编号和原文。" + quantity_hint(suspect_runs)
        return ""

    for claim in catalog.claims.values():
        claim.caution = caution(claim.paper["doi"], claim.paper["pmid"]) or claim.caution
    for lead in catalog.leads:
        # The queue retains the original action, but a card from a different
        # run must not appear ready to read when its source is now on hold.
        if lead.step not in REVIEW_HOLDS and lead.step != "excluded":
            lead.caution = caution(lead.doi, lead.pmid)
    return catalog
