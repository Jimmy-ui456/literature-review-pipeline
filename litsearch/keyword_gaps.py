"""Flag ambiguous matches and near misses without changing a keyword run."""
from __future__ import annotations

import re
from collections import Counter, defaultdict
from pathlib import Path

from .core import _keyword_pattern, keyword_field, keyword_hits, norm_title, record_fingerprint, screening_abstract
from .quantities import normalize_search_text
from .models import SOURCE_QUARANTINE, Record
from .outputs import _write_csv
from .topics import KeywordTopic

# These pairs generate hypotheses only. A suggestion needs a separate, observed
# title or abstract match in the user's own discarded records.
_PAIRS = (
    ("fiber", "fibre"), ("color", "colour"), ("behavior", "behaviour"),
    ("center", "centre"), ("modeling", "modelling"), ("polarization", "polarisation"),
    ("analyzer", "analyser"), ("aluminum", "aluminium"), ("aging", "ageing"),
    ("alpha", "α"), ("beta", "β"), ("gamma", "γ"), ("delta", "δ"),
    ("theta", "θ"), ("lambda", "λ"), ("sigma", "σ"), ("omega", "ω"),
)
_ALTERNATE = {a: b for pair in _PAIRS for a, b in (pair, pair[::-1])}
_WORD = re.compile(r"(?<!\w)[a-zα-ω]+(?!\w)")
_PREFIX = re.compile(
    r"^(d|l|alpha|beta|gamma|delta|[α-δ])(?:\s*[‐‑‒–—−\u00ad-]\s*|\s+|(?=[\u3400-\u9fff])|(?<=[α-δ]))(.+)$"
)
_QUALIFIED = re.compile(
    r"(?<![a-z0-9])(?:dl|ld|d|l|r|s|rac|cis|trans|[α-ω]|alpha|beta|gamma|delta|epsilon|zeta|eta|"
    r"theta|iota|kappa|lambda|mu|nu|xi|omicron|pi|rho|sigma|tau|upsilon|phi|chi|psi|omega)"
    r"(?:\s*[\[\]()/±+−-]){0,6}\s*$"
)
_LABELS = {"spelling": "写法不同", "broader": "缺少限定词"}
_COLUMNS = ["分组", "原检索词", "观察到的写法", "位置", "题名", "DOI", "PMID", "核对提示", "record_hash"]
_PREFIX_EDGE = re.compile(r"[\w)\]}][‐‑‒–—−-]$")
_Fields = tuple[tuple[str, str, list[str]], ...]


class KeywordCounts:
    """Count actual retained records, independent of the order of the user's terms."""

    def __init__(self, topic: KeywordTopic):
        self.terms = topic.products
        self.titles = Counter()
        self.abstracts = Counter()
        self.shared = Counter()
        self.only = Counter()
        self.unique_rows = []
        self.broader = broader_terms(self.terms)
        self.scope_rows = []
        self.multiple = self.unmatched = self.no_abstract = 0

    def observe(self, record: Record, fields: _Fields) -> None:
        (_, _, title), (_, text, abstract) = fields
        self.titles.update(title)
        self.abstracts.update(abstract)
        self.no_abstract += not text.strip()
        hits = set(title).union(abstract)
        if self.broader and hits and hits.issubset(self.broader):
            terms = [term for term in self.terms if term in hits]
            specific = dict.fromkeys(t for term in terms for t in self.broader[term])
            bare = any(_unqualified(value, match.start()) for _, value, matches in fields
                       for term in matches for match in _keyword_pattern(term).finditer(value))
            self.scope_rows.append({
                "命中情况": "见未带限定词的写法" if bare else "可能带其他前缀",
                "命中位置": "、".join(label for label, _, matches in fields if matches),
                "仅命中的宽泛词": " | ".join(terms), "需核对的限定名称": " | ".join(specific),
                "题名": record.title, "DOI": record.doi, "PMID": record.pmid,
                "record_hash": record_fingerprint(record),
            })
        if len(hits) == 1:
            term, = hits
            self.only[term] += 1
            if len(self.terms) > 1:
                self.unique_rows.append((term, record))
        elif hits:
            self.multiple += 1
            self.shared.update(hits)
        else:
            # Reviewer-rescued rows and changed authoritative abstracts are
            # still candidates. Never assign them an obsolete keyword.
            self.unmatched += 1

    def write(self, out: Path) -> dict:
        totals = [{"term": t, "matched": self.only[t] + self.shared[t], "only": self.only[t],
                   "shared": self.shared[t], "title": self.titles[t], "abstract": self.abstracts[t]}
                  for t in self.terms]
        path = out / "keyword_counts.csv"
        columns = {"term": "检索词", "matched": "命中候选", "only": "只命中此词", "shared": "也命中其他词",
                   "title": "题名命中", "abstract": "摘要命中"}
        _write_csv(path, ({columns[k]: v for k, v in row.items()} for row in totals), list(columns.values()))
        result = {"file": path.name, "by_term": totals, "single": self.only.total(), "multiple": self.multiple,
                  "unmatched": self.unmatched, "without_abstract": self.no_abstract}
        if self.broader:
            result["broader_only"] = len(self.scope_rows)
            if self.scope_rows:
                _write_csv(out / "keyword_scope.csv", self.scope_rows, list(self.scope_rows[0]))
        if self.unique_rows:
            path = out / "keyword_unique.csv"
            columns = ["只命中此词", "题名", "DOI", "PMID", "record_hash"]
            _write_csv(path, ({"只命中此词": t, "题名": r.title, "DOI": r.doi, "PMID": r.pmid,
                               "record_hash": record_fingerprint(r)} for t, r in self.unique_rows), columns)
            result["unique_file"] = path.name
        return result


