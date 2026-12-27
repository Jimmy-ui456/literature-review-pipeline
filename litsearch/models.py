from __future__ import annotations

from dataclasses import asdict, dataclass, field, fields
from types import MappingProxyType
from typing import Any

from .source_notices import checked_link


SOURCE_QUARANTINE = "来源返回了未请求的记录或同一标识符的冲突内容，仅供排查"
OUTSIDE_SNAPSHOT_SCOPE = "所选批次不含该查询，身份待核实"
IDENTIFIER_CONFLICT = "同标识符元数据冲突，保留隔离待核实"
MERGED_CITATION_CONFLICT = "合并前的书目定位信息不一致，请核对原始题录"
MERGED_AUTHOR_CONFLICT = "合并前的首位作者不同，请核对原始署名顺序"


@dataclass(slots=True)
class BibliographyRow:
    """One file position for round-trip checks. No abstract, URL or review state."""

    position: int
    title: str
    doi: str
    pmid: str
    authors: list[str]
    year: str
    journal: str
    volume: str
    issue: str
    pages: str
    publication_types: list[str]
    publisher: str
    article_number: str
    standard_numbers: list[str]
    pmcid: str = ""
    notice_labels: tuple[str, ...] = ()


@dataclass
class Record:
    """One bibliographic work after source-specific fields are normalized."""

    title: str
    doi: str = ""
    year: str = ""
    journal: str = ""
    volume: str = ""
    issue: str = ""
    pages: str = ""
    authors: list[str] = field(default_factory=list)
    abstract: str = ""
    url: str = ""
    source_ids: list[str] = field(default_factory=list)
    pdf_urls: list[str] = field(default_factory=list)
    pmid: str = ""
    pmcid: str = ""
    relevance_score: int = 0
    category: str = ""
    product: str = ""
    final_yield: str = ""
    corresponding_author: str = ""
    pdf_file: str = ""
    results_excerpt: str = ""
    method_result_cn: str = ""
    reliability_cn: str = ""
    library_tier: str = ""
    screening_reasons: list[str] = field(default_factory=list)
    results_pages: list[int] = field(default_factory=list)
    duplicate_keys: list[str] = field(default_factory=list)
    processing_warnings: list[str] = field(default_factory=list)
    identity_status: str = "unverified"
    identity_checks: list[dict[str, Any]] = field(default_factory=list)
    verified_abstract: str = ""
    topic_id: str = ""
    topic_hash: str = ""
    relevance_status: str = "unscreened"
    pdf_identity_status: str = "unverified"
    pdf_sha256: str = ""
    evidence: list[dict[str, Any]] = field(default_factory=list)
    review_status: str = "pending"
    review_notes: str = ""
    publication_types: list[str] = field(default_factory=list)
    publisher: str = ""
    article_number: str = ""
    standard_numbers: list[str] = field(default_factory=list)
    source_notices: list[dict[str, str]] = field(default_factory=list)

    @classmethod
    def from_dict(cls, item: dict[str, Any]) -> "Record":
        """Load old and new JSON rows while rejecting malformed field types."""

        allowed = _RECORD_TYPES if cls is Record else {f.name for f in fields(cls)}
        values = {key: value for key, value in item.items() if key in allowed}
        if not isinstance(values.get("title"), str) or not values["title"].strip():
            raise ValueError("record.title must be a nonempty string")
        # Subclasses can supply their own fields and default factories.
        sample = None if cls is Record else cls(title="sample")
        for key, value in values.items():
            expected = _RECORD_TYPES[key] if sample is None else type(getattr(sample, key))
            if type(value) is not expected:
                raise ValueError(f"record.{key} must be {expected.__name__}")
            if isinstance(value, list):
                if expected is list and not value:
                    continue
                element_type = int if key == "results_pages" else (
                    dict if key in {"identity_checks", "evidence", "source_notices"} else str
                )
                if any(type(element) is not element_type for element in value):
                    raise ValueError(f"record.{key} contains invalid elements")
                if key == "results_pages" and any(page < 1 for page in value):
                    raise ValueError("results_pages must contain positive page numbers")
                if key == "source_notices" and any(not checked_link(link) for link in value):
                    raise ValueError("Invalid source notice")
        return cls(**values)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @property
    def input_conflicts(self) -> list[str]:
        return [w for w in (IDENTIFIER_CONFLICT, MERGED_CITATION_CONFLICT, MERGED_AUTHOR_CONFLICT)
                if w in self.processing_warnings]

    def clear_derived_fields(self) -> None:
        """Drop values produced by an older pipeline run, keeping source metadata."""

        self.relevance_score = 0
        self.category = ""
        self.product = ""
        self.final_yield = ""
        self.corresponding_author = ""
        self.results_excerpt = ""
        self.method_result_cn = ""
        self.reliability_cn = ""
        self.library_tier = ""
        self.screening_reasons = []
        self.results_pages = []
        self.duplicate_keys = []
        # Preserve only fixed input restrictions. Re-importing a merged
        # candidate cannot recover the original, contradictory observations.
        quarantine = [SOURCE_QUARANTINE] if SOURCE_QUARANTINE in self.processing_warnings else []
        self.processing_warnings = quarantine + self.input_conflicts
        self.clear_trust_fields()

    def invalidate_evidence(self) -> None:
        """Rebuild from the current sources before reapplying an inclusion."""
        self.evidence = []
        if self.review_status == "approved":
            self.review_status, self.review_notes = "pending", ""

    def clear_trust_fields(self) -> None:
        """Imported JSON is not an authority; re-establish these fields on every run."""
        self.identity_status = "unverified"
        self.identity_checks = []
        self.verified_abstract = ""
        self.topic_id = ""
        self.topic_hash = ""
        self.relevance_status = "unscreened"
        self.pdf_identity_status = "unverified"
        self.pdf_sha256 = ""
        self.evidence = []
        self.review_status = "pending"
        self.review_notes = ""


def _record_types():
    """Share field types only. Each record still owns its default lists and review state."""
    sample = Record(title="sample")
    return MappingProxyType({f.name: type(getattr(sample, f.name)) for f in fields(Record)})


_RECORD_TYPES = _record_types()


@dataclass(frozen=True)
class AuditEvent:
    stage: str
    status: str
    message: str
    source: str = ""
    record_key: str = ""
    url: str = ""

    def to_dict(self) -> dict[str, str]:
        from .net import redact_url
        values = asdict(self)
        if values["url"].startswith(("http://", "https://")):
            values["url"] = redact_url(values["url"])
        return values
