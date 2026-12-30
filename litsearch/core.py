"""Pure normalization, conservative entity matching and evidence-location helpers."""
from __future__ import annotations

import copy
import hashlib
import html
import json
import re
import unicodedata
from collections import Counter, defaultdict
from functools import lru_cache
from itertools import chain, combinations, pairwise
from typing import Iterable, NamedTuple
from urllib.parse import quote, unquote

from .author_checks import lead_matches
from .models import IDENTIFIER_CONFLICT, MERGED_AUTHOR_CONFLICT, MERGED_CITATION_CONFLICT, Record
from .source_notices import distinct_links
from .quantities import VALUE_RE as VALUE_RE
from .quantities import (comparison_powers, normalize_scientific_text, normalize_search_text,
                         quantity_candidates, render_numeric_superscripts)
from .reference_types import work_types
from .topics import KeywordTopic, Topic, load_topic


_DOI_PREFIX = re.compile(r"^doi *: *", re.ASCII | re.I)
_DOI_PROXY = re.compile(r"^https?://(?:dx\.)?doi\.org/", re.ASCII | re.I)
_DOI_NAME = re.compile(r"10\.[0-9]{4,9}/[^\s\x00-\x1f\x7f-\x9f\ud800-\udfff\ufffd]+")
# Legacy SICI-style suffixes include a literal contribution segment such
# as <123::AID-TEST>. It is part of the identifier, not an inline tag.
DOI_CONTRIBUTION = r"<[^\s<>:]*:[^\s<>]+>"
_ASCII_CASE = str.maketrans("ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz")


def norm_doi(value: str | None) -> str:
    """Normalize a DOI name or resolver link. The result is a bare name.

    Decode only the path of an explicit HTTP resolver link, exactly once.
    A raw DOI field can itself contain %23, &copy; or a literal #. Comparison
    folds ASCII A-Z only (DOI Handbook, Case Insensitivity of the DOI Name).
    """
    if not isinstance(value, str) or not value:
        return ""
    name = value.strip(" ")
    if not name.startswith("10."):
        name = _DOI_PREFIX.sub("", name)
        if proxy := _DOI_PROXY.match(name):
            path = re.split(r"[?#]", name[proxy.end():], maxsplit=1)[0]
            if re.search(r"%(?![0-9A-Fa-f]{2})", path):
                return ""
            try:
                name = unquote(path, errors="strict")
            except UnicodeDecodeError:
                return ""
    if not _DOI_NAME.fullmatch(name):
        return ""
    return name.lower() if name.isascii() else name.translate(_ASCII_CASE)


def doi_url(value: str) -> str:
    """Build a resolver link without turning punctuation into URL syntax."""
    name = norm_doi(value)
    return "https://doi.org/" + quote(name, safe="/") if name else ""


_INLINE_TAG = re.compile(
    r"<(/?)([A-Za-z][A-Za-z0-9:_.-]*)"
    r"""(?:\s+[A-Za-z_:][A-Za-z0-9:_.-]*\s*=\s*(?:"[^"<>]*"|'[^'<>]*'|[^\s"'=<>]+))*"""
    r"\s*(/?)>"
)
_NUMBER_JOIN = re.compile(r"(?<=\d)\s*([‐‑‒–—:\-*])\s*(?=\d)")
# Keep explicit formula indices attached (H<sub>2</sub>O, IC<sub>50</sub>).
# A free number, numeric base or adjacent digit is not a formula boundary.
_ATTACHED_SUB = re.compile(r"(?<=[^\W\d_])<((?:jats:)?sub)>\s*([0-9]+)\s*</\1>(?!\d)", re.I)
# Pretty-printed registry XML can put each subscript on a separate
# indented line. Only join formula-shaped stems with an explicit tag.
# A two-letter stem such as Li followed by its index and a second
# indexed group needs matching indentation. Keep IC50 and EC50 separate.
_INDENTED_INDEX = r"([ \t]*\r?\n[ \t]+)<((?i:(?:jats:)?sub))>\s*([0-9]+)\s*</\3>(?!\d)"
_WRAPPED_PAIR = re.compile(
    r"(?<!\w)([A-Z][a-z])" + _INDENTED_INDEX
    + r"\2([A-Z]{1,3})\2<\3>\s*([0-9]+)\s*</\3>(?!\d)"
)
_WRAPPED_SUB = re.compile(
    r"(?<!\w)((?:[A-Z][a-z]?){0,11}[A-Z])" + _INDENTED_INDEX
)
_TITLE_TOKEN = re.compile(
    r"\d+(?:\.\d+)+|[^\W_]+|[<>=≤≥≠≈±∓+%‰‱°×÷/^→↔]|(?<!\w)-(?=\d)|(?<=\d)[.:\-*](?=\d)|(?<=[a-z])#"
)


def _strip_inline_tags(text: str) -> str:
    # Preserve literal comparisons, including the ambiguous expression A<B>C.
    # Remove opening tags only when paired, self-closing or a line break.
    closing = {match[2].lower(): match.start() for match in _INLINE_TAG.finditer(text) if match[1]}

    def replace(match: re.Match[str]) -> str:
        name = match[2].lower()
        if match[1] or match[3] or name in {"br", "hr"} or closing.get(name, -1) > match.start():
            return " "
        return match[0]

    return _INLINE_TAG.sub(replace, text)


def norm_title(value: str | None) -> str:
    text = html.unescape(value or "")
    if "<" in text and ">" in text:
        if "\n" in text:
            text = _WRAPPED_PAIR.sub(r"\1\4\5\6", text)
            text = _WRAPPED_SUB.sub(r"\1\4", text)
        text = _ATTACHED_SUB.sub(r"\2", text)
        text = render_numeric_superscripts(text)
    text = normalize_scientific_text(text)
    if "<" in text and ">" in text:
        text = _strip_inline_tags(text)
    return " ".join(text.split())


def registry_label(text: str) -> str:
    """Decode complete entities once in journal and publisher names, keeping literal ampersands."""
    def decode(match):
        name = match[1]
        if name.startswith("#"):
            return html.unescape(match[0])
        return html.entities.html5.get(name, match[0])

    return re.sub(r"&([A-Za-z][A-Za-z0-9]{0,31};|#[0-9]{1,7};|#[xX][0-9A-Fa-f]{1,6};)", decode, text)


def title_key(value: str) -> str:
    text = norm_title(value).casefold().replace("β", "beta").replace("α", "alpha")
    if not text.isascii():
        text = comparison_powers(text).replace("⁄", "/")
    text = text.replace("<=", "≤").replace(">=", "≥").replace("!=", "≠").replace("−", "-")
    text = _NUMBER_JOIN.sub(lambda m: m[1] if m[1] in ":*" else "-", text)
    return " ".join(_TITLE_TOKEN.findall(text))


def article_number(value: object) -> str:
    """Keep a short electronic locator, excluding paths in custom fields."""
    if not isinstance(value, str):
        return ""
    value = value.strip()
    if not 1 <= len(value) <= 80:
        return ""
    # A few journals prefix the locator with an ISSN and slash. In the
    # general case a slash could be part of a relative attachment path.
    if re.fullmatch(r"[0-9]{4}-[0-9]{3}[0-9Xx]/[A-Za-z]{0,6}[0-9]+[A-Za-z]{0,2}", value):
        return value
    if (not re.fullmatch(r"[A-Za-z0-9_()+-]+(?:\.[A-Za-z0-9_()+-]+)*", value)
            or not any(c.isdigit() for c in value.rsplit(".", 1)[-1])):
        return ""
    return value


