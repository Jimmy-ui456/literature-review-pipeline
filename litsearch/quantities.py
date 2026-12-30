"""Scientific text and measurement cues. Keep source spelling and never infer a conversion."""
from __future__ import annotations

import re
import unicodedata
from bisect import bisect_right
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from enum import Enum
from threading import Lock


_SUP_DIGITS = "⁰¹²³⁴⁵⁶⁷⁸⁹"
_FRACTIONS = "¼½¾⅐⅑⅒⅓⅔⅕⅖⅗⅘⅙⅚⅛⅜⅝⅞"
_SUP_NUMBER = re.compile(rf"[⁺⁻]?[{_SUP_DIGITS}]+")
_PROTECTED = re.compile(rf"({_SUP_NUMBER.pattern}|[{_FRACTIONS}]|(?<=\d)[₀-₉]+|(?<![₀-₉])[₀-₉]+(?=\d))")
_SUP_TAG = re.compile(r"<((?:jats:)?sup)>\s*([+\-−]?[0-9]+)\s*</\1>", re.I)
_TO_SUP = str.maketrans("0123456789+-−", _SUP_DIGITS + "⁺⁻⁻")
_CARET_EXPONENT = re.compile(r"(?<=\d)\^(?:\{([+\-−]?[0-9]+)\}|([+\-−]?[0-9]+))(?!\d|[.,]\d)")
_METRIC_POWER = re.compile(r"(?<![a-zμ])([dkcmnμup]?m)([²³])(?![a-z0-9⁰¹²³⁴⁵⁶⁷⁸⁹])", re.I)


def superscript_digits(value: str) -> str:
    """Display a numeric XML superscript without concatenating it to its base."""
    stripped = value.strip()
    return stripped.translate(_TO_SUP) if re.fullmatch(r"[+\-−]?[0-9]+", stripped) else value


def render_numeric_superscripts(text: str) -> str:
    return _SUP_TAG.sub(lambda m: superscript_digits(m[2]), text)


def normalize_scientific_text(text: str) -> str:
    """NFKC otherwise turns 10² into 102 and 1½ into 11⁄2."""
    # All protected runs contain a compatibility character that NFKC would change.
    if text.isascii() or unicodedata.is_normalized("NFKC", text):
        return text
    if not _PROTECTED.search(text):
        return unicodedata.normalize("NFKC", text)
    return "".join(piece if i % 2 else unicodedata.normalize("NFKC", piece)
                   for i, piece in enumerate(_PROTECTED.split(text)))


def comparison_powers(text: str) -> str:
    """Use explicit ^ notation for comparison only, without changing quotations."""
    return _SUP_NUMBER.sub(lambda m: "^" + unicodedata.normalize("NFKC", m[0]), text)


def normalize_search_text(text: str) -> str:
    """Search view only. Preserve powers and fractions, but allow cm2 for cm²."""
    text = normalize_scientific_text(text)
    if "^" in text:
        text = _CARET_EXPONENT.sub(lambda m: superscript_digits(m[1] or m[2]), text)
    if "²" in text or "³" in text:
        text = _METRIC_POWER.sub(lambda m: m[1] + ("2" if m[2] == "²" else "3"), text)
    return text


class QuantitySignal(str, Enum):
    """Lexical quantity signal, not a conclusion about the science."""

    NONE = "none"
    QUANTITATIVE = "quantitative"
    NEEDS_REVIEW = "needs_review"