def _prefix_example(fields: _Fields) -> tuple[str, str, str] | None:
    """One short example only when every visible match follows an attached prefix."""
    example = None
    for label, text, matches in fields:
        for term in matches:
            for match in _keyword_pattern(term).finditer(text):
                start, end = match.span()
                if not _PREFIX_EDGE.fullmatch(text[max(0, start - 2):start]):
                    return None
                if example is None:
                    snippet = " ".join(text[max(0, start - 32):end + 12].split())
                    example = label, term, snippet[:180]
    return example


def write_keyword_contexts(out: Path, topic: KeywordTopic, candidates: list[Record],
                           *, counts: KeywordCounts | None = None) -> dict:
    """Flag linked names, including possible derivatives. Never infer equivalence."""
    rows = []
    for record in candidates:
        title, title_hits = keyword_field(topic.products, record.title)
        abstract, abstract_hits = keyword_field(topic.products, screening_abstract(record))
        label = "核验摘要" if record.identity_status == "verified" else "摘要"
        fields = (("题名", title, title_hits), (label, abstract, abstract_hits))
        if counts is not None:
            counts.observe(record, fields)
        if example := _prefix_example(fields):
            label, term, snippet = example
            rows.append({"位置": label, "检索词": term, "命中片段": snippet, "题名": record.title,
                         "DOI": record.doi, "PMID": record.pmid,
                         "核对提示": "所有命中的词前都连着其他字符，请核对完整名称和实际研究对象。",
                         "record_hash": record_fingerprint(record)})
    if not rows:
        return {"records": 0}
    path = out / "keyword_contexts.csv"
    _write_csv(path, rows, list(rows[0]))
    return {"file": path.name, "records": len(rows)}


def _qualified_parts(term: str) -> tuple[str, str] | None:
    # Allow a missing separator at a script change, never split arbitrary
    # Latin words such as "diamond" into a D prefix and a putative name.
    prefix = _PREFIX.match(term)
    if prefix and re.match(r"(?:[a-z]{4}|[\u3400-\u9fff]{2})", prefix[2]):
        return prefix[1], prefix[2]
    return None


def broader_terms(terms: tuple[str, ...]) -> dict[str, list[str]]:
    """Only compare names explicitly supplied both with and without a qualifier."""
    qualified = defaultdict(list)
    for term in terms:
        if pair := _qualified_parts(normalize_search_text(term)):
            qualified[pair[1]].append(term)
    return {term: qualified[body] for term in terms if (body := normalize_search_text(term)) in qualified}


def _forms(term: str):
    """Suggest spelling, noun endings and typography of a known qualifier."""
    # Adjacent Han characters do not create a word boundary for _WORD.
    if parts := _qualified_parts(term):
        prefix, body = parts
        prefixes = (prefix, _ALTERNATE[prefix]) if prefix in _ALTERNATE else (prefix,)
        for token in prefixes:
            for separator in ("-", "", "‒", "−", "\u00ad"):
                yield "spelling", token + separator + body
        yield "broader", body
    matches = list(_WORD.finditer(term))
    if not matches:
        return
    last = matches[-1]
    word = last[0]
    variants = {term}
    if last.end() == len(term) and len(word) >= 4:
        head = term[:last.start()]
        if word.endswith("ies") and len(word) > 5:
            variants.add(head + word[:-3] + "y")
        elif word.endswith(("ches", "shes", "xes", "zes", "sses")):
            variants.add(term[:-2])
        elif word.endswith("s") and not word.endswith(("ss", "is", "us", "ics")):
            variants.add(term[:-1])
        elif word.endswith("y") and word[-2] not in "aeiou":
            variants.add(term[:-1] + "ies")
        elif not word.endswith(("s", "ing", "ed")):
            variants.add(term + ("es" if word.endswith(("ch", "sh", "x", "z")) else "s"))
    for variant in sorted(variants):
        if variant != term:
            yield "spelling", variant
        for match in _WORD.finditer(variant):
            token = match[0]
            singular = token.removesuffix("s")
            if token in _ALTERNATE:
                replacement = _ALTERNATE[token]
            elif singular in _ALTERNATE and len(singular) > 1 and len(_ALTERNATE[singular]) > 1:
                replacement = _ALTERNATE[singular] + "s"
            else:
                continue
            yield "spelling", variant[:match.start()] + replacement + variant[match.end():]


def _unqualified(text: str, start: int) -> bool:
    before = text[max(0, start - 96):start].casefold().rstrip()
    return not before.endswith(tuple("‐‑‒–—-−/\u00ad")) and not _QUALIFIED.search(before)