_LABELLED_ISSN = re.compile(
    r"(?:ISSN:?\s*)?([0-9]{4}-?[0-9]{3}[0-9X])\s*\((?:Electronic|Linking|Print|Online)\)(?:\s+|\Z)",
    re.I | re.ASCII,
)


def _labelled_issns(text: str) -> list[str]:
    """EndNote line breaks between labelled ISSNs can become spaces in BibTeX."""
    result = []
    offset = 0
    while offset < len(text):
        match = _LABELLED_ISSN.match(text, offset)
        if not match:
            return []  # Never pick a number out of a path or an unrelated note.
        result.append(match[1])
        offset = match.end()
    return result


def standard_numbers(values: Iterable[str]) -> list[str]:
    """Recognize ISSN/ISBN-shaped metadata, never an article identity."""
    numbers = {}
    for value in values:
        if not isinstance(value, str):
            continue
        for token in re.split(r"[,;\r\n]+", value):
            if "(" in token:
                for issn in _labelled_issns(token.strip()):
                    numbers.setdefault(issn.replace("-", "").upper(), issn)
                continue
            raw = re.sub(r"^(?:ISBN(?:-1[03])?|ISSN):?\s*", "", token.strip(), flags=re.I)
            compact = re.sub(r"[\s-]", "", raw).upper()
            if re.fullmatch(r"(?:[0-9]{7}|[0-9]{9})[0-9X]|97[89][0-9]{10}", compact):
                numbers.setdefault(compact, raw)
    return list(numbers.values())


_PATENT_ID = re.compile(r"EuropePMC:PAT:([a-zA-Z0-9_-]{1,80})")


def patent_ids(record: Record) -> tuple[str, ...]:
    """Use explicit Europe PMC patent numbers for separation and lookup only."""
    ids = {m[1] for value in record.source_ids if (m := _PATENT_ID.fullmatch(value))}
    return tuple(sorted(ids)) if ids else ()


def key_for(record: Record) -> str:
    doi = norm_doi(record.doi)
    if doi:
        return f"doi:{doi}"
    if record.pmid:
        return f"pmid:{record.pmid}"
    material = [title_key(record.title), record.year, sorted(record.authors)]
    if numbers := patent_ids(record):
        material.append(("PAT", numbers))
    return "metadata:" + hashlib.sha256(json.dumps(material, ensure_ascii=False).encode()).hexdigest()[:24]


def record_fingerprint(record: Record) -> str:
    """Bind human decisions to the metadata actually screened, not just a DOI."""
    fields = [record.title, record.doi, record.pmid, record.year, record.authors, record.abstract]
    if numbers := patent_ids(record):
        fields.append(("PAT", numbers))
    return hashlib.sha256(json.dumps(fields, ensure_ascii=False).encode()).hexdigest()