_DECIMAL = r"(?:\d+(?:\.\d+)?|\.\d+)"
_EXPONENT = r"(?:[+−-]?\d+|\{\s*[+−-]?\d+\s*\}|\(\s*[+−-]?\d+\s*\))"
_POWER_TEN = rf"10\s*(?:\^\s*{_EXPONENT}|[⁺⁻]?[{_SUP_DIGITS}]+)"
_MULTIPLIER = rf"[×x*·⋅]\s*{_POWER_TEN}"
_VALUE_NUMBER = (
    rf"(?:(?:\d+\s+)?\d+\s*[/⁄]\s*\d+|(?:\d+\s*)?[{_FRACTIONS}]|{_POWER_TEN}|"
    rf"{_DECIMAL}(?:\(\d+\))?(?:[eE]\d+|\s*[eE]\s*[+−-]\s*\d+|\s*{_MULTIPLIER})?)"
)
_SIGNED = rf"(?:[+−-]\s*)?{_VALUE_NUMBER}"
_PLUS_MINUS = r"(?:±|\+\s*/\s*[-−])"
_ERROR = rf"{_PLUS_MINUS}\s*{_VALUE_NUMBER}"
_VALUE_WITH_ERROR = (
    rf"(?:\(\s*{_SIGNED}\s*{_ERROR}\s*\)(?:\s*{_MULTIPLIER})?|"
    rf"{_SIGNED}(?:\s*(?:{_ERROR}|\(\s*{_ERROR}\s*\)))?)"
)
_RANGE_SEP = r"(?:[-–—]|to|至|到)"
_VALUE_RANGE = rf"{_VALUE_WITH_ERROR}(?:\s*{_RANGE_SEP}\s*{_VALUE_WITH_ERROR})?"
_INVERSE = r"(?:(?:\^\s*)?[-−]\s*1|\^\s*\{\s*[-−]1\s*\}|⁻¹)"
_MASS = r"(?:kg|mg|μg|µg|ug|ng|g|mmol|mol)"
_RATIO_UNIT = rf"{_MASS}\s*(?:/\s*(?:mL|L|kg|g)|L\s*{_INVERSE})"
_REPEATED_UNIT = re.compile(
    rf"(?<![a-zA-Z])(?P<first>{_RATIO_UNIT})\s*{_ERROR}\s*(?P<second>{_RATIO_UNIT})(?![a-zA-Z0-9_])", re.I
)
_PERCENT_BASIS = r"(?:wt|vol|[wv])\s*[:/]\s*(?:wt|vol|[wv])(?![A-Za-z])"
_PERCENT_UNIT = (
    rf"(?:(?:(?:wt|vol)\.?\s*)?%(?:\s*(?:\({_PERCENT_BASIS}\)|{_PERCENT_BASIS}))?|"
    r"[‰‱]|个百分点|pct\.(?![A-Za-z0-9_])|"
    r"(?:percent(?:age\s+points?)?|per\s+cent)(?![A-Za-z0-9_]))"
)
_CHINESE_RATIO = (
    rf"[百千万]分之\s*(?:[负正]?[零〇一二两三四五六七八九十百千万]+"
    rf"(?:点[零〇一二三四五六七八九]+)?|{_VALUE_RANGE})"
)
_PERCENT_ERROR = rf"{_PERCENT_UNIT}\s*{_ERROR}\s*{_PERCENT_UNIT}"

# A card hint must be a literal substring, including a sign, uncertainty,
# power, comparison or repeated unit on a range. Never copy just an exponent.
_HINT_UNIT = rf"(?:{_RATIO_UNIT}(?![A-Za-z0-9_])|{_PERCENT_UNIT})"
VALUE_RE = re.compile(
    rf"{_CHINESE_RATIO}|(?<![A-Za-z0-9_.^−⁻/⁄])(?<!\d,)(?:(?:[<>]=|[<>≤≥≈~])\s*)?{_VALUE_WITH_ERROR}"
    rf"(?:\s*{_PERCENT_ERROR}|(?:\s*(?:{_HINT_UNIT}\s*)?{_RANGE_SEP}\s*{_VALUE_WITH_ERROR})?\s*{_HINT_UNIT})",
    re.I,
)