def trial_cautions(topic: KeywordTopic, matches: tuple[str, ...], record: Record) -> tuple[str, ...]:
    """Do not describe a broader literal hit as a confirmed equivalent name."""
    flags = set()
    if record.relevance_status == "document_type_check":
        flags.add("document_type_check")
    broad = {pair[1] for term in topic.products
             if (pair := _qualified_parts(normalize_search_text(term)))}
    for term in matches:
        if normalize_search_text(term) not in broad:
            continue
        texts = (normalize_search_text(norm_title(t)) for t in (record.title, record.abstract))
        bare = any(_unqualified(text, match.start()) for text in texts
                   for match in _keyword_pattern(term).finditer(text))
        flags.add("broader_name" if bare else "attached_prefix")
    return tuple(sorted(flags))


def _observed(record: Record, probes: dict):
    verified = record.identity_status == "verified"
    fields = [("题名", record.title),
              ("核验摘要" if verified else "摘要", screening_abstract(record))]
    hits = defaultdict(list)
    for label, field in fields:
        if not field:
            continue
        text = normalize_search_text(norm_title(field))
        for probe in keyword_hits(probes, text):
            kind, terms = probes[probe]
            for match in _keyword_pattern(probe).finditer(text):
                if kind == "broader" and not _unqualified(text, match.start()):
                    continue
                observed = match[0].casefold()
                if len(observed) <= 120:
                    hits[kind].append((terms, observed, label, probe))
                    break
    return hits


def write_keyword_gaps(out: Path, topic: KeywordTopic, records: list[Record], *,
                       retained: list[Record] | None = None) -> dict:
    """One row per eligible record. Keep broader names apart from spelling hints."""
    probes = {}
    terms = {normalize_search_text(t): t for t in topic.products}
    for normalized, term in terms.items():
        for kind, phrase in dict.fromkeys(_forms(normalized)):
            if phrase in terms or len(phrase) > 120:
                continue
            if phrase not in probes or (kind == "spelling" and probes[phrase][0] == "broader"):
                probes[phrase] = (kind, [])
            if kind == probes[phrase][0]:
                probes[phrase][1].append(term)
    groups = defaultdict(list)
    suggestions = Counter()
    retained_ids = {id(r) for r in retained or ()}
    title_only = []
    checked = 0
    for record in records:
        if (record.relevance_status != "out_of_scope" or id(record) in retained_ids or record.review_status != "pending"
                or record.source_notices or SOURCE_QUARANTINE in record.processing_warnings
                or record.identity_status in {"metadata_conflict", "retracted", "publication_update"}):
            continue
        checked += 1
        if not norm_title(screening_abstract(record)).strip():
            title_only.append(record)
        if not probes:
            continue
        found = _observed(record, probes)
        for kind in _LABELS:
            if not (matches := found.get(kind)):
                continue
            originals = dict.fromkeys(t for sources, _, _, _ in matches for t in sources)
            forms = dict.fromkeys(form for _, form, _, _ in matches)
            labels = dict.fromkeys(label for _, _, label, _ in matches)
            if kind == "spelling":
                # Show generated terms only. Never pass fragments from a paper
                # to the aggregate overview or split a literal query on a delimiter.
                suggestions.update(dict.fromkeys(probe for _, _, _, probe in matches).keys())
            groups[kind].append((record, " | ".join(originals), " | ".join(forms), "、".join(labels)))
            break

    def rows():
        for kind, label in _LABELS.items():
            for record, originals, forms, position in groups.get(kind, ()):
                if kind == "spelling":
                    note = "核对拼写、单复数或符号。确认适用后可用新词重新筛选。"
                else:
                    note = "原文此处缺少限定词，不能据此认定对象相同。请回查原文。"
                yield dict(zip(_COLUMNS, (label, originals, forms, position, record.title, record.doi,
                                         record.pmid, note, record_fingerprint(record)), strict=True))

    path = out / "keyword_gaps.csv"
    _write_csv(path, rows(), _COLUMNS)
    result = {"file": path.name, "checked": checked, "records": sum(map(len, groups.values())),
              "by_kind": {k: len(groups[k]) for k in _LABELS if k in groups},
              "spelling_examples": [term for term, _ in suggestions.most_common(4)]}
    if title_only:
        path = out / "keyword_title_only.csv"
        _write_csv(path, ({"题名": r.title, "DOI": r.doi, "PMID": r.pmid, "年份": r.year,
                           "record_hash": record_fingerprint(r)} for r in title_only),
                   ["题名", "DOI", "PMID", "年份", "record_hash"])
        result["title_only"] = {"file": path.name, "records": len(title_only)}
    return result


def keyword_reports(out: Path, topic: KeywordTopic, records: list[Record], candidates: list[Record]) -> dict:
    """Match each candidate once for both the prefix review and per-term counts."""
    counts = KeywordCounts(topic)
    contexts = write_keyword_contexts(out, topic, candidates, counts=counts)
    return {"keyword_contexts": contexts, "keyword_counts": counts.write(out),
            "keyword_gaps": write_keyword_gaps(out, topic, records, retained=candidates)}