def _phrase_body(term: str) -> str:
    # Make a run of N literal spaces one repetition with minimum N. Adjacent
    # unbounded repetitions can otherwise backtrack across the same separators.
    return re.sub(r"(?:\\ )+", lambda m: r"[\s‐‑–—-]{" + str(len(m[0]) // 2) + ",}",
                  re.escape(term))


@lru_cache(maxsize=1024)
def _term_pattern(term: str) -> re.Pattern[str]:
    escaped = _phrase_body(normalize_search_text(term))
    if re.search(r"[\u3400-\u9fff]", term):
        return re.compile(escaped, re.I)
    return re.compile(rf"(?<![\w⁺⁻]){escaped}(?![\w⁺⁻])", re.I)


def contains_term(text: str, term: str) -> bool:
    return bool(_term_pattern(term).search(normalize_search_text(text)))


@lru_cache(maxsize=1024)
def _required_fragment(term: str) -> str:
    # A necessary condition only. The original regex still decides every hit.
    words = re.findall(r"[a-zA-Z0-9]+", normalize_search_text(term))
    return max(words, key=len, default="").lower()


class _ScreeningText:
    def __init__(self, text: str):
        if "<" in text and ">" in text:
            # Library abstracts can still contain inline markup. Match the
            # visible text without replacing the original stored field.
            text = norm_title(text)
        self.text = normalize_search_text(text)
        self._has_han = None
        # re.I also matches dotted/dotless i. NFKC already handles long s
        # and the Kelvin sign. Skip the shortcut on ambiguous Unicode text.
        self.folded = None if "İ" in self.text or "ı" in self.text else self.text.lower()

    def matches(self, term: str, *, keyword: bool = False) -> bool:
        if self.folded is not None and _required_fragment(term) not in self.folded:
            return False
        if not keyword:
            return _term_pattern(term).search(self.text) is not None
        if self._has_han is None:
            self._has_han = not self.text.isascii() and bool(_HAN.search(self.text))
        return _keyword_pattern(term, self._has_han).search(self.text) is not None

    def find(self, terms: Iterable[str]) -> list[str]:
        return [term for term in terms if self.matches(term)]


def find_terms(text: str, terms: Iterable[str]) -> list[str]:
    return _ScreeningText(text).find(terms)


_HAN = re.compile(r"[\u3400-\u9fff]")


def keyword_phrase(term: str) -> str:
    """The literal phrase used for keyword matching, including equivalent internal hyphens."""
    return re.sub(r"(?<=\w)[‐‑–—-](?=\w)", " ", normalize_search_text(term))


@lru_cache(maxsize=1024)
def _keyword_pattern(term: str, has_han: bool = True) -> re.Pattern[str]:
    """Han prose need not put spaces around an embedded Latin or Greek name."""
    phrase = keyword_phrase(term)
    # Avoid compiling a large character set per keyword for text without
    # Han characters. Case folding is only needed inside the phrase.
    if not has_han:
        return re.compile(r"(?<![\w⁺⁻])" + _phrase_body(phrase) + r"(?![\w⁺⁻])", re.I)
    # Check each end independently. D-泛醇 still needs a boundary before D.
    left = "" if re.match(r"[\u3400-\u9fff]", phrase) else r"(?<![^\W\u3400-\u9fff])(?<![⁺⁻])"
    right = "" if re.search(r"[\u3400-\u9fff]$", phrase) else r"(?![^\W\u3400-\u9fff]|[⁺⁻])"
    return re.compile(left + "(?i:" + _phrase_body(phrase) + ")" + right)


def _phrase_key(normalized: str) -> str:
    """Lossy prefilter only. Every exact match survives this transformation."""
    # Python's re.I also treats dotted and dotless i as equivalent to i.
    text = normalized.replace("İ", "i").replace("ı", "i").casefold()
    for dash in "‐‑–—-":
        text = text.replace(dash, " ")
    return " ".join(text.split())


@lru_cache(maxsize=4096)
def _required_phrase(term: str) -> str:
    return _phrase_key(normalize_search_text(term))


def _keyword_hits(terms: tuple[str, ...], texts: list[_ScreeningText]) -> list[str]:
    if not texts:
        return []
    # With many related phrases the longest word often occurs in every term.
    # Prepare each field once. Keep the original regex as the final decision,
    # including punctuation, word boundaries and repeated separators.
    if len(terms) >= 12:
        key = "\n".join(_phrase_key(t.text) for t in texts)
        terms = tuple(term for term in terms if _required_phrase(term) in key)
    return _match_keyword_fields(terms, texts)


def _match_keyword_fields(terms: Iterable[str], texts: list[_ScreeningText]) -> list[str]:
    """Check surviving phrases in each original field, without repeating the prefilter."""
    if len(texts) == 1:
        return [term for term in terms if texts[0].matches(term, keyword=True)]
    return [term for term in terms if any(text.matches(term, keyword=True) for text in texts)]


def keyword_hits(terms: Iterable[str], *fields: str) -> list[str]:
    """Match within individual fields, never across a title/abstract boundary."""
    return _keyword_hits(tuple(terms), [_ScreeningText(field) for field in fields if field])


class KeywordIndex:
    """Batch the existing phrase prefilter for repeated queries with a large vocabulary."""

    def __init__(self, terms: tuple[str, ...], *, direct_scans: int = 2):
        self.terms = tuple(terms)
        self.phrases = tuple(_required_phrase(term) for term in self.terms)
        self._direct_scans = direct_scans
        self.buckets: dict[str, list[int]] = defaultdict(list)
        self.widths: set[int] = set()
        self._literals: tuple[str, ...] = ()

    def _build(self) -> None:
        # Group by a small, necessary substring. A difference from the preceding
        # sorted phrase often avoids a common prefix, but only affects speed.
        previous = ""
        for i in sorted(range(len(self.terms)), key=self.phrases.__getitem__):
            phrase = self.phrases[i]
            offset = next((j for j, (a, b) in enumerate(zip(phrase, previous)) if a != b), len(previous))
            end = min(len(phrase), max(4, offset + 1))
            self.buckets[phrase[max(0, end - 4):end]].append(i)
            previous = phrase
        self.widths = {len(key) for key in self.buckets if key}
        # A few short terms should not require extra passes over every field.
        # Keep the single-width scan as is and split only mixed vocabularies.
        if len(self.widths) > 1:
            counts = Counter(map(len, self.buckets))
            self.widths = {n for n, count in counts.items() if count > 64}
            self._literals = tuple(k for k in self.buckets if k and len(k) not in self.widths)

    def hits(self, *fields: str) -> list[str]:
        if len(self.terms) < 12:
            return keyword_hits(self.terms, *fields)
        texts = [_ScreeningText(field) for field in fields if field]
        if not texts:
            return []
        key = "\n".join(_phrase_key(text.text) for text in texts)
        # Exact text reuse may turn thousands of leads into one or two queries.
        # Start with the prepared phrases and build buckets only on further use.
        if self._direct_scans > 0:
            self._direct_scans -= 1
            terms = (term for term, phrase in zip(self.terms, self.phrases) if phrase in key)
            return _match_keyword_fields(terms, texts)
        if not self.buckets:
            self._build()
        found = {""}  # Some punctuation-only terms have an empty prefilter key.
        if self._literals:
            found.update(part for part in self._literals if part in key)
        for width in self.widths:
            for start in range(len(key) - width + 1):
                piece = key[start:start + width]
                if piece in self.buckets:
                    found.add(piece)
        # Restore original order, including duplicates. The normal per-field
        # matcher still decides word boundaries, separators and exact hits.
        positions = sorted(i for part in found for i in self.buckets.get(part, ()) if self.phrases[i] in key)
        return _match_keyword_fields((self.terms[i] for i in positions), texts)


def keyword_field(terms: tuple[str, ...], field: str) -> tuple[str, list[str]]:
    """Return the normalized field and its matches for an auditable display."""
    if not field:
        return "", []
    text = _ScreeningText(field)
    return text.text, _keyword_hits(terms, [text])


# A PDF stamp may be split at any letter, including a hyphen at a line
# break. Only join known label words in this separate comparison view.
_LETTER_BREAK = r"(?:[-‐]\s+|\s*)"
_SPACED_LABEL = re.compile(
    r"(?<!\w)(?:" + "|".join(_LETTER_BREAK.join(word) for word in (
        "retracted", "withdrawn", "retraction", "withdrawal", "correction", "erratum", "corrigendum",
        "article", "paper", "publication", "notice", "of", "publisher", "author", "editorial",
        "expression", "concern", "statement",
    )) + r")(?!\w)", re.I
)
_CHINESE_CAPTION = re.compile(
    r"(?<!\w)[本已撤更勘关编作出](?:[ \t]*[\u3400-\u9fff]){1,11}(?=[ \t]*(?:[:\]】)《。]|$))", re.M
)


def notice_text(value: str) -> str:
    """A separate view for editorial labels. Keep source fields and identity keys intact."""
    if not value.isascii():
        value = unicodedata.normalize("NFKC", value).translate({0xAD: None, 0x200B: None, 0xFEFF: None})
        value = _CHINESE_CAPTION.sub(lambda m: "".join(m[0].split()), value)
    return _SPACED_LABEL.sub(lambda m: "".join(m[0].replace("-", "").replace("‐", "").split()), value)


_NOTICE_TYPES = frozenset({
    "correction", "published erratum", "erratum", "corrigendum", "retraction", "retraction notice",
    "retraction of publication", "retracted publication", "expression of concern", "withdrawal notice",
    "withdrawn publication", "已撤回", "已撤稿", "撤稿", "撤回声明", "撤稿声明", "撤稿通知", "更正", "勘误",
})
VERSION_TYPES = _NOTICE_TYPES | {"preprint", "posted-content", "corrected and republished article"}
_TERM_WORDS = "|".join(_LETTER_BREAK.join(term) for term in ("factor", "coefficient", "algorithm"))
_CORRECTION_TERM = rf"correction\s+(?:{_TERM_WORDS})(?:{_LETTER_BREAK}s)?\b"
_CORRECTION_LABEL = re.compile(
    rf"^(?!{_CORRECTION_TERM})(?:[\[(]\s*)?(?:(?:author|publisher|editor(?:ial)?)(?:['’]s)?\s+)?correction\b"
    r"|\bcorrection\s+to\b|[\[(]\s*correction\s*[\])]", re.I
)
# Treat editorial labels separately from studies discussing withdrawals or
# techniques such as error correction. Colons and brackets matter here.
_RETRACTION_LABEL = re.compile(
    r"^retracted\b|[\[(【]\s*retracted\b|^withdrawn(?:\s+(?:article|paper|publication))?(?:\s*[:–—]|\s+-)"
    r"|[\[(【]\s*withdrawn(?:\s+(?:article|paper|publication))?\s*[\])】]"
    r"|^(?:(?:this|the)\s+)?(?:article|paper|publication)\s+(?:(?:has been|was|is)\s+)?"
    r"(?:(?:now|formally)\s+)?(?:retracted|withdrawn)(?:\s*[:–—]|\s+-)"
    r"|^(?:本文)?已?撤[稿回](?:文章|[论論]文)?\s*[:–—-]|[\[(【〔〈]\s*(?:本文|本刊)?已?撤[稿回]\s*[\])】〕〉]", re.I
)
_EDITORIAL = (
    r"(?:撤[稿回](?:[声聲]明|公告|通知|启事|通告)|(?:作者|出版者|编辑部|编者)?"
    r"(?:更正|勘[误誤])(?:表|[声聲]明|公告|通知|启事)?|关注声明)"
)
_ERRATA = r"(?:corrigend(?:um|a)|errat(?:um|a))"
_NOTICE_LABEL = re.compile(
    rf"^(?:[\[(]\s*)?(?:(?:author|publisher|editor(?:ial)?)(?:['’]s)?\s+)?{_ERRATA}"
    r"(?:\s+(?:to|for|regarding|of)\b|\s+in\s*:|\s*[\])]|[.]?$)"
    rf"|[\[(]\s*{_ERRATA}\s*[\])]|"
    rf"^{_EDITORIAL}\s*[:《–—-]|[\[(【〔〈]\s*{_EDITORIAL}\s*[\])】〕〉]"
    rf"|》\s*(?:一文)?的?{_EDITORIAL}[。.]?$|^(?:关于)?撤[稿回]《[^》]+》(?:一文)?的(?:[声聲]明|公告|通知)[。.]?$"
    r"|^(?:(?:editor(?:ial)?(?:['’]s)?\s+)?(?:note|expression)\s+of\s+concern"
    r"|(?:statement\s+of\s+)(?:retraction|withdrawal)|(?:retraction|withdrawal)\s+statement"
    r"|(?:notice\s+of\s+)?(?:correction|erratum|corrigendum|retraction|withdrawal)(?:\s+(?:note|notice))?)"
    r"(?:\s*[:–—]|\s+-)", re.I
)


def title_notice(title: str) -> str:
    """Read explicit markers before matching titles without punctuation."""
    return _notice_kind(notice_text(title))


def _notice_kind(title: str) -> str:
    if _RETRACTION_LABEL.search(title):
        return "withdrawn"
    if _NOTICE_LABEL.search(title) or _CORRECTION_LABEL.search(title):
        return "notice"
    return ""


_ALTERNATE_HIT = "去重时常用的题名和摘要未命中，已保留其他来源中命中关键词的原始题名与摘要，需回查版本。"


def _retracted_type(rec: Record) -> bool:
    return any(
        kind.strip().casefold() in {"retracted publication", "withdrawn publication", "已撤稿", "已撤回"}
        for kind in rec.publication_types
    )


def has_retraction_label(rec: Record) -> bool:
    """A publisher label on the original work warrants a notice lookup."""
    return title_notice(rec.title) == "withdrawn" or _retracted_type(rec)


def _linked_output(text: str, products: tuple[str, ...]) -> bool:
    for product in products:
        pattern = _term_pattern(product).pattern
        masked = re.sub(pattern + r"\s+(?:kinase|synthetase|transporter|supplementation|addition)\b",
                        " target-input ", text, flags=re.I)
        action = r"(?:production|overproduction|synthesis|biosynthesis|titer|titre|yield)"
        modifiers = r"(?:\s+(?:of|d|l|calcium|efficient|enhanced|microbial|de|novo|high|level|acid)){0,5}[\s‐‑–—-]+"
        if re.search(action + modifiers + pattern, masked, re.I) or re.search(
            pattern + r"\s+" + action, masked, re.I
        ):
            return True
        if re.search(pattern + r"\s+(?:was\s+)?(?:produced|accumulated)\b", masked, re.I):
            return True
    return False


def screening_abstract(rec: Record) -> str:
    """Never fall back to the imported abstract after successful verification."""
    return rec.verified_abstract if rec.identity_status == "verified" else rec.abstract


def classify_and_score(rec: Record, topic: Topic | None = None) -> None:
    topic = topic or load_topic()
    rec.title = norm_title(rec.title)
    abstract = screening_abstract(rec)
    headline = _ScreeningText(rec.title)
    keyword_only = isinstance(topic, KeywordTopic)
    if keyword_only:
        title_hits = _keyword_hits(topic.products, [headline])
        abstract_hits = keyword_hits(topic.products, abstract)
        products = title_hits or abstract_hits  # A match in both fields still scores only once.
        pathways, hosts, actions = [], [], []
        abstract_label = "核验摘要命中" if rec.identity_status == "verified" else "摘要命中"
        reasons = (("题名命中", title_hits), (abstract_label, abstract_hits))
    else:
        text = f"{rec.title} {abstract}"
        indexed = _ScreeningText(text)
        products = indexed.find(topic.products)
        pathways = indexed.find(topic.pathway_terms)
        hosts = indexed.find(topic.hosts)
        actions = indexed.find(topic.interventions)
        exclusions = indexed.find(topic.exclusions)
        reasons = (("目标物", products), ("通路", pathways), ("宿主/过程", hosts),
                   ("工程信号", actions), ("非生产场景（需复核，不作一票否决）", exclusions))
    non_article = headline.find(("additional file", "supplementary material", "supporting information",
                                 "corrigendum", "erratum", "retraction", "expression of concern",
                                 "notice of withdrawal", "withdrawal notice"))
    label_text = notice_text(rec.title)
    marker = _notice_kind(label_text)
    if marker == "withdrawn" or _retracted_type(rec):
        non_article.append("题名或类型带撤回标记")
    elif marker == "notice":
        non_article.append("题名带编辑通知标记")
    correction = headline.matches("correction") or bool(re.match(_CORRECTION_TERM, label_text, re.I))
    if correction and not marker and (not keyword_only or not products):
        non_article.append("correction")
    publication_types = {kind.strip().casefold() for kind in rec.publication_types}
    notice = publication_types.intersection(_NOTICE_TYPES)
    review = headline.find(("review", "progress", "perspectives")) or any(
        "review" in kind.casefold() for kind in rec.publication_types
    )
    rec.topic_id, rec.topic_hash = topic.id, topic.fingerprint
    rec.product = topic.name
    rec.category = "关键词匹配候选（需人工判断）" if keyword_only else "微生物代谢工程候选（规则，不是结论）"
    rec.relevance_score = 5 * bool(products) + 3 * bool(pathways) + 4 * bool(hosts) + 4 * bool(actions)
    rec.screening_reasons = [f"课题：{topic.question}"]
    if keyword_only and _ALTERNATE_HIT in rec.processing_warnings:
        rec.screening_reasons.append(_ALTERNATE_HIT)
    for label, hits in reasons:
        if hits:
            rec.screening_reasons.append(label + "：" + "、".join(hits))
    component = "component" in publication_types
    if component:
        rec.screening_reasons.append("文献类型为附件或组件，不能作为独立论文")
    if non_article or notice:
        rec.screening_reasons.append("题名或类型提示通知或附属材料：" + "、".join(sorted(set(non_article) | notice)))
    if non_article or notice or component:
        rec.relevance_status, rec.library_tier = "excluded_document", "非独立研究文献"
    elif keyword_only and correction and products:
        # 'error correction' can describe a technique. Do not lose the row,
        # but do not relax the existing publication-type gate for writing.
        rec.relevance_status, rec.library_tier = "document_type_check", "文献类型待核"
        rec.screening_reasons.append("correction 可能是技术术语或更正通知，保留供核对，暂不进入写作材料")
    elif (products or pathways) and review:
        rec.relevance_status, rec.library_tier = "background_review", "综述/背景文献"
    elif not keyword_only and products and hosts and actions and _linked_output(text, topic.products):
        rec.relevance_status, rec.library_tier = "direct_candidate", "核心生产/合成文献"
    elif (products or pathways) and (hosts or actions):
        rec.relevance_status, rec.library_tier = "pathway_candidate", "辅助通路/酶学/机制文献"
    elif products or pathways:
        rec.relevance_status, rec.library_tier = "manual_review", "待人工判断"
    else:
        rec.relevance_status, rec.library_tier = "out_of_scope", "背景文献"
    rec.reliability_cn = "规则仅作候选排序；文献身份、相关性及证据需分别核查。"


def passes_core_relevance(rec: Record) -> bool:
    if rec.relevance_status == "unscreened":
        classify_and_score(rec)
    return rec.relevance_status not in {"out_of_scope", "excluded_document"}


def passes_final_scope(rec: Record, include_auxiliary: bool = True) -> bool:
    return passes_core_relevance(rec) and (include_auxiliary or rec.relevance_status == "direct_candidate")


def _compatible_within_title(a: Record, b: Record) -> bool:
    for field in ("doi", "pmid", "pmcid"):
        if getattr(a, field) and getattr(b, field) and getattr(a, field) != getattr(b, field):
            return False
    if a.year and b.year and a.year != b.year:
        return False
    if not a.authors or not b.authors or a.authors[0] == b.authors[0]:
        return True
    if not lead_matches(a.authors, b.authors):
        # Keep a complete, reordered list together for manual comparison.
        # An isolated shared coauthor is insufficient to borrow metadata.
        return (len(a.authors) == len(b.authors)
                and Counter(map(title_key, a.authors)) == Counter(map(title_key, b.authors)))
    return not {title_key(x) for x in a.authors}.isdisjoint(title_key(x) for x in b.authors)


def _merge_priority(rec: Record) -> tuple:
    # A joint DOI/PMID observation can connect two otherwise separate sources.
    identifiers = bool(rec.doi) + bool(rec.pmid)
    details = bool(rec.pmcid) + bool(rec.year) + bool(rec.authors)
    # File numbers change when a user reverses two inputs. Prefer a more
    # complete citation and break metadata ties before consulting provenance.
    citation = (rec.journal, rec.volume, rec.issue, rec.pages, rec.publisher, rec.article_number)
    return (-identifiers, -details, key_for(rec), record_fingerprint(rec), rec.pmcid,
            -sum(map(bool, citation)), citation, rec.url, sorted(rec.source_ids))


def _identity_keys(rec: Record) -> list[str]:
    return [f"{field}:{value}" for field in ("doi", "pmid") if (value := getattr(rec, field))]


class _TitleIndex:
    """Only look up potentially compatible peers within one normalized title."""

    def __init__(self):
        self.by_id: dict[str, list[Record]] = defaultdict(list)
        self.by_pair: dict[tuple[str, str], list[Record]] = defaultdict(list)
        self.by_author: dict[tuple[str, str], list[Record]] = defaultdict(list)

    def add(self, row: Record) -> None:
        if row.doi or row.pmid:
            self.by_pair[row.doi, row.pmid].append(row)
            for key in _identity_keys(row):
                self.by_id[key].append(row)
        self.add_authors(row)

    def add_authors(self, row: Record) -> None:
        if row.year:
            for name in {title_key(author) for author in row.authors}:
                self.by_author[row.year, name].append(row)

    def peers(self, row: Record) -> list[Record]:
        if row.doi and row.pmid:
            # Neither a distinct PMID nor a distinct DOI can be compatible.
            return (self.by_pair.get((row.doi, row.pmid), [])
                    + self.by_pair.get((row.doi, ""), [])
                    + self.by_pair.get(("", row.pmid), []))
        if row.doi or row.pmid:
            return self.by_id.get(_identity_keys(row)[0], [])
        if not (row.year and row.authors):
            return []
        return list({id(r): r for author in row.authors
                     for r in self.by_author.get((row.year, title_key(author)), ())}.values())


def _has_disagreement(records: list[Record]) -> bool:
    for field in ("doi", "pmid", "pmcid", "year"):
        if len({value for row in records if (value := getattr(row, field))}) > 1:
            return True
    # A sparse record can link two incompatible lead authors through a
    # shared coauthor. Check distinct spellings before borrowing any fields.
    leads = {row.authors[0] for row in records if row.authors}
    if any(not lead_matches((a,), (b,)) for a, b in combinations(leads, 2)):
        return True
    authors = [{title_key(name) for name in row.authors} for row in records if row.authors]
    return (len(authors) > 1 and not set.intersection(*authors)
            and any(a.isdisjoint(b) for a, b in combinations(authors, 2)))


def _ambiguous_observations(groups: Iterable[list[Record]]) -> set[int]:
    """Find bridges between conflicting records before any metadata is borrowed."""
    ambiguous: set[int] = set()
    for group in groups:
        if len(group) < 3:
            continue
        # Identical identity fields share one comparison even if every provider
        # returns a different abstract, journal abbreviation or source URL.
        signatures: dict[tuple, list[Record]] = defaultdict(list)
        for row in group:
            signatures[(row.doi, row.pmid, row.pmcid, row.year, tuple(row.authors))].append(row)
        if len(signatures) < 3:
            continue
        index = _TitleIndex()
        for rows in signatures.values():
            index.add(rows[0])
        for rows in signatures.values():
            row = rows[0]
            peers = index.peers(row)
            if len(peers) < 3:  # The lookup also returns the row itself.
                continue
            possible = [other for other in peers if other is not row and _compatible_within_title(row, other)]
            if len(possible) > 1 and _has_disagreement(possible):
                ambiguous.update(id(r) for r in rows)
    return ambiguous


_EXPANDED_LINK_LIMIT = 250_000


def _link_title_group(group: list[Record], shared_titles: dict | None) -> None:
    """Link other records, including records sharing the same non-unique key."""
    keys = [key_for(row) for row in group]
    counts = Counter(keys)
    ordered = sorted(counts)
    # An editorial title shared by n unrelated works would otherwise write
    # nearly n² keys to every full JSON export. Preserve group membership and
    # multiplicities once, so even colliding record keys can be reconstructed.
    if shared_titles is not None and len(group) * len(counts) > _EXPANDED_LINK_LIMIT:
        normalized = title_key(group[0].title)
        ref = "title-group:" + hashlib.sha256(normalized.encode("utf-8")).hexdigest()
        shared_titles[ref] = {"normalized_title": normalized, "key_counts": dict(sorted(counts.items()))}
        for rec in group:
            rec.duplicate_keys = sorted(set(rec.duplicate_keys) | {ref})
        return
    for rec, own in zip(group, keys):
        linked = [key for key in ordered if key != own or counts[key] > 1]
        rec.duplicate_keys = sorted(set(rec.duplicate_keys).union(linked)) if rec.duplicate_keys else linked


LOCATION_CONFLICT = "同题名但文献类型、刊名或卷期页码等有差异，缺少共同标识符，分开保留待核对"
LIBRARY_COLLISION = "同一文件有难以区分的同题名记录，编号不全，未从其他记录补入编号"
ID_ONLY_SEPARATE = "仅按 DOI 或 PMID 合并，编号缺失或格式异常，单独保留"
SEPARATION_REASONS = (LOCATION_CONFLICT, LIBRARY_COLLISION, ID_ONLY_SEPARATE)
_LIBRARY_ROW = re.compile(r"(ris|bibtex|endnote_xml|endnote_tagged|pubmed_nbib)(?::[1-9][0-9]*){1,2}")


def known_locator(value: str) -> str:
    """Treat explicit catalogue placeholders as missing only in volume, issue and pages."""
    if value and " ".join(value.casefold().split()) in {"not available", "&na;", "n/a"}:
        return ""
    return value


def _citation_pages(value: str) -> tuple[str, str]:
    """Compare the complete range when known, allowing an abbreviated last page."""
    value = "-".join(part.strip() for part in re.split(r"--?|[–—−]", known_locator(value).strip().casefold()))
    match = re.fullmatch(r"([a-z]*)([0-9]+)-(?:\1)([0-9]+)", value)
    if match:
        prefix, start, end = match.groups()
        if len(end) < len(start):
            end = start[:-len(end)] + end
        return prefix + start, prefix + end
    return value, ""


CITATION_LABELS = {"volume": "卷", "issue": "期", "pages": "页码", "article_number": "文章编号",
                   "journal": "刊名", "ISSN": "ISSN"}


def citation_conflicts(rows: list[Record], *, journals: bool = True) -> dict[str, list[str]]:
    """Explicit contradictions only. Empty locators neither contradict nor certify a match."""
    if len(rows) < 2:
        return {}
    conflicts = {}
    for field in ("volume", "issue", "article_number"):
        values = {known_locator(getattr(row, field)).strip().casefold() for row in rows}
        if field != "article_number":
            values = {(v.lstrip("0") or "0") if v.isdecimal() else v for v in values}
        values.discard("")
        if len(values) > 1:
            conflicts[field] = sorted(values)
    parsed = [_citation_pages(row.pages) for row in rows]
    pages = set(parsed)
    starts = {p for p, _ in pages if p}
    if len(starts) > 1 or len({end for _, end in pages if end}) > 1:
        conflicts["pages"] = sorted(p + ("-" + end if end else "") for p, end in pages if p)
    # An e-number may move between pageInfo and article-number. Ordinary
    # print pagination and an article ID can legitimately coexist.
    articles = {row.article_number.strip().casefold() for row in rows if row.article_number}
    if (articles and starts and articles.isdisjoint(starts)
            and not any(row.article_number and known_locator(row.pages) for row in rows)
            and all(re.fullmatch(r"e[0-9]+", p) for p in articles | starts)):
        conflicts["article_number"] = sorted(articles | starts)
    serials = [{n.replace("-", "").upper() for n in row.standard_numbers
                if re.fullmatch(r"[0-9]{4}-?[0-9]{3}[0-9Xx]", n)} for row in rows]
    supplied = [group for group in serials if group]
    if supplied and not set.intersection(*supplied):
        conflicts["ISSN"] = sorted(set.union(*supplied))
    if journals:
        named = [(title_key(row.journal), group, page[0] or row.article_number.strip().casefold())
                 for row, group, page in zip(rows, serials, parsed, strict=True) if row.journal.strip()]
        titles = {name for name, _, _ in named if name}
        # Translated and abbreviated journal names need a shared serial
        # AND a shared location among the records giving different names.
        if len(titles) > 1 and not (set.intersection(*(s for _, s, _ in named))
                                    and len({p for _, _, p in named}) == 1 and named[0][2]):
            conflicts["journal"] = sorted(titles)
    return conflicts


class _Location(NamedTuple):
    journal: str
    volume: str
    issue: str
    first_page: str
    article: str
    kinds: frozenset[str]

    def specific(self) -> bool:
        return bool(self.journal and (self.volume or self.issue) and (self.first_page or self.article))


def _publication_location(row: Record) -> _Location:
    def normalized(value: str) -> str:
        text = unicodedata.normalize("NFKC", value).strip().casefold()
        return (text.lstrip("0") or "0") if text.isdecimal() else text

    # A complete range, an abbreviated one and just the start page often
    # describe the same item. A different first page is stronger evidence.
    start = re.split(r"[-–—−,;]", row.pages, maxsplit=1)[0]
    return _Location(title_key(row.journal), normalized(row.volume), normalized(row.issue),
                     normalized(start), row.article_number.strip().casefold(), work_types(row.publication_types))


def _same_serial_and_start(rows: list[Record], locations: list[_Location]) -> bool:
    # Abbreviated journal names are common. An ISSN by itself does not
    # identify an article, require a common first page or article number too.
    first = locations[0]
    if not ((first.first_page and all(v.first_page == first.first_page for v in locations))
            or (first.article and all(v.article == first.article for v in locations))):
        return False
    common = None
    for row in rows:
        numbers = {re.sub(r"[\s-]", "", n).upper() for n in standard_numbers(row.standard_numbers)}
        serials = {n for n in numbers if len(n) == 8}
        common = serials if common is None else common & serials
        if not common:
            return False
    return True


def _unlinked_library_locators(rows: list[Record], locations: list[_Location]) -> bool:
    """Do not invent a page-to-article mapping across library exports."""
    # Called for otherwise compatible locations, so each column has at most
    # one known value. Some managers store an eLocator in the pages field.
    page = next((loc.first_page for loc in locations if loc.first_page), "")
    article = next((loc.article for loc in locations if loc.article), "")
    if not page or not article or page == article or any(loc.first_page and loc.article for loc in locations):
        return False
    return any(_LIBRARY_ROW.fullmatch(source) for row in rows for source in row.source_ids)


def _repeated_library_entry(peers: list[Record]) -> bool:
    """Do not infer which entry in a repeated citation owns an identifier."""
    # Input IDs are format:row or format:file:row. A joint DOI/PMID merge can
    # already hold several entries. Count each original row only once.
    seen = set()
    files = Counter()
    unnumbered = set()
    for row in peers:
        for source in row.source_ids:
            if source in seen or not _LIBRARY_ROW.fullmatch(source):
                continue
            seen.add(source)
            file = source.rsplit(":", 1)[0]
            files[file] += 1
            if not (row.doi or row.pmid):
                unnumbered.add(file)
    return any(files[f] > 1 for f in unnumbered)


def _separate_anonymous(rows: list[Record]) -> dict[int, tuple[_Location, str]]:
    """Find conflicting anonymous peers before one can supply the other's missing fields."""
    authors: dict[tuple[str, str], list[Record]] = defaultdict(list)
    sparse: dict[str, list[Record]] = defaultdict(list)
    for row in rows:
        if row.year and row.authors:
            for name in {title_key(a) for a in row.authors}:
                authors[row.year, name].append(row)
        elif not (row.doi or row.pmid):
            sparse[record_fingerprint(row)].append(row)

    locations_by_id = {id(row): _publication_location(row) for row in rows}
    separate = {}
    for peers in chain(authors.values(), sparse.values()):
        if len(peers) < 2 or all(r.doi or r.pmid for r in peers):
            continue
        locations = [locations_by_id[id(r)] for r in peers]
        conflicts = {i for i, values in enumerate(zip(*locations)) if len({v for v in values if v}) > 1}
        if conflicts:
            distinct = conflicts != {0} or not _same_serial_and_start(peers, locations)
        else:
            distinct = _unlinked_library_locators(peers, locations)
        # A competing issue must not split a precisely located copy from
        # the sole keyed location. The normal ambiguity checks still apply.
        keyed = {v for r, v in zip(peers, locations) if r.doi or r.pmid}
        comparable = []
        for row, location in zip(peers, locations):
            if distinct and not (row.doi or row.pmid) and not (location.specific() and keyed == {location}):
                separate[id(row)] = (location, LOCATION_CONFLICT)
            else:
                comparable.append(row)
        if keyed and _repeated_library_entry(comparable):
            for row in comparable:
                if not (row.doi or row.pmid):
                    separate.setdefault(id(row), (locations_by_id[id(row)], LIBRARY_COLLISION))
    return separate


def _merge_title_group(rows: list[Record], ambiguous: set[int], terms: tuple[str, ...] = ()) -> list[Record]:
    """Process joint IDs first. Only anonymous observations may fall back to authors."""
    index = _TitleIndex()
    merged: list[Record] = []
    separate = None
    blocked_rows: dict[tuple, Record] = {}
    sparse: dict[str, list[Record]] = defaultdict(list)
    enriched: dict[int, Record] = {}
    before_merge: dict[int, list[Record]] = {}
    variants: dict[int, list[tuple[str, str]]] = {}
    collections = ("source_ids", "pdf_urls", "publication_types", "standard_numbers")
    for rec in sorted(rows, key=_merge_priority):
        anonymous = not (rec.doi or rec.pmid)
        if anonymous and separate is None:
            # All identifier-backed rows sort first. Some only acquire a
            # comparable author and year after linking a DOI to its PMID.
            separate = _separate_anonymous(rows)
        conflict = separate.get(id(rec)) if separate else None
        blocked = id(rec) in ambiguous or conflict is not None
        if blocked:
            if conflict and conflict[1] not in rec.processing_warnings:
                rec.processing_warnings.append(conflict[1])
            identity = (rec.pmcid, record_fingerprint(rec), conflict)
            match = blocked_rows.get(identity)
        else:
            # Without an author and year, only a byte-equivalent metadata
            # fingerprint (and compatible PMCID) is enough for an anonymous row.
            if anonymous and not (rec.year and rec.authors):
                peers = sparse[record_fingerprint(rec)]
            else:
                peers = index.peers(rec)
            compatible = [r for r in peers if _compatible_within_title(r, rec)]
            if anonymous and len(compatible) > 1:
                fingerprint = record_fingerprint(rec)
                compatible = [r for r in compatible if record_fingerprint(r) == fingerprint]
            match = compatible[0] if len(compatible) == 1 else None
        if match is not None:
            if (match.doi or match.pmid) and id(match) not in before_merge:
                # Preserve the first source before filling gaps. In
                # particular, the serial list below is extended in place.
                first = copy.copy(match)
                first.standard_numbers = match.standard_numbers.copy()
                before_merge[id(match)] = [first]
            if id(match) in before_merge:
                before_merge[id(match)].append(rec)
            for warning in rec.input_conflicts:
                if warning not in match.processing_warnings:
                    match.processing_warnings.append(warning)
            if terms:
                variants.setdefault(id(match), [(match.title, match.abstract)]).append((rec.title, rec.abstract))
            # The grouping key ignores punctuation. Keep the original spelling
            # with the strongest explicit notice across otherwise identical titles.
            if match.title != rec.title and (marker := title_notice(rec.title)):
                current = title_notice(match.title)
                if not current or (marker == "withdrawn" and current != marker):
                    match.title = rec.title
            had_authors = bool(match.year and match.authors)
            for field in ("doi", "pmid", "pmcid", "year", "authors", "journal", "volume", "issue", "pages",
                          "publisher", "article_number", "url"):
                if not getattr(match, field):
                    setattr(match, field, getattr(rec, field))
            if len(rec.abstract) > len(match.abstract):
                match.abstract = rec.abstract
            if not blocked and not had_authors:
                index.add_authors(match)
            for field in collections:
                getattr(match, field).extend(getattr(rec, field))
            match.source_notices.extend(rec.source_notices)
            enriched[id(match)] = match
            continue
        merged.append(rec)
        if blocked:
            blocked_rows[identity] = rec
        else:
            index.add(rec)
            if anonymous and not (rec.year and rec.authors):
                sparse[record_fingerprint(rec)].append(rec)
    for rec in enriched.values():
        originals = before_merge.get(id(rec), ())
        if (originals and MERGED_CITATION_CONFLICT not in rec.processing_warnings
                and citation_conflicts(originals)):
            rec.processing_warnings.append(MERGED_CITATION_CONFLICT)
        if (originals and MERGED_AUTHOR_CONFLICT not in rec.processing_warnings
                and any(row.authors and row.authors[0] != rec.authors[0]
                        and not lead_matches(row.authors, rec.authors) for row in originals)):
            rec.processing_warnings.append(MERGED_AUTHOR_CONFLICT)
        if rec.source_notices:
            rec.source_notices = distinct_links(rec.source_notices)
        for field in collections:
            setattr(rec, field, sorted(set(getattr(rec, field))))
        # Only look within a completed merge. Do not change how identities
        # are matched, concatenate abstracts or manufacture a cross-field hit.
        if (terms and not keyword_hits(terms, rec.title, rec.abstract)
                and not has_retraction_label(rec) and not title_notice(rec.title)):
            for title, abstract in sorted(variants[id(rec)], key=lambda pair: -len(pair[1])):
                if keyword_hits(terms, title, abstract):
                    rec.title, rec.abstract = title, abstract
                    rec.processing_warnings.append(_ALTERNATE_HIT)
                    break
    return merged


def _copy_for_merge(original: Record) -> Record:
    """Share immutable text and integers, isolate all source lists and nested audits."""
    if type(original) is not Record:
        return copy.deepcopy(original)
    clone = copy.copy(original)
    memo = {id(original): clone, id(vars(original)): vars(clone)}
    for name, value in vars(original).items():
        if type(value) not in (str, int):
            setattr(clone, name, copy.deepcopy(value, memo))
    return clone


def merge_records(records: Iterable[Record], topic: Topic | None = None, *,
                  shared_titles: dict | None = None, identifiers_only: bool = False) -> list[Record]:
    """Merge copies of corroborated identities; optionally compact large title links."""
    observations: dict[str, list[Record]] = defaultdict(list)
    separate: dict[str, list[Record]] = defaultdict(list)
    patents: dict[str, dict[tuple, list[Record]]] = defaultdict(lambda: defaultdict(list))
    for original in records:
        rec = _copy_for_merge(original)
        doi = norm_doi(rec.doi)
        rec.title, rec.doi = norm_title(rec.title), doi or rec.doi
        # A placeholder must neither conflict with a printed locator nor
        # corroborate a match. The raw observations retain the literal text.
        rec.volume = known_locator(rec.volume)
        rec.issue = known_locator(rec.issue)
        rec.pages = known_locator(rec.pages)
        title = title_key(rec.title)
        rows = observations[title]
        # Only indexed DOI/PMID rows can supply metadata in this mode.
        # Keep every other original, even byte-identical rows, for the title links.
        if identifiers_only and (not (doi or rec.pmid) or (rec.doi and not doi)
                                 or (rec.pmid and not re.fullmatch(r"[1-9][0-9]{0,8}", rec.pmid))):
            if ID_ONLY_SEPARATE not in rec.processing_warnings:
                rec.processing_warnings.append(ID_ONLY_SEPARATE)
            rows = separate[title]
        elif (numbers := patent_ids(rec)) or any(k.strip().casefold() == "patent" for k in rec.publication_types):
            # A family can share inventors, title and year across jurisdictions.
            # Partition before any candidate can supply a different work's DOI.
            rows = patents[title][numbers]
        rows.append(rec)
    patent_groups = (group for parts in patents.values() for group in parts.values())
    ambiguous = _ambiguous_observations(chain(observations.values(), patent_groups))
    merged: list[Record] = []
    terms = topic.products if isinstance(topic, KeywordTopic) else ()
    for title, rows in observations.items():
        group = _merge_title_group(rows, ambiguous, terms) if len(rows) > 1 else rows
        for numbers, peers in sorted(patents.get(title, {}).items()):
            group.extend(_merge_title_group(peers, ambiguous, terms) if len(peers) > 1 else peers)
        if title in separate:
            group.extend(sorted(separate[title], key=_merge_priority))
        if len(group) > 1 or group[0].duplicate_keys:
            _link_title_group(group, shared_titles)
        merged.extend(group)
    # Identifier collisions may cross title groups. Flag each surviving row
    # once, even if thousands of unrelated records share a broken identifier.
    counts = Counter(key for rec in merged for key in _identity_keys(rec))
    topic = topic or load_topic()
    for rec in merged:
        if any(counts[key] > 1 for key in _identity_keys(rec)) and IDENTIFIER_CONFLICT not in rec.processing_warnings:
            rec.processing_warnings.append(IDENTIFIER_CONFLICT)
        if rec.input_conflicts:
            rec.invalidate_evidence()
            rec.verified_abstract = ""
            if rec.identity_status != "retracted":
                rec.identity_status = "metadata_conflict"
        classify_and_score(rec, topic)
    if any(rec.source_notices for rec in merged):
        from .batch_notices import link_batch_notices
        link_batch_notices(merged)
    return sorted(merged, key=lambda r: (-r.relevance_score, key_for(r), record_fingerprint(r)))


def safe_pdf_name(rec: Record) -> str:
    readable = re.sub(r"[^A-Za-z0-9._-]", "_", rec.doi or "no-doi")[:120]
    digest = hashlib.sha256(key_for(rec).encode()).hexdigest()[:16]
    return f"{readable}_{digest}.pdf"


def split_sentences(text: str) -> list[str]:
    # A capital initial followed by a lowercase word does not end a sentence.
    boundary = r"(?<=[.!?])(?!(?<=\b[A-Z]\.)\s+[a-z])\s+|(?<=[。！？])"
    return [part.strip() for part in re.split(boundary, text) if part.strip()]


OUTPUT_SIGNAL_RE = re.compile(r"\b(?:titer|titre|yield|productivity|produced|production|reached|achieved)\b|产量|效价|收率", re.I)


def extract_target_yields(text: str, topic: Topic | None = None) -> list[str]:
    """Return candidate QUOTATIONS, not normalized yields or established conclusions."""
    topic = topic or load_topic()
    return list(dict.fromkeys(sentence for sentence in split_sentences(text)
                             if (keyword_hits(topic.products, sentence) if isinstance(topic, KeywordTopic)
                                 else find_terms(sentence, topic.products)) and quantity_candidates(sentence)
                             and OUTPUT_SIGNAL_RE.search(sentence)))[:20]


RESULT_HEADING_RE = re.compile(r"(?im)^[ \t]*(?:\d+(?:\.\d+){0,3}[.)]?[ \t]+)?(?:results(?:[ \t]+and[ \t]+discussion)?|experimental[ \t]+results)[ \t]*$")
END_HEADING_RE = re.compile(r"(?im)^[ \t]*(?:\d+(?:\.\d+){0,3}[.)]?[ \t]+)?(?:discussion|conclusions?|materials[ \t]+and[ \t]+methods|experimental[ \t]+procedures|methods|references|acknowledg(?:e)?ments?)[ \t]*$")


def extract_results_like(text: str) -> str:
    clean = normalize_pdf_text(text)
    span = _results_span(clean)
    if not span:
        return ""
    start, end = span
    return clean[start:end]


PAGE_MARKER_RE = re.compile(r"\[\[PAGE ([1-9][0-9]{0,8})]]")


def _results_span(clean: str) -> tuple[int, int] | None:
    """Return the trimmed Results range in normalized PDF text."""
    # Skip TOC headings with no body; keep repeated Results page headers.
    endings = END_HEADING_RE.finditer(clean)
    end = next(endings, None)
    for heading, next_start in pairwise(chain(RESULT_HEADING_RE.finditer(clean), (None,))):
        while end and end.start() < heading.end():
            end = next(endings, None)
        probe_end = min(x.start() for x in (end, next_start) if x) if end or next_start else len(clean)
        body = PAGE_MARKER_RE.sub("", clean[heading.end():probe_end]).strip()
        if len(body) < 40:
            continue
        excerpt = clean[heading.start():end.start() if end else len(clean)]
        start = heading.start() + len(excerpt) - len(excerpt.lstrip())
        stop = heading.start() + len(excerpt.rstrip())
        # A marker immediately before the next section describes the next
        # section, not a second page of evidence. Keep every interior marker.
        while stop > start:
            pos = clean.rfind("[[PAGE ", max(start, stop - 18), stop)
            if pos < 0 or not PAGE_MARKER_RE.fullmatch(clean, pos, stop):
                break
            stop = pos
            while stop > start and clean[stop - 1].isspace():
                stop -= 1
        return start, stop
    return None


def normalize_pdf_text(text: str) -> str:
    text = normalize_scientific_text(text).replace("\r\n", "\n").replace("\r", "\n")
    return re.sub(r"\n{3,}", "\n\n", re.sub(r"[^\S\n]+", " ", text))


def infer_strategy_cn(rec: Record, evidence: str, yields: list[str] | None = None) -> str:
    if rec.topic_id == "keywords":
        return "请回查原文，核对研究对象、方法、条件与对照。关键词命中不能证明结论。"
    return "仅提供原文定位，不由关键词自动推断敲除/强化、机制、增产或因果；请在证据卡中填写人工核对的结论。"


def extract_evidence(rec: Record, topic: Topic | None = None) -> None:
    rec.final_yield = ("请按证据卡逐项核对数值、单位和适用条件。" if isinstance(topic, KeywordTopic)
                       else "未人工核对；数值线索不是最终产量")
    rec.method_result_cn = infer_strategy_cn(rec, "")
    rec.reliability_cn = f"身份：{rec.identity_status}；相关性：{rec.relevance_status}；PDF身份：{rec.pdf_identity_status}；综述门禁：{rec.review_status}。"


def subsection_summary_cn(rec: Record, heading: str, body: str) -> str:
    return infer_strategy_cn(rec, body)