# Recognize common cross-disciplinary measurements on human-written claims.
# Preserve case for symbols. These cues neither convert units nor assign numbers to targets.
# The versioned card hints above have their own grammar. During review, read
# the original quotation, including comparisons, small signs and Word hyphens.
_REVIEW_RANGE_SEP = rf"(?:{_RANGE_SEP}|[‐‑‒])"
_REVIEW_RANGE = rf"{_VALUE_WITH_ERROR}(?:\s*{_REVIEW_RANGE_SEP}\s*{_VALUE_WITH_ERROR})?"
_RELATION_SYMBOLS = "<>≤≥≈≠≦≧≪≫≲≳≃≅∼≮≯≰≱≉⩽⩾"
_RELATION = rf"(?:[!~<>]=|<>|[=<>]\u0338|[{_RELATION_SYMBOLS}])"
_COMPARISON = rf"(?:{_RELATION}|~)"
_OPERATOR_START = rf"(?<![0-9_.^−⁻/⁄+~{_RELATION_SYMBOLS}\u0338-])(?<!\d,)"
_NUMBER_START = rf"(?<![A-Za-z]){_OPERATOR_START}"
_SMALL_SIGNS = str.maketrans("﹢﹣﹤﹥﹦", "+-<>=")
_SIGN_GAP = re.compile(rf"(?<=[+−~{_RELATION_SYMBOLS}\u0338=-])\s*\u200b[\s\u200b]*")
_INVISIBLE_GAP = r"\s*\u200b[\s\u200b]*"
_BROKEN_NUMBER = re.compile(
    rf"(?<=\d)(?:{_INVISIBLE_GAP}(?:\.[\s\u200b]*)?|\.{_INVISIBLE_GAP}|\s*[eE]\s*[‐‑‒–—]\s*)(?=\d)|"
    rf"(?<![A-Za-z0-9_.]){_DECIMAL}\s*[~∼]\s*(?=\.?\d)"
)
_DETACHED_SIGN = re.compile(rf"(?:[{_RELATION_SYMBOLS}\u0338~+−-]|[!<>~]=)\s*$")


def _review_pattern(pattern: str) -> Callable[[], re.Pattern[str]]:
    """Compile a fixed review pattern once, even when workers start together."""
    lock = Lock()
    compiled = None

    def get() -> re.Pattern[str]:
        nonlocal compiled
        if compiled is None:
            with lock:
                if compiled is None:
                    compiled = re.compile(pattern, re.I)
        return compiled

    return get


