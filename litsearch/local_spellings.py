"""An explicit second screen of the same public records. No new query by default."""
from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass
from pathlib import Path
import unicodedata

from .core import keyword_hits, norm_title, record_fingerprint, screening_abstract
from .keyword_gaps import _forms
from .models import Record, SOURCE_QUARANTINE
from .outputs import _write_csv
from .quantities import normalize_search_text
from .topics import KeywordTopic, keyword_topic

MAX_ADDITIONS = 6


@dataclass(frozen=True)
class Option:
    term: str
    records: int
    titles: int
    example: str


def _forms_for(terms: tuple[str, ...]) -> dict[str, None]:
    """Construct phrases solely from the original queries, never copy paper text as a query."""
    normalized = dict.fromkeys(normalize_search_text(t) for t in terms)
    phrases = {}
    for key in normalized:
        for kind, phrase in _forms(key):
            if (kind != "spelling" or phrase in normalized or len(phrase) > 120
                    or "@" in phrase or phrase.startswith(("/", "~"))
                    or any(unicodedata.category(c)[0] == "C" for c in phrase)):
                continue
            phrases[phrase] = None
    return phrases


def expand(original: KeywordTopic, terms: tuple[str, ...]) -> KeywordTopic:
    if not isinstance(original, KeywordTopic) or not isinstance(terms, tuple) or not 0 < len(terms) <= MAX_ADDITIONS:
        raise ValueError("请先选择要在本机补筛的写法。")
    valid = _forms_for(original.products)
    if (not all(isinstance(t, str) and t in valid for t in terms) or len(set(terms)) != len(terms)):
        raise ValueError("补筛只能使用原词的其他写法，不能去掉限定词或添加其他检索词。")
    return keyword_topic([*original.products, *terms])


def options(original: KeywordTopic, applied: tuple[str, ...], screened: list[Record]) -> tuple[Option, ...]:
    remaining = [key for key in _forms_for(original.products) if key not in applied]
    if not remaining:
        return ()
    counts, titles, examples = Counter(), Counter(), {}
    for row in screened:
        if (row.relevance_status != "out_of_scope" or row.review_status != "pending" or row.source_notices
                or row.input_conflicts or SOURCE_QUARANTINE in row.processing_warnings
                or row.identity_status != "unverified"):
            continue
        title_hits = set(keyword_hits(remaining, row.title))
        for phrase in keyword_hits(remaining, row.title, screening_abstract(row)):
            counts[phrase] += 1
            titles[phrase] += int(phrase in title_hits)
            if phrase in title_hits or phrase not in examples:
                examples[phrase] = " ".join(norm_title(row.title).split())[:140]
    return tuple(Option(t, n, titles[t], examples[t]) for t, n in counts.most_common(12))


def differences(out: Path, original: KeywordTopic, added: tuple[str, ...],
                before: list[Record], after: list[Record]) -> dict:
    """Match record occurrences rather than subtracting totals or counting per-term hits."""
    pending = defaultdict(list)
    for i, r in enumerate(before, 1):
        pending[record_fingerprint(r)].append((i, r))
    changes = []
    hits = Counter()
    for i, r in enumerate(after, 1):
        identity = record_fingerprint(r)
        if pending[identity]:
            pending[identity].pop()
            continue
        terms = keyword_hits(added, r.title, screening_abstract(r))
        hits.update(terms)
        changes.append(("新增待复核", "", i, " | ".join(terms), r.title, r.doi, r.pmid, identity))
    gained = len(changes)
    for key, rows in pending.items():
        for i, r in rows:
            changes.append(("不再保留", i, "", "", r.title, r.doi, r.pmid, key))
    columns = ["变化", "原词初筛序号", "补筛序号", "补筛写法", "题名", "DOI", "PMID", "record_hash"]
    path = out / "spelling_changes.csv"
    _write_csv(path, (dict(zip(columns, row, strict=True)) for row in changes), columns)
    return {"scope": "local_spelling", "original_terms": list(original.products),
            "original_topic_hash": original.fingerprint, "added_terms": list(added),
            "before": len(before), "after": len(after), "gained": gained, "lost": len(changes) - gained,
            "gained_by_term": {t: hits[t] for t in added}, "file": path.name}