_PHYSICAL_UNIT = (
    r"(?-i:(?:[fpnμµumkMGT]?(?:W|V|Hz|J|A|Ω|eV)|[fpnμµum]s|s|min|h|dBm?|[kmMG]?Pa|"
    r"(?:k|c|m|µ|μ|u|n|p)?m(?:[²³]|[23]|\^[23])?|[μµum]?L|K|ppm|℃|°(?:\s*[CF])?|"
    r"毫秒|微秒|纳秒|秒|分钟|小时|摄氏度|赫兹|千赫|兆赫|吉赫|分贝|毫瓦|瓦特|毫伏|伏特|"
    r"纳米|微米|毫米|厘米|千米|毫升|微升|开尔文|欧姆|毫安|安培|电子伏特))"
)
_ENGINEERING_UNIT = (
    r"(?:nm\s*/\s*(?:min|s|cycle|循环)|[ÅÅ]\s*/\s*(?:min|s|cycle)|"
    r"[uμµ]m\s*/\s*(?:h|min)|[ÅÅ]|wph|片\s*/\s*(?:小时|h|批)|英寸|腔室|腔|LPM|(?-i:M))"
)
_MEASURE_UNIT = (
    rf"(?:{_ENGINEERING_UNIT}|{_RATIO_UNIT}|[mμµunp]M|{_PERCENT_UNIT}|{_PHYSICAL_UNIT})"
)
_UNIT_END = r"(?:(?![A-Za-z0-9_Ωμµ])|(?<=%)(?=CI\b))"
_KNOWN_QUANTITY_UNIT = rf"(?:{_PERCENT_ERROR}|{_MEASURE_UNIT})"
_known_quantity = _review_pattern(
    rf"{_CHINESE_RATIO}|(?<![A-Za-z0-9_.]){_REVIEW_RANGE}\s*{_KNOWN_QUANTITY_UNIT}{_UNIT_END}"
)
_REPEATED_REVIEW_UNIT = re.compile(
    rf"(?<![a-zA-Z])(?P<first>{_MEASURE_UNIT})\s*{_ERROR}\s*(?P<second>{_MEASURE_UNIT}){_UNIT_END}", re.I
)
# A following power changes dimensions. A plain h, for instance, cannot
# satisfy h⁻¹. Retain unhandled forms for review without changing card hints.
_POWER_SUFFIX = re.compile(
    rf"\s*(?:[⁺⁻]?[{_SUP_DIGITS}]|\^\s*[\(\{{]?\s*[-+−]?\s*\d|"
    rf"[−-]\s*1(?!\d|\.\d|\s*{_MEASURE_UNIT}{_UNIT_END}))", re.I
)
_STAT_PREFIX = rf"(?<![A-Za-z0-9_])(?:p(?:[- ]?value|\s+for\s+trend)?|n|r(?:²|\^2)?)\s*(?:{_RELATION}|=)\s*"
_STATISTIC = re.compile(rf"{_STAT_PREFIX}{_SIGNED}(?![A-Za-z0-9_])", re.I)
_STAT_COMMA = re.compile(rf"{_STAT_PREFIX}[+−-]?\d+,\d", re.I)
_RATIO = re.compile(rf"(?<![A-Za-z0-9_.]){_DECIMAL}\s*:\s*{_DECIMAL}(?![A-Za-z0-9_:]|\.\d)")
_LITERAL_CONTINUATION = re.compile(
    rf"[.,]\d|\s*(?:{_REVIEW_RANGE_SEP}\s*[+−-]?\s*\.?\d|{_MEASURE_UNIT}{_UNIT_END}|[/⁄]\s*\d)", re.I
)
_LITERAL_ENDPOINT = re.compile(rf"\d\s*{_RANGE_SEP}\s*$", re.I)
_RATIO_ENDPOINT = re.compile(r"\d\s*[‐‑‒]\s*$")
_SPLIT_EXPONENT = re.compile(rf"(?<![\d.]){_DECIMAL}\s+[eE]\s*\d+\s*{_KNOWN_QUANTITY_UNIT}{_UNIT_END}")
SCORE_METRICS = {
    "accuracy": r"(?<![A-Za-z])accuracy(?![A-Za-z])|准确率",
    "precision": r"(?<![A-Za-z])precision(?![A-Za-z])|精确率|查准率",
    "recall": r"(?<![A-Za-z])recall(?![A-Za-z])|召回率|查全率",
    "f1": r"(?<![A-Za-z0-9])F1(?:[- ]score|分数|值)?(?![A-Za-z0-9])",
    "roc_auc": r"(?<![A-Za-z])(?:AUROC|ROC[- ]?AUC)(?![A-Za-z])",
    "pr_auc": r"(?<![A-Za-z])(?:AUPRC|PR[- ]?AUC)(?![A-Za-z])",
    "auc": r"(?<![A-Za-z])(?<!ROC )(?<!ROC-)(?<!PR )(?<!PR-)AUC(?![A-Za-z])",
    "mae": r"(?<![A-Za-z])MAE(?![A-Za-z])|平均绝对误差",
    "rmse": r"(?<![A-Za-z])RMSE(?![A-Za-z])|均方根误差",
    "mse": r"(?<![A-Za-z])MSE(?![A-Za-z])|均方误差",
    "iou": r"(?<![A-Za-z])IoU(?![A-Za-z])|交并比",
}
# Only accept a score attached to a named metric. Do not reinterpret a
# percentage, a model/year label, or the first operand of an incomplete error.
_SCORE_NAME = rf"(?:{'|'.join(SCORE_METRICS.values())})"
_SCORE_PREFIX = rf"{_SCORE_NAME}(?:\s*(?:of|is|was|为|达到?|=|:))?\s*"
_SCORE_NUMBER = rf"(?:{_COMPARISON}\s*)?{_REVIEW_RANGE}"
_score = _review_pattern(
    rf"{_SCORE_PREFIX}(?P<score>{_SCORE_NUMBER})"
    rf"(?![0-9A-Za-z_]|[.,][\d{_SUP_DIGITS}]|\s*(?:{_MEASURE_UNIT}{_UNIT_END}|{_PLUS_MINUS}|[/⁄]|{_REVIEW_RANGE_SEP}\s*\d))",
)
_score_after = _review_pattern(rf"{_NUMBER_START}(?P<score>{_SCORE_NUMBER})\s+{_SCORE_NAME}")
_SUSPECT_SCORE = re.compile(rf"{_SCORE_PREFIX}{_COMPARISON}?\s*[+−-]?(?:\d*[.]\d+|\d+,\d+)", re.I)


def _scores(text: str):
    if "." not in text and "=" not in text:
        return
    for match in _score().finditer(text):
        if "." in match["score"] or match["score"].strip() in {"0", "1"}:
            yield match
    if "." in text and any(ch.isspace() for ch in text):
        for match in _score_after().finditer(text):
            if "." in match["score"] and not _BROKEN_PREFIX.search(text[max(match.start() - 48, 0):match.start()]):
                yield match
_LABEL = re.compile(
    r"(?:\b(?:fig(?:ure)?|panel|table)\.?|图|表)\s*\d+\s*(?-i:[A-Z])(?![A-Za-z0-9_])|"
    r"\b(?:"
    r"(?:in|during|since|the|early|late)\s+(?:the\s+)?(?:19|20)\d0s|"
    r"(?:model|series)\s+[A-Za-z][A-Za-z0-9-]{0,36}-\d+[A-Z])\b",
    re.I,
)
_FOLD_QUANTITY_RE = re.compile(
    rf"(?<![A-Za-z0-9_.]){_VALUE_NUMBER}\s*[-–—‐‑]?\s*(?:folds?|倍)(?![A-Za-z0-9_])", re.I
)
_NUMBER_TOKEN_RE = re.compile(rf"(?<![A-Za-z0-9_.]){_VALUE_NUMBER}(?![A-Za-z0-9_])", re.I)
_unknown_unit = _review_pattern(
    rf"(?<![A-Za-z0-9_.]){_VALUE_RANGE}\s*(?:arbitrary\s+units?|units?|AU|U/L|"
    r"CFU(?:/[A-Za-z0-9]+)?|PFU(?:/[A-Za-z0-9]+)?|IU(?:/[A-Za-z0-9]+)?|"
    r"[A-Za-zμµ]{1,8}\s*/\s*[A-Za-zμµ0-9]{1,8})(?![A-Za-z0-9_])",
)
_bare_unit = _review_pattern(
    rf"(?<![A-Za-z0-9_.]){_VALUE_RANGE}\s*(?:kg|mg|μg|µg|ug|ng|g|mmol|mol)(?!\s*/)(?![A-Za-z0-9_])"
)
_COMMA_NUMBER = re.compile(
    rf"(?<![A-Za-z0-9_.])\d+(?:,\d+)+(?:\.\d+)?\s*{_KNOWN_QUANTITY_UNIT}(?![A-Za-z0-9_])", re.I
)
_COMPOUND_TAIL = re.compile(
    rf"\s*(?:{_PLUS_MINUS}|[/⁄]\s*[A-Za-zµμΩ]|[·⋅]\s*(?:h|min|s|d)(?![A-Za-z])|"
    r"(?:[·⋅]\s*)?[A-Za-zμµΩ]{1,8}\s*(?:\^?\{?[-−]\d|⁻[¹²³]))"
)
_AMBIGUOUS_PAREN = re.compile(
    rf"(?<![\d.]){_DECIMAL}\s*\(\s*(?:\d*\.\d+|[+−-]\s*{_DECIMAL})\s*\)"
    rf"\s*{_KNOWN_QUANTITY_UNIT}(?![A-Za-z0-9_])", re.I
)
_UNCLEAR_PRODUCT = re.compile(
    rf"(?<![A-Za-z0-9_.]){_DECIMAL}\s*[x×*·⋅]\s*{_DECIMAL}(?:\s*[−+-]\s*\d+)?\s*"
    rf"{_KNOWN_QUANTITY_UNIT}(?![A-Za-z0-9_])", re.I
)
_BROKEN_PREFIX = re.compile(rf"(?:[\d)]\s*[eE×xX*^·⋅]|{_PLUS_MINUS}|\+\s*/|[\^×⁄])\s*$")
_RANGE_TAIL = re.compile(rf"{_HINT_UNIT}\s*{_RANGE_SEP}\s*$", re.I)
_GROUPED_DIGITS = re.compile(r"\d{3}(?!\d)")
_MEASUREMENT_CONTEXT_RE = re.compile(
    r"\b(?:titer|titre|yield|productivity|concentration|conversion|"
    r"specific\s+(?:activity|productivity)|content|value|rate)\b|"
    r"产量|效价|收率|得率|浓度|含量|比活性|产率",
    re.I,
)
_IDENTIFIER_NUMBER_RE = re.compile(
    r"\b(?:(?:in|during|published\s+in)\s+"
    r"(?:19|20)\d{2}(?:(?:\s*(?:,|and|or|to|[-–—‐‑])\s*)(?:19|20)\d{2})*|"
    r"K[-‐‑]12|MG1655|ilv2)\b",
    re.I,
)
_FULLWIDTH_ASCII = {code: code - 0xFEE0 for code in range(0xFF01, 0xFF5F)} | {0x3000: ord(" ")}
_NUMERAL = re.compile(rf"\d|[{_FRACTIONS}]|[百千万]分之")
_WIDTH_CHANGE = re.compile(r"[！-～　]")
_HINT_MARKER = re.compile(r"[/％%‰‱]|[百千万]分之|个百分点|pct\.|per(?:cent|\s+cent)|[gl]\s*l", re.I)
_HAS_PRODUCT = re.compile(r"[×*·⋅]|\d\s*[xX]")


def _comparable(text: str, *, review: bool = False) -> str:
    # Single-character translation only. Match coordinates must still address
    # the original sentence when it contains mixed-width numbers or units.
    if not text.isascii() and _WIDTH_CHANGE.search(text):
        text = text.translate(_FULLWIDTH_ASCII)
    if review and not text.isascii():
        if re.search("[﹢-﹦]", text):
            text = text.translate(_SMALL_SIGNS)
        if "\u200b" in text:
            text = _SIGN_GAP.sub(lambda m: m[0].replace("\u200b", " "), text)
    if "±" in text or ("+" in text and "/" in text):
        # Mask only a byte-for-byte identical repeated unit in the matching
        # view. Keep the original offsets and spelling in the evidence.
        def mask_unit(m: re.Match) -> str:
            first = m["first"]
            return (" " * len(first) + m[0][len(first):]) if first == m["second"] else m[0]
        pattern = _REPEATED_REVIEW_UNIT if review else _REPEATED_UNIT
        text = pattern.sub(mask_unit, text)
    return text


def _incomplete(match: re.Match, *, hint: bool = False) -> bool:
    """Suppress a detached operand, a final thousands group or a partial unit."""
    text, pos = match.string, match.start()
    start = max(0, pos - 48)
    before = text[start:pos]
    # A hyphen following an unparsed first endpoint can be read as a
    # negative sign. Do not quote only the last endpoint of that range.
    if hint and _RANGE_TAIL.search(text, start, pos + int(text[pos] == "-")):
        return True
    return bool(_COMPOUND_TAIL.match(text, match.end()) or _BROKEN_PREFIX.search(before)
                or (before.endswith("+") and re.search(r"(?<![A-Za-z0-9_])\d+\+\Z", before))
                or (_GROUPED_DIGITS.match(text, pos) and re.search(r"\d,?\s+$", before)))


def _partial_literal(match: re.Match) -> bool:
    """A statistic or ratio must not stand in for a longer quantity or a range endpoint."""
    before = match.string[max(0, match.start() - 48):match.start()]
    return bool(_LITERAL_CONTINUATION.match(match.string, match.end())
                or _LITERAL_ENDPOINT.search(before)
                or (match[0][0].isdigit() and _RATIO_ENDPOINT.search(before)))


def quantity_candidates(text: str) -> list[str]:
    """Extract only complete hints and preserve original full-width characters."""
    if not _NUMERAL.search(text):
        return []
    comparable = _comparable(text)
    if not _HINT_MARKER.search(comparable):
        return []
    unclear = (_Covered(m.span() for m in _UNCLEAR_PRODUCT.finditer(comparable))
               if _HAS_PRODUCT.search(comparable) else None)
    return [text[m.start():m.end()] for m in VALUE_RE.finditer(comparable)
            if not (unclear and unclear.overlaps(m)) and not _incomplete(m, hint=True)]


# Review-time detection is broader than the versioned card hints. Always
# re-read the actual quote, never trust an imported list of candidate numbers.
_REVIEW_UNIT = (
    rf"(?:{_MEASURE_UNIT}|(?:[-‐‑–—]\s*)?folds?|倍){_UNIT_END}"
)
# A Word hyphen between two complete measurements may separate unrelated
# results. Join them only if both units are identical, including symbol case.
_AFTER_UNIT = rf"(?:{_RANGE_SEP}|[‐‑‒](?=\s*{_VALUE_WITH_ERROR}\s*(?-i:(?P=first_unit)){_UNIT_END}))"
_reading = _review_pattern(
    rf"(?P<literal>{_CHINESE_RATIO}|{_STATISTIC.pattern}|{_RATIO.pattern})|"
    rf"(?P<value>{_OPERATOR_START}(?:{_COMPARISON}\s*|(?<![A-Za-z])){_VALUE_WITH_ERROR}"
    rf"(?:\s*(?:(?P<first_unit>{_REVIEW_UNIT})\s*{_AFTER_UNIT}|{_REVIEW_RANGE_SEP})\s*{_VALUE_WITH_ERROR})?)"
    rf"\s*(?P<unit>{_REVIEW_UNIT})",
)


def reading_key(value: str, unit: str) -> tuple[str, str]:
    """Permit typography changes only. Do not convert units or ignore SI case."""
    def compact(text: str) -> str:
        view = normalize_scientific_text(text).strip().replace("−", "-")
        view = re.sub(r"[\s\u200b]+", " ", view)
        # In particular, 8 2.1 cannot become 82.1.
        return re.sub(r"(?<!\d) | (?!\d)", "", view)

    symbol = compact(unit)
    if re.fullmatch(r"[-‐‑–—]folds?", symbol, re.I):
        symbol = symbol[1:]
    return compact(value), symbol


@dataclass(frozen=True, slots=True)
class Reading:
    text: str
    start: int
    end: int
    key: tuple[str, str]


def readings(text: str) -> list[Reading]:
    """Return whole readings and their original character offsets, never a suffix."""
    if not _NUMERAL.search(text):
        return []
    view = _comparable(text, review=True)
    if "~" in view or (not view.isascii() and re.search("[\u200b‐‑‒–—∼]", view)):
        # Do not lift a partial decimal, exponent or tilde range out of context.
        # An underscore prevents a numeric boundary on both sides without
        # concatenating digits or moving any source offsets.
        view = _BROKEN_NUMBER.sub(lambda m: "_" * len(m[0]), view)
    labels = _Covered(m.span() for m in _LABEL.finditer(view))
    unclear = _Covered(m.span() for m in _UNCLEAR_PRODUCT.finditer(view)) if _HAS_PRODUCT.search(view) else None
    result = []
    for match in _reading().finditer(view):
        if (labels.contains(match) or (unclear and unclear.overlaps(match))
                or _DETACHED_SIGN.search(view, max(0, match.start() - 48), match.start())
                or _incomplete(match, hint=True) or _POWER_SUFFIX.match(view, match.end())):
            continue
        start, end = match.span()
        raw = text[start:end]
        # Statistics and ratios retain the operator and both operands.
        if match["literal"] is not None:
            if _partial_literal(match):
                continue
            key = reading_key(raw, "")
        else:
            value = match["value"]
            if match["first_unit"] == match["unit"]:
                # Only omit a repeated, identical symbol in the comparison key.
                # Offsets still cover both units in the unmodified quotation.
                value = view[start:match.start("first_unit")] + view[match.end("first_unit"):match.end("value")]
            key = reading_key(value, match["unit"])
        result.append(Reading(raw, start, end, key))
    occupied = _Covered((r.start, r.end) for r in result) if result else None
    seen = set()
    for match in _scores(view):
        start, end = match.span("score")
        if ((start, end) not in seen and not (occupied and occupied.covers(start, end))
                and not _incomplete(match) and not _POWER_SUFFIX.match(view, end)):
            result.append(Reading(text[start:end], start, end, reading_key(match["score"], "")))
            seen.add((start, end))
    if len(result) > 1:
        result.sort(key=lambda r: r.start)
    return result


class _Covered:
    """Index intervals by start to avoid rescanning all quantities for every cue."""

    def __init__(self, spans: Iterable[tuple[int, int]]):
        self.starts = []
        self.ends = []
        for start, end in sorted(spans):
            self.starts.append(start)
            self.ends.append(max(end, self.ends[-1]) if self.ends else end)

    def contains(self, match: re.Match) -> bool:
        return self.covers(*match.span())

    def covers(self, start: int, end: int) -> bool:
        index = bisect_right(self.starts, start) - 1
        return index >= 0 and self.ends[index] >= end

    def overlaps(self, match: re.Match) -> bool:
        index = bisect_right(self.starts, match.end() - 1) - 1
        return index >= 0 and self.ends[index] > match.start()


def _has_unconsumed_match(pattern: re.Pattern, text: str, consumed: _Covered) -> bool:
    return any(not consumed.contains(match) for match in pattern.finditer(text))


def classify_quantity_signal(text: str) -> QuantitySignal:
    """Classify bounded quantity cues across the whole claim text.

    Known mass/concentration and physical units, percentages, fold changes,
    and Chinese 倍 expressions are quantitative. Suspicious-unit patterns or a
    bare number in the limited window around a listed measurement term need
    review. Unlisted words beside numbers are not exhaustively recognized.
    Other text has no detected quantity signal. These lexical rules do not
    assess scientific truth, unit attribution, or comparability.
    """
    if not _NUMERAL.search(text):
        return QuantitySignal.NONE
    normalized = _comparable(text, review=True)
    if "<" in normalized and ">" in normalized:
        normalized = render_numeric_superscripts(normalized)
    if (("," in normalized and (_COMMA_NUMBER.search(normalized) or _STAT_COMMA.search(normalized)))
            or (("e" in normalized or "E" in normalized) and _SPLIT_EXPONENT.search(normalized))
            or ("(" in normalized and _AMBIGUOUS_PAREN.search(normalized))
            or (_HAS_PRODUCT.search(normalized) and _UNCLEAR_PRODUCT.search(normalized))):
        return QuantitySignal.NEEDS_REVIEW
    labels = _Covered(m.span() for m in _LABEL.finditer(normalized))
    known_matches = [m for m in _known_quantity().finditer(normalized) if not labels.contains(m)]
    known_matches.extend(_FOLD_QUANTITY_RE.finditer(normalized))
    for pattern in (_STATISTIC, _RATIO):
        for literal in pattern.finditer(normalized):
            if _partial_literal(literal):
                return QuantitySignal.NEEDS_REVIEW
            known_matches.append(literal)
    known_matches.extend(_scores(normalized))
    if any(_incomplete(match) or _POWER_SUFFIX.match(normalized, match.end()) for match in known_matches):
        return QuantitySignal.NEEDS_REVIEW
    consumed_spans = _Covered(match.span() for match in known_matches)
    if ("." in normalized or "," in normalized) and any(
            not consumed_spans.covers(m.end() - 1, m.end()) for m in _SUSPECT_SCORE.finditer(normalized)):
        return QuantitySignal.NEEDS_REVIEW
    if (_has_unconsumed_match(_unknown_unit(), normalized, consumed_spans)
            or _has_unconsumed_match(_bare_unit(), normalized, consumed_spans)):
        return QuantitySignal.NEEDS_REVIEW
    identifier_spans = _Covered(match.span() for match in _IDENTIFIER_NUMBER_RE.finditer(normalized))
    for cue in _MEASUREMENT_CONTEXT_RE.finditer(normalized):
        start = max(0, cue.start() - 36)
        end = min(len(normalized), cue.end() + 36)
        for number in _NUMBER_TOKEN_RE.finditer(normalized, start, end):
            if consumed_spans.contains(number) or identifier_spans.contains(number) or labels.contains(number):
                continue
            return QuantitySignal.NEEDS_REVIEW
    return QuantitySignal.QUANTITATIVE if known_matches else QuantitySignal.NONE
