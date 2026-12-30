"""Deterministic claim checks. A text match is not a judgement of scientific support."""
from __future__ import annotations

import hashlib
import json
import re
from bisect import bisect_left, bisect_right
from collections import Counter
from collections.abc import Callable
from functools import lru_cache

from .core import PAGE_MARKER_RE
from .quantities import SCORE_METRICS, Reading, normalize_scientific_text, reading_key, readings

_Reader = Callable[[str], list[Reading]]
_PageCuts = tuple[set[int], set[int]]


def claim_id(record_hash: str, claim: dict) -> str:
    """Bind the author-supplied content and current card IDs, not row numbers or generated checks."""
    payload = {key: claim[key] for key in ("kind", "text", "context", "attribution") if key in claim}
    payload.update(record_hash=record_hash, evidence_ids=sorted(claim["evidence_ids"]))
    raw = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]


ISSUE_TEXT = {
    "uncertainty_mismatch": "标准差和标准误不对应，请对照原句核实该读数的统计量",
    "extremum_mismatch": "最高值和最低值不对应，请对照原句核实读数、分组和时间点",
    "statistic_mismatch": "均值和中位数不对应，请对照原句核实该读数使用的统计量",
    "confidence_role_mismatch": "核实百分数表示的是指标读数、置信区间的水平还是置信度，保留原句中紧邻的说明",
    "ambiguous_quantity": "检查疑似不完整的数值、计量单位或科学计数法",
    "page_split_reading": "读数在换页处可能被截断，请对照相邻两页核实符号、数值和单位",
    "context_value_or_unit_not_in_claim": "结论未写出所填的完整数值和单位，核对正负号、范围与误差",
    "context_value_or_unit_not_in_quote": "同一条原文读数中找不到所填数值和单位",
    "numeric_hint_not_in_evidence_quote": "结论中的读数与所引原文不一致",
    "ambiguous_attribution": "有多组可能混淆的读数，请指明对象和原文片段",
    "invalid_attribution": "请用本条结论所引的证据卡和原句中唯一、完整的片段定位对象",
    "subject_or_condition_mismatch": "对象、组别、指标、变化方向或条件不对应，回查结论和原句",
    "unverified_qualifier": "原句未明确给出结论中的指标、组别、数据集划分或变化方式",
    "unlinked_condition": "主要读数和其他读数分散在不同证据中，请拆开核对",
}
_UNSPECIFIED = {"not_reported", "not_applicable", "not_checked", "source_unavailable"}
_LITERAL_FIELDS = ("subject", "group", "model", "dataset", "split", "condition", "metric_name")
_CONTEXT_FIELDS = (
    "product", "host", "strain", "intervention", "comparator", "cultivation", "medium", "time", "scale",
    "target_material", "protected_material", "composition", "chemistry", "temperature", "duration", "geometry",
)
CHECKED_CONTEXT_FIELDS = (*_LITERAL_FIELDS, *_CONTEXT_FIELDS)
# Explicit labels only. Do not infer ownership from word distance, especially
# when the label is missing or there are several possible owners.
_NAME = r"(?:[A-Z0-9][A-Za-z0-9_-]{0,35}|[a-z]|[a-z]{1,18}[-_]?\d{1,6})"
_WHOLE_NAME = rf"{_NAME}(?![A-Za-z0-9_%]|\.\d)"
# A statistic or score after an existing name is not another owner.
_STAT_TERM = (r"(?i:R(?:²|\^?2)(?!\d)|[PQCTFZR][- \t]*(?:值|统计量|分数|检验"
              r"|(?:value|statistic|score|test)(?![a-z])))")
_SECOND_NAME = rf"(?!{_STAT_TERM}|(?i:{'|'.join(SCORE_METRICS.values())})){_WHOLE_NAME}"
_EN_ROLE = r"(?i:models?|groups?|data[ -]?sets?|device|sample|sensor|strain|condition)"
_ZH_ROLE = r"(?:模型|数据集|设备|样品|传感器|菌株|条件|组别|组)"
_ZH_JOIN = r"\s*(?:[-_:]\s*)?"
_ZH_LABEL = re.compile(_ZH_ROLE)
_LABEL = re.compile(
    # In "groups: Group A" the second Group introduces A. Hyphenated
    # or underscored identifiers such as "Model Group-A" stay intact.
    rf"(?:(?<![A-Za-z0-9_])(?P<en>{_EN_ROLE})(?:\s*[-_:]\s*|\s+)"
    rf"(?!{_EN_ROLE}(?:\s+|:\s*){_SECOND_NAME})"
    rf"|(?P<zh>{_ZH_ROLE}){_ZH_JOIN})"
    rf"(?P<name>{_WHOLE_NAME})"
    # A title in "Results\n模型A" is not a name ending with 模型.
    rf"|(?<![A-Za-z0-9_])(?!(?i:results|abstract|discussion)\s+{_ZH_ROLE}{_ZH_JOIN}{_SECOND_NAME})"
    rf"(?P<prefix>{_NAME})\s*(?P<suffix>组(?!别{_ZH_JOIN}{_WHOLE_NAME})|模型|数据集|设备|样品|传感器|菌株)"
)
_CODE = re.compile(r"(?<![A-Za-z0-9_])(?:[A-Za-z]{2,20}[-_]?\d{1,6})(?:[-_.][A-Za-z0-9]{1,12})?(?![A-Za-z0-9_])")
_OWNER_JOIN = r"\s*(?:[，,、&/]|与|及|和|或|\b(?i:and|or|versus)\b)\s*"
# In "Model A, F1-score ..." the second token names a metric. Similarly,
# "N = 50" starts a statistic, not a second model or group.
_SHORT_NAME = r"(?!(?:F1|R[2²])(?!\d)|[NPR]\s*[=<>≤≥])[A-Z]\d{0,3}"
_OVERLAP_NAME = re.compile(rf"{_ZH_JOIN}(?!{_STAT_TERM})({_SHORT_NAME})(?![A-Za-z0-9_%-]|\s*[=<>≤≥:])")
_NEXT_OWNER = re.compile(rf"{_OWNER_JOIN}({_SHORT_NAME})(?![A-Za-z0-9_%])")
_PREV_OWNER = re.compile(rf"(?<![A-Za-z0-9_])({_SHORT_NAME}){_OWNER_JOIN}$")
_OWNER = (rf"(?:(?:(?i:models?|groups?)\s+|(?:模型|组别)\s*)?{_SHORT_NAME}(?:组|模型)?"
          r"|(?i:(?:control|treatment)\s+(?:group|arm))|对照组|处理组|实验组)")
_JOINT_OWNERS = re.compile(rf"(?<![A-Za-z0-9_°]){_OWNER}(?:{_OWNER_JOIN}{_OWNER})+(?![A-Za-z0-9_])")
_REPORT_JOIN = re.compile(r"\s*(?:[，,、&]|与|及|和|\b(?i:and|versus)\b)\s*")
_NAMED_REPORT = re.compile(
    rf"(?P<owner>(?P<kind>(?i:model|group)(?=\s)|模型|组别)\s*(?P<name>{_SHORT_NAME}))"
    r"(?:\s+(?i:measured|reported|recorded|required|needed|drew|used)\s+|\s*(?:测得|实测|记录为|需要)\s*)"
)
_ACTOR = re.compile(rf"(?<![A-Za-z0-9_-])(?:([A-Z]){_OWNER_JOIN})?"
                    r"([A-Z])\s+(?i:achieved|scored|reached|obtained|yielded)\b")
_ARM_TARGET = rf"(?:group\b|arm\b|{'|'.join(SCORE_METRICS.values())})"
# Consume the full negation before considering a shorter positive suffix.
_NEGATED_RESULT = r"(?:not|never|fail(?:ed|s)? to)"
_NOT_ZH = r"(?:未[能曾]?|没(?:有)?能?)"
_CHANGE_NEGATION = rf"(?:\b(?:{_NEGATED_RESULT}|no|without|cannot|can['’]t|unable to)\b|{_NOT_ZH}|不能|无法|不)"
_OUTER_NEGATION = re.compile(rf"(?:{_CHANGE_NEGATION}|并非|不是)\s*$", re.I)
_DEGREE = (r"(?:\b(?:(?:statistically )?significant(?:ly)?|substantial(?:ly)?|clear(?:ly)?"
           r"|measurabl[ey]|reliably)\b|显著|明显)")
# Look immediately before either "improved by 5%" or "5% improvement".
_CHANGE_PREFIX = re.compile(
    rf"(?:(?P<negated>{_CHANGE_NEGATION})(?: (?:be|been)|\s*(?P<action>\b(?:achieve|obtain|report)\b|报告))?"
    r"(?: an?| any)?)?"
    rf"\s*(?P<degree>{_DEGREE})?\s*$", re.I
)
# Preserve unfamiliar wording in a short negated noun phrase verbatim.
# Do not reach across a clause to borrow another result's negation.
_NOUN_DENIAL = re.compile(
    rf"{_CHANGE_NEGATION}(?:(?:,(?= {_DEGREE}))? (?!and\b|or\b|but\b|yet\b|with\b|then\b|while\b)"
    r"[a-z]+(?:-[a-z]+)*){1,4}\s*$", re.I
)
_CHANGE_BEFORE = re.compile(
    r"(?:(?P<up>\b(?:increase[ds]?|rose|ris(?:es?|en)|grew|gain(?:ed|s)?)\b|上升|增加|增长|提高|提升|升高|升(?=[至到]))"
    r"|(?P<improvement>\bimprove(?:[ds]|ment)?\b|改善)"
    r"|\b(?:decrease[ds]?|decline[ds]?|fell|fall(?:en|s)?|drop(?:ped|s)?|reduction|reduced)\b"
    r"|下降|减少|降低|降(?=[至到]))"
    rf"(?:\s*(?P<degree>{_DEGREE}))?"
    r"(?:\s*(?:(?P<delta>by\b|of\b|了)|(?P<endpoint>to\b|到|至)))?\s*$", re.I
)
_CHANGE_AFTER = re.compile(
    r"^\s+(?:(?P<up>increase|rise|gain|higher)|(?P<improvement>improvement)"
    r"|decrease|decline|drop|reduction|lower)\b", re.I
)
# Limit comparisons to the words immediately before the specified reading.
# No inference about whether a metric such as loss should go up or down.
_CONTRACTION = re.compile(r"\b(?:is|are|was|were|do|does|did|has|have|had|could|would)n['’]t\b", re.I)
_STATEMENT_BREAK = re.compile(r"[;；。？?]|[!！](?![=＝])|(?<!\b[a-z]\.[a-z])(?<!\bfig)\.(?=\s|$)", re.I)
_STATEMENT_CUE = re.compile(
    r"(?P<initial>\b(?-i:IF)(?=\s)|倘若|若(?!干)|假设(?![\"'’”」』]?\s*检验)|并非)"
    r"|\b(?:if|unless|suppose\s+that|assuming\s+that|provided\s+that"
    r"|it\s+(?:is|was)\s+(?:false|incorrect|untrue|not\s+(?:true|the\s+case))\s+that"
    r"|the\s+rejected\s+hypothesis\s+(?:stated|was)\s+that)(?=[\s,，])"
    r"|如果|假如", re.I
)
_LIMIT = re.compile(
    rf"(?:(?P<negated>\b(?:not|never|{_NEGATED_RESULT} reach(?:ed|ing)?)|不为|不是|不等于|并非|{_NOT_ZH}达到?)"
    r"|(?P<maximum>\b(?:at most|up to|(?:no|not) (?:more|higher|greater) than|not above|not over)"
    rf"|\b{_NEGATED_RESULT} exceed(?:s|ed|ing)?|[至最]多为?|(?:不|{_NOT_ZH})(?:超过|高于|大于|多于))"
    r"|(?P<minimum>\b(?:at least|(?:no|not) (?:less|lower|smaller) than|not below|not under)"
    rf"|[至最]少为?|(?:不|{_NOT_ZH})(?:低于|少于|小于))"
    r"|(?P<less>\b(?:(?:less|lower|smaller) than|below|under|not at least)|少于|低于|小于)"
    r"|(?P<more>\b(?:(?:more|higher|greater) than|above|over|not at most|exceed(?:s|ed|ing)?)|多于|大于|高于|超过了?)"
    r"|(?P<approximate>\b(?:approximately|about|roughly)|大?约为?))\s*$", re.I
)
# "or more precisely" and "or higher sensitivity" start other phrases.
# Require a boundary or a condition after the English bound.
_PAUSE = r"\s*(?:\Z|[.,;:!?，。；：！？、)\]）】”’])"
# Look past a single paired note only after an explicit bound. The next
# word still distinguishes "or higher (validation) than" from a threshold.
_NOTE_TEXT = r"[^()（）\[\]【】]*"
_BOUND_NOTE = rf"(?:\s*(?:\({_NOTE_TEXT}\)|（{_NOTE_TEXT}）|\[{_NOTE_TEXT}\]|【{_NOTE_TEXT}】))?"
_BOUND_END = rf"(?={_BOUND_NOTE}(?:{_PAUSE}|\s+(?:on|in|for|at|with|during|across|when|if|under)\b))"
# Avoid directional uses such as 左右两侧 and phrases such as 以上述方法.
_ZH_BOUND_END = rf"(?={_BOUND_NOTE}(?:{_PAUSE}|\s*[的时者且并或和与则才后为算属可应]))"
_LIMIT_AFTER = re.compile(
    rf"(?P<minimum>\s*以上{_ZH_BOUND_END}|\s+or\s+(?:higher|above|greater|more){_BOUND_END})"
    rf"|(?P<maximum>\s*以下{_ZH_BOUND_END}|\s+or\s+(?:lower|below|fewer|less){_BOUND_END})"
    rf"|(?P<above_reference>\s+or\s+(?:higher|greater|more){_BOUND_NOTE}\s+than\b)"
    rf"|(?P<below_reference>\s+or\s+(?:lower|fewer|less){_BOUND_NOTE}\s+than\b)"
    rf"|(?P<approximate>\s*左右{_ZH_BOUND_END})", re.I
)
# In "95% CI", the percentage describes the interval.
# Keep the marker next to its number. A separate "(CI: ...)" does not
# change the role of a preceding point estimate.
_PERCENT_END = re.compile(r"(?:[%％]|(?i:percent|per\s+cent))\Z")
_CI = r"(?:CI|C\.I(?!\.[a-z])\.?)"
_CONFIDENCE_AFTER = re.compile(
    rf"\s*(?:{PAGE_MARKER_RE.pattern}\s*)*(?:[-‐‑]\s*)?(?:"
    rf"(?P<interval>{_CI}s?|confidence(?:\s+|-)intervals?|(?:的\s*)?置信区间)"
    r"|(?P<level>confidence(?:\s+|-)levels?|(?:的\s*)?置信水平)"
    r"|(?P<confidence>confidence|(?:的\s*)?置信度))(?![A-Za-z0-9_-])", re.I
)
_CONFIDENCE_BEFORE = re.compile(
    rf"(?:(?P<level>\b(?:confidence|{_CI}) level|置信水平)"
    r"|(?P<confidence>\bconfidence score|置信度)"
    rf"|(?P<interval_label>\b(?:{_CI}|confidence interval)|置信区间))"
    r"(?: (?:of|was|is|set (?:at|to))|为|是|设为)?\s*[:：=]?\s*$", re.I
)
_OTHER_VALUE = r"(?<![A-Za-z0-9_.])[-+−]?(?:\d+(?:\.\d+)?|\.\d+)(?![A-Za-z0-9_]|\.\d)"
_LIST_SEP = r"\s*(?:[,，、]|and|or|vs\.?|versus|和|与|及|或)\s*"
_LEFT_VALUE = re.compile(rf"{_OTHER_VALUE}{_LIST_SEP}$", re.I)
_RIGHT_VALUE = re.compile(rf"{_LIST_SEP}{_OTHER_VALUE}", re.I)
_BETWEEN_VALUES = re.compile(_LIST_SEP, re.I)
_ZH = {"模型": "model", "数据集": "dataset", "设备": "device", "样品": "sample",
       "传感器": "sensor", "菌株": "strain", "条件": "condition", "组别": "group", "组": "group"}
_QUALIFIERS = {
    "metric": {
        **SCORE_METRICS,
        "titer": r"\btit(?:er|re)\b|效价", "yield": r"\byield\b|得率|收率",
        "productivity": r"\bproductivity\b|生产强度", "conversion": r"\bconversion\b|转化率",
    },
    "split": {
        name: rf"\b{term}[ -](?:set|split|data|accuracy|precision|recall|F1|AUC|AUROC|loss|score|performance)\b|{zh}"
        for name, term, zh in (("test", "test(?:ing)?", "测试集"), ("validation", "validation", "验证集"),
                               ("train", "train(?:ing)?", "训练集"))
    },
    "arm": {"control": rf"\bcontrol\s+{_ARM_TARGET}|对照组",
            "treatment": rf"\btreatment\s+{_ARM_TARGET}|处理组|实验组"},
}


# Do not infer an aggregate from unrelated prose or from a metric name
# such as "mean absolute error" or "average precision".
_STATISTIC = (r"(?:(?P<mean>(?<![A-Za-z0-9_-])mean(?![A-Za-z0-9_-])|均值|平均值?)"
              r"|(?P<median>(?<![A-Za-z0-9_-])median(?![A-Za-z0-9_-])|中位数?))")
_STATISTIC_METRIC = (rf"(?:{'|'.join(_QUALIFIERS['metric'].values())}"
                     r"|voltage|power|temperature|latency|response time|duration|value"
                     r"|电压|功率|温度|延迟|响应时间|时长)")
# "Mean" can be a verb. Only accept the noun after a clear boundary,
# determiner, named measurement or owner, never an arbitrary subject.
_MEAN_PREFIX = re.compile(
    r"(?:^|[.,:;!?（(，。；：！？] *|^(?:results|abstract|discussion) "
    r"|\b(?:a|the|its|their|our|with|of|as|sample|arithmetic|weighted|overall|pooled|estimated|observed) "
    rf"|{_STATISTIC_METRIC} )$", re.I
)


# In "below the maximum of 8 V", 8 V is the comparison threshold.
# Expect explicit extrema and error labels at a reporting boundary or next to an owner.
_REPORT_PREFIX = re.compile(
    r"(?:^|[.,:;!?（(，。；：！？] *|^(?:results|abstract|discussion) "
    r"|\b(?:was|is|had|reached|achieved|reported|showed|observed|measured|recorded|with) "
    rf"|{_STATISTIC_METRIC} *(?:的 *)?)(?:\b(?:the|a|its) )?$", re.I
)
# Requirements can use the same labels as reported results, including
# "82% (minimum) was required". Stay in the clause containing the reading.
_REPORT_CONDITION = re.compile(
    r"\b(?:must|shall|should|require[ds]?|requirements?|thresholds?|cut-?off|target|goal|limit"
    r"|not|never|below|above|under|over|than|mandatory|needed)\b"
    r"|要求|阈值|上限|下限|至少|至多|不得|不应|必须|不低于|不高于|规定", re.I
)
_EXTREMUM_TRAILING = re.compile(
    r" *(?:(?:(?:is|was|will be) )?(?:(?:the |a )?(?:target|threshold|limit|goal|requirement)"
    r"|must|should|shall|required|needed|necessary|mandatory|not|never)\b|才达标|(?:[为是]|属于)?要求)", re.I
)
_NOTE_JOIN = re.compile(r" *(?:[,&/、，]|and|or|与|和|或|及)? *", re.I)


def _ends_with_owner(prefix: str) -> bool:
    end = len(prefix.rstrip())
    return any(m.end() == end for m in _LABEL.finditer(prefix))


# The pairs are independent. A superlative must not obscure an existing
# mean/median conflict, and "min" can just be a unit of time.
class _StatisticPair:
    def __init__(self, marker: str, descriptor: str = "") -> None:
        self.before = re.compile(
            rf"(?P<paren>\( *)?{marker}(?(paren) *\)) *{descriptor}"
            rf"(?:(?:(?:test|validation|train(?:ing)?)(?:[ -]set)? |model )?{_STATISTIC_METRIC} *{descriptor})?"
            r"(?:(?:in the (?:test|validation|training) cohort|at week \d+|across \w+ folds) )?"
            r"(?:(?:was|is|of|为|是|达到?) *)?[:=]? *(?:(?:approximately|about|roughly|大?约为?) *)?$", re.I
        )
        self.note = re.compile(rf"\( *{marker} *\)", re.I)
        self.context = re.compile(
            rf"(?:{marker} *(?:[,&/、，]|and|or|与|和|或|及|of)? *(?:the )?"
            r"|\b(?:at|above|below|near|than|over|under)(?: the)? |\bmodel )$", re.I
        )

    def _leading(self, before: str, match: re.Match) -> str | None:
        prefix = before[:match.start()]
        # Reject joint labels, bounds and names such as Model Median.
        if (self.context.search(prefix)
                or any(m.start("name") == match.start() for m in _LABEL.finditer(before))):
            return None
        if not match["paren"] and match.lastgroup == "mean" and match["mean"].lower() == "mean":
            if not _MEAN_PREFIX.search(prefix) and not _ends_with_owner(prefix):
                return None
        if match.lastgroup in ("low", "high"):
            if not _REPORT_PREFIX.search(prefix) and not _ends_with_owner(prefix.removesuffix("的")):
                return None
        return match.lastgroup

    def label(self, before: str, after: str) -> str | None:
        match = self.before.search(before)
        leading = self._leading(before, match) if match else None
        note = self.note.match(after)
        if leading and note and leading != note.lastgroup:
            return None
        label = note.lastgroup if note else leading
        if label in ("low", "high"):
            # A note must not override a joint label or a model name.
            if match and not leading:
                return None
            tail = after[note.end():] if note else after
            if note and self.note.match(_NOTE_JOIN.sub("", tail, count=1)):
                return None
            clause = re.split(r"[,，;；.!?。！？]", before)[-1]
            if _REPORT_CONDITION.search(_CONTRACTION.sub("not", clause)) or _EXTREMUM_TRAILING.match(tail):
                return None
        return label


_MEAN_MEDIAN = _StatisticPair(_STATISTIC)
_EXTREMA = _StatisticPair(
    r"(?:(?P<high>(?<![A-Za-z0-9_-])(?:maximum|highest)(?![A-Za-z0-9_-])|最[高大]值?)"
    r"|(?P<low>(?<![A-Za-z0-9_-])(?:minimum|lowest)(?![A-Za-z0-9_-])|最[低小]值?))",
    descriptor=r"(?:(?:observed|recorded|measured) )?",
)


# An abbreviation on its own may be a group or an instrument (e.g. SEM).
# Only use it inside a mean ± error label on a complete paired reading.
_UNCERTAINTY = (
    r"(?P<paired>(?:\bmean|均值|平均值) *± *)?"
    r"(?:(?P<deviation>\bstandard deviation\b|标准差|(?-i:SD))"
    r"|(?P<error>\bstandard error(?: of (?:the )?mean)?\b|标准误差?|(?-i:SEM?)))"
)
_UNCERTAINTY_BEFORE = re.compile(
    rf"(?P<open>\( *)?{_UNCERTAINTY}(?(open) *\))"
    rf"(?: of (?:the )?{_STATISTIC_METRIC})? *(?:(?:was|is|为|是) *)?[:=]? *$", re.I
)
_UNCERTAINTY_NOTE = re.compile(rf"\( *{_UNCERTAINTY} *\)", re.I)
_UNCERTAINTY_END = re.compile(
    r"(?:\) *)*(?:$|(?:was|is) (?:measured|recorded|reported|observed)$"
    r"|across |(?:on|in) (?:the )?(?:dataset|test set|validation set)\b)", re.I
)
_UNCERTAINTY_OTHER = re.compile(
    r"\b(?:SD|SEM?|standard (?:deviation|error)s?|criteri(?:on|a)|constraints?|minimum|maximum|specifications?"
    r"|excluded|exclusion|inclusion|eligibility)\b|标准[差误]|±|目标|达标|纳入|排除", re.I
)
_PAGE_START = re.compile(rf"\s*{PAGE_MARKER_RE.pattern}")
_PARAGRAPH_GAP = re.compile(r"\r?\n[ \t]*\r?\n")


def _uncertainty_label(text: str, start: int, end: int, *, paired: bool) -> str | None:
    # Never discard a preceding denial or a trailing requirement just to
    # fit the label window. A page marker can continue a paragraph.
    left, right = _statement_bounds(text, start, end)
    if max(start - left, right - end) > 128 or text.startswith(("?", "？"), right):
        return None

    def paragraphs(fragment: str) -> list[str]:
        return _PARAGRAPH_GAP.split(_PAGE_START.sub(" ", normalize_scientific_text(fragment)))

    before = " ".join(paragraphs(text[left:start])[-1].split())
    after = " ".join(paragraphs(text[end:right])[0].split())
    leading = _UNCERTAINTY_BEFORE.search(before)
    note = _UNCERTAINTY_NOTE.match(after)
    match = leading or note
    if not match or (leading and note):
        return None
    if match["paired"] and not paired:
        return None
    if not match["paired"] and (match["deviation"] or match["error"]) in ("SD", "SE", "SEM"):
        return None
    prefix = (before[:leading.start()] if leading else before.rstrip("为是")).rstrip()
    tail = after[note.end():].lstrip() if note else after
    if not _UNCERTAINTY_END.match(tail):
        return None
    if prefix and not _REPORT_PREFIX.search(prefix + " ") and not _ends_with_owner(prefix.removesuffix("的")):
        return None
    context = prefix + " " + tail
    if _UNCERTAINTY_OTHER.search(context) or _REPORT_CONDITION.search(_CONTRACTION.sub("not", context)):
        return None
    return match.lastgroup


def _statistic_window(text: str, start: int, end: int) -> tuple[str, str]:
    """Keep local labels attached to the raw reading, even across a page break."""
    def nearby(part: str) -> str:
        return " ".join(PAGE_MARKER_RE.sub(" ", normalize_scientific_text(part)).split())

    return nearby(text[max(0, start - 128):start]), nearby(text[end:end + 64])


def _statistic_issue(text: str, reading: Reading, span: tuple[str, int, int]) -> str | None:
    window = _statistic_window(text, reading.start, reading.end)
    for pair, issue in ((_MEAN_MEDIAN, "statistic_mismatch"), (_EXTREMA, "extremum_mismatch")):
        label = pair.label(*window)
        if label and (original := pair.label(*_statistic_window(*span))) and label != original:
            return issue
    before, after = window
    if not after.startswith("(") and "±" not in before and "标准" not in before and "standard" not in before.lower():
        return None
    paired = "±" in reading.key[0]
    if label := _uncertainty_label(text, reading.start, reading.end, paired=paired):
        original = _uncertainty_label(*span, paired=paired)
        if original and original != label:
            return "uncertainty_mismatch"
    return None


def _competing_name(label: re.Match) -> re.Match | None:
    # "X 模型 A" has two possible owners. In "X 模型 A 数据集"
    # the A already belongs to a separate, complete label.
    if label["prefix"]:
        right = _OVERLAP_NAME.match(label.string, label.end())
        if right and right[1] != label["prefix"] and not _LABEL.match(label.string, right.start(1)):
            return right
    return None


def _labels(text: str) -> dict[str, set[str]]:
    result: dict[str, set[str]] = {}
    for match in _LABEL.finditer(text):
        key = (match["en"] or _ZH[match["zh"] or match["suffix"]]).lower().replace(" ", "").replace("-", "")
        names = result.setdefault(key.removesuffix("s"), set())
        names.add(match["name"] or match["prefix"])
        if match["name"] and (other := _NEXT_OWNER.match(text, match.end())):
            names.add(other[1])
        if match["prefix"]:
            if other := _PREV_OWNER.search(text, max(0, match.start() - 24), match.start()):
                names.add(other[1])
            if right := _competing_name(match):
                names.add(right[1])
    if not result and (actors := {name for pair in _ACTOR.findall(text) for name in pair if name}):
        result["actor"] = actors
    return result


def _statement_bounds(text: str, start: int, end: int) -> tuple[int, int]:
    """Include the character after a possible decimal point in the boundary check."""
    # A snapshot may contain the whole paper. Walk backwards in blocks
    # until the preceding boundary, preserving lookaround across blocks.
    left, cursor = 0, start
    while cursor and not left:
        block = max(0, cursor - 512)
        for boundary in _STATEMENT_BREAK.finditer(text, block, cursor + 1):
            if boundary.end() <= cursor:
                left = boundary.end()
        cursor = block
    stop = _STATEMENT_BREAK.search(text, max(start, end - 1))
    return left, max(end, stop.start()) if stop else len(text)


def _statement_cues(text: str, start: int, end: int) -> list[str]:
    """Retain explicit assumptions and denials around a reading, even across a second report."""
    if not _STATEMENT_CUE.search(text):
        return []
    left, right = _statement_bounds(text, start, end)
    # IF can name a signal and 假设 can be a noun. Only treat those forms
    # as a frame at the opening of the statement.
    opening = left
    while opening < right and text[opening] in " \t\r\n\"'“‘(（":
        opening += 1
    cues = []
    for m in _STATEMENT_CUE.finditer(text, left, right):
        if m["initial"] and m.start() != opening:
            continue
        if m[0] == "IF" and re.match(r"\s*[=:<>≈≠≤≥]", text[m.end():right]):
            continue
        cues.append(" ".join(m[0].lower().split()))
    return cues


def _qualifiers(text: str, values: list, primary: tuple[str, str]) -> tuple[dict, list[str]]:
    """Keep local reading modifiers separate from the surrounding statement."""
    matches = [r for r in values if r.key == primary]
    if len(matches) != 1:
        return {}, []
    r, = matches
    return _modifiers(text, r.start, r.end), _statement_cues(text, r.start, r.end)


def _modifiers(text: str, start: int, end: int) -> dict:
    before = normalize_scientific_text(text[max(0, start - 64):start])
    before = _CONTRACTION.sub("not", " ".join(before.split()))
    after = normalize_scientific_text(text[end:end + 32])
    result = _change_or_limit(before, after)
    if _PERCENT_END.search(text, start, end) or text.startswith("百分之", start):
        if "[[PAGE " in before:
            before = " ".join(PAGE_MARKER_RE.sub(" ", before).split())
        if role := _CONFIDENCE_AFTER.match(text, end):
            result["confidence_role"] = role.lastgroup
        elif role := _CONFIDENCE_BEFORE.search(before):
            # "Accuracy for Model CI was 95%" names a model.
            if not any(m.start("name") == role.start() for m in _LABEL.finditer(before)):
                result["confidence_role"] = role.lastgroup
    # Keep both parts of "did not increase by 5% or more". A bound
    # cannot replace a negation, a direction or a change of basis.
    if limit := _LIMIT_AFTER.match(text, end):
        result["trailing_limit"] = limit.lastgroup
    return result


def _change_or_limit(before: str, after: str) -> dict:
    # A leading bound can modify a change ("increased by at least 5%")
    # just as it can modify a point reading ("was at least 5%").
    limit = _LIMIT.search(before)
    prefix = before[:limit.start()].rstrip() if limit else before
    leading = _CHANGE_BEFORE.search(prefix)
    marker = leading or _CHANGE_AFTER.match(after)
    end = leading.start() if leading else len(prefix)
    intro = _CHANGE_PREFIX.search(prefix, 0, end) if marker else None
    denial = None
    if intro and not intro["negated"] and (not leading or (leading["delta"] or "").lower() == "of"):
        denial = _NOUN_DENIAL.search(prefix, 0, end)
    first = denial or intro or limit
    if first and (outer := _OUTER_NEGATION.search(before, 0, first.start())):
        # Never shorten "never failed to rise" to just one negation.
        return {"value_relation": before[outer.start():].casefold()}
    result = {"value_relation": limit.lastgroup} if limit else {}
    if not marker or not intro:
        return result
    result["change_negation"] = bool(denial or intro["negated"])
    if not leading or leading["delta"]:
        result["change_basis"] = "delta"
    elif leading["endpoint"]:
        result["change_basis"] = "endpoint"
    # "Not significantly improved" does not state "not improved".
    scope = (intro["action"], intro["degree"], leading and leading["degree"])
    if denial:
        result["change_qualifier"] = (denial[0].strip().casefold(),)
    elif any(scope):
        result["change_qualifier"] = tuple(
            word.casefold().replace("significantly", "significant") for word in scope if word
        )
    # Both a fall in error and a rise in accuracy can be improvements.
    if marker["improvement"]:
        result["improvement"] = True
    else:
        result["change_direction"] = "up" if marker["up"] else "down"
    return result


def _contains(text: str, value: str) -> bool:
    value = " ".join(normalize_scientific_text(value).split())
    if not value:
        return False
    left = r"(?<![A-Za-z0-9_])" if value[0].isascii() and value[0].isalnum() else ""
    right = r"(?![A-Za-z0-9_])" if value[-1].isascii() and value[-1].isalnum() else ""
    return re.search(left + re.escape(value) + right, " ".join(normalize_scientific_text(text).split())) is not None


def _reports_meet_at_unit(quote: str, joint: re.Match, fragment: str, subject: str | None,
                          values: list[Reading], parse: _Reader) -> bool:
    """In 'model A measured 3 V and model B measured 2 V', V is not an owner."""
    unit_end = joint.start() + 1
    join = _REPORT_JOIN.match(quote, unit_end)
    left = _NAMED_REPORT.match(quote)
    right = _NAMED_REPORT.match(quote, join.end()) if join else None
    if not left or not right or right.end("owner") != joint.end():
        return False
    if left["kind"].casefold() != right["kind"].casefold() or left["name"] == right["name"]:
        return False
    # Require two complete statements and nothing else. A leading condition,
    # negation or trailing qualification may affect both measurements.
    measured = next((r for r in values if r.start == right.end() and r.key[1]), None)
    if not measured or quote[measured.end:].strip() not in ("", ".", "。"):
        return False
    reports = ((quote[:unit_end], left["owner"]), (quote[right.start():measured.end], right["owner"]),
               (quote[right.start():], right["owner"]))
    if not any(fragment == report and (subject is None or subject == owner) for report, owner in reports):
        return False
    unit = quote[joint.start()]
    if any(r.start == left.end() and r.end == unit_end and r.key[1] == unit for r in values):
        return True
    # A mixed-unit uncertainty such as '3 mV ± 0.2 V' still ends in a unit.
    # Recognising its syntax must never grant support for either operand.
    amount, sep, error = quote[left.end():unit_end].partition("±")
    if not sep:
        return False
    for part, symbol in ((amount.strip(), measured.key[1]), (error.strip(), unit)):
        tokens = parse(part)
        if len(tokens) != 1 or tokens[0].text != part or tokens[0].key[1] != symbol:
            return False
    return True


_PAGE_GAP = re.compile(rf"(?:{PAGE_MARKER_RE.pattern}\s*)+")
_TIGHT_GAP = re.compile(
    r"(?<=[\u3400-\u9fff])(?=[\u3400-\u9fff])|(?<=\d)(?=[.,，．]?\d)"
    r"|(?<=\d[.．])(?=\d+(?!\d|[.．]\d))|(?<=[⁻⁺])(?=[\d⁰¹²³⁴⁵⁶⁷⁸⁹])"
)


class _PageContext:
    """A comparison view of one quotation. Only raw readings may supply evidence."""

    def __init__(self, quote: str, parse: _Reader, *, focus: tuple[int, int] | None = None):
        pieces, joints = [], []
        self.starts, self.stops, self.removed, self.resumed = [], [], [0], []
        cursor = length = 0
        for marker in _PAGE_GAP.finditer(quote):
            left, right = marker.span()
            while left > cursor and quote[left - 1].isspace():
                left -= 1
            pieces.append(quote[cursor:left])
            # Snapshot normalization can leave an isolated superscript sign
            # at ordinary height when the exponent is on the next page.
            if (focus and pieces[-1].endswith(("−", "+")) and right < len(quote)
                    and quote[right] in "⁰¹²³⁴⁵⁶⁷⁸⁹"):
                pieces[-1] = pieces[-1][:-1] + ("⁻" if pieces[-1][-1] == "−" else "⁺")
            length += left - cursor
            joints.append(length)
            self.starts.append(left)
            self.stops.append(right)
            cursor = right
        pieces.append(quote[cursor:])
        # Treat the gap as one word separator, except inside Chinese words
        # or possible numeric tokens. Joining pages can veto a clipped "m"
        # in "1.250 m [page] s", never supply a new reading of "1.250 ms".
        joined = "".join(pieces)
        tight = {i for i, pos in enumerate(joints) if _TIGHT_GAP.match(joined, pos)}
        lo, hi = 0, len(joined)
        if focus:
            # Exclude page labels before measuring the numeric window. The
            # full text remains available for paired notes and modifiers.
            def location(pos: int) -> int:
                i = bisect_left(self.starts, pos) - 1
                return joints[i] + max(0, pos - self.stops[i]) if i >= 0 else pos

            lo, hi = max(0, location(focus[0]) - 128), location(focus[1]) + 128
        for r in parse(joined[lo:hi]):
            tight.update(range(bisect_right(joints, lo + r.start), bisect_left(joints, lo + r.end)))
        for i, (start, stop) in enumerate(zip(self.starts, self.stops)):
            gap = "" if i in tight else " "
            pieces[i] += gap
            self.removed.append(self.removed[-1] + stop - start - len(gap))
            self.resumed.append(stop - self.removed[-1])
        self.text = "".join(pieces)

    def position(self, offset: int) -> int:
        """Locate a raw boundary, mapping positions inside a gap to its start."""
        i = bisect_right(self.stops, offset)
        if i < len(self.starts):
            offset = min(offset, self.starts[i])
        return offset - self.removed[i]

    def original(self, reading: Reading) -> Reading | None:
        """Return a continuous original span, never a value made by joining two pages."""
        i = bisect_right(self.resumed, reading.start)
        delta = self.removed[i]
        if i < len(self.starts) and reading.end + delta > self.starts[i]:
            return None
        return Reading(reading.text, reading.start + delta, reading.end + delta, reading.key)


_LOCATION_NUMBER = re.compile(
    r"(?:\b(?:fig(?:ure)?s?|tables?|panels?|eq(?:uation)?s?|sections?)\.?|[图表])\s*"
    r"(?:[A-Z]?\d+\s*(?:,|、|[-–—]|and|to|和|与)\s*)*[A-Z]?\d+\.$"
    r"|\b(?:ID|identifier|code)\s*(?:was\s+|is\s+|[:=]\s*)?[a-z]+[-_]?\d+\.$", re.I
)
_COUNT_LABEL = r"(?:\b(?:sample size|number tested|number of (?:samples|participants))\b|样本量)"
_COUNT = r"(?:[1-9]\d*|[1-9]\d{0,2}(?:,\d{3})+)"
_COMPLETE_VALUE = re.compile(
    rf"\.\d+\.$|{_COUNT_LABEL}\s*(?:was|is|为|[:：])?\s*(?:n|\(n\))\s*=\s*{_COUNT}\.$"
    rf"|(?:^|[.。?!！？\n]\s*|\bthe\s+){_COUNT_LABEL}\s*(?:was|is|为|[:：])\s*{_COUNT}\.$", re.I
)
_PAGE_INTEGER = re.compile(r"\d+(?!\d|[.．]\d)")
_POSSIBLE_DECIMAL = re.compile(r"(?:^|[\d\s+−<>=≤≥≈~(\[（【为约-]|[大小高低等]于)\.$")
_SPLIT_NOT_EQUAL = re.compile(r"[=＝﹦]\s*(?=[+−＋－﹢﹣\d.．-])")
_NOTE_PAIRS = {"(": ")", "（": "）", "[": "]", "【": "】"}
_NOTE_DELIMITER = re.compile(rf"{PAGE_MARKER_RE.pattern}|[()（）\[\]【】]")


def _snapshot_stop(source: str, start: int, stop: int) -> int:
    """Include a paired note if a period inside it ended the statement early."""
    if stop >= len(source):
        return stop
    closer = None
    for token in _NOTE_DELIMITER.finditer(source, start, stop):
        if len(token[0]) == 1:
            closer = _NOTE_PAIRS.get(token[0])
    if closer:
        for token in _NOTE_DELIMITER.finditer(source, stop):
            if len(token[0]) == 1:
                if token[0] == closer:
                    boundary = _STATEMENT_BREAK.search(source, token.end())
                    return boundary.end() if boundary else len(source)
                break
    return stop + 1


def _split_page_operand(source: str, start: int) -> int | None:
    """A sentence break before a page marker may actually be part of '82.1' or '!='."""
    if not source.startswith("[[PAGE ", start):
        return None
    pos = start
    stop = start
    while stop and source[stop - 1].isspace():
        stop -= 1
    before = normalize_scientific_text(source[max(0, stop - 64):stop])
    operator = before.endswith("!")
    if not operator:
        if not _POSSIBLE_DECIMAL.search(before):
            return None
        # Leave a complete decimal, locator or labelled count in its own sentence.
        sentence = before[:-1].rstrip() + "."
        if _COMPLETE_VALUE.search(sentence) or _LOCATION_NUMBER.search(sentence):
            return None
    # Walk each page once without a regex backtracking stack for blank pages.
    while marker := PAGE_MARKER_RE.match(source, pos):
        pos = marker.end()
        while pos < len(source) and source[pos].isspace():
            pos += 1
    if pos == start:
        return None
    if operator:
        match = _SPLIT_NOT_EQUAL.match(source, pos)
        return match.end() if match else None
    return pos if _PAGE_INTEGER.match(source, pos) else None


def _whole_end(text: str, point: int) -> int | None:
    """PDF extraction can separate an integer and its point by whitespace."""
    if text[point:point + 1] != ".":
        return None
    while point and text[point - 1].isspace():
        point -= 1
    return point if point and text[point - 1].isdigit() else None


def _page_cuts(text: str) -> _PageCuts | None:
    """Check both sides of a possible sentence break, including text too short for a card."""
    if "[[PAGE " not in text:
        return None
    starts, ends = set(), set()
    for edge in re.finditer(r"(?:[.!]\s+|！\s*)(?=\[\[PAGE )", text):
        if (cut := _split_page_operand(text, edge.end())) is not None:
            starts.add(cut)
            if (end := _whole_end(text, edge.start())) is not None:
                ends.add(end)
    return (starts, ends) if starts else None


def _ends_in_split_number(source: str, end: int) -> bool:
    """Do not turn 'p<0. [page] 05' into 'p<0' with or without the period."""
    point = end - 1 if end and source[end - 1] == "." else end
    while point < len(source) and source[point].isspace():
        point += 1
    if _whole_end(source, point) is None:
        return False
    pos = point + 1
    while pos < len(source) and source[pos].isspace():
        pos += 1
    return _split_page_operand(source, pos) is not None


def _page_excerpt(quote: str, fragment: str, start: int, parse: _Reader, subject: str | None = None,
                  *, snapshot: bool = False) -> bool:
    if "[[PAGE " not in quote:
        return True
    view = _PageContext(quote, parse, focus=(start, start + len(fragment)) if snapshot else None)
    left, right = view.position(start), view.position(start + len(fragment))
    piece = view.text[left:right]
    if len(parse(piece)) < len(parse(fragment)):
        return False
    if snapshot:
        begin, end = _statement_bounds(view.text, left, right)
        while begin < left and view.text[begin].isspace():
            begin += 1
        return _intact_excerpt(view.text[begin:end], piece, left - begin, parse, snapshot=(view.text, begin))
    return _intact_excerpt(view.text, piece, left, parse, subject)


def _excerpt(card: dict, attribution: dict, text: str, parse: _Reader) -> tuple[str, int] | None:
    """Resolve a unique literal span, without turning the tail of a number into evidence."""
    fragment, subject = attribution.get("excerpt"), attribution.get("subject")
    if not all(isinstance(s, str) and s.strip() for s in (fragment, subject)):
        return None
    quote = card["quote"]
    start = quote.find(fragment)
    if start < 0 or quote.find(fragment, start + 1) >= 0:
        return None
    if not _contains(text, subject) or not _contains(fragment, subject) or not re.search(r"[^\W\d_]", subject):
        return None
    if not _intact_excerpt(quote, fragment, start, parse, subject):
        return None
    if not _page_excerpt(quote, fragment, start, parse, subject):
        return None
    return fragment, start


def snapshot_contains_quote(source: str, fragment: str) -> bool:
    """Check a normalized engineering quotation against the original statement."""
    start = source.find(fragment)
    if not fragment or start < 0:
        return False
    left, right = _statement_bounds(source, start, start + len(fragment))
    while left < start and source[left].isspace():
        left += 1
    if not _intact_excerpt(source[left:right], fragment, start - left, readings, snapshot=(source, left)):
        return False
    if (cut := _split_page_operand(source, left)) is not None and start <= cut < start + len(fragment):
        return False
    if _ends_in_split_number(source, start + len(fragment)):
        return False
    stop = _snapshot_stop(source, start, right)
    if source.find("[[PAGE ", left, stop) < 0:
        return True
    return _page_excerpt(source[left:stop], fragment, start - left, readings, snapshot=True)


def _cuts_competing_name(quote: str, start: int, end: int) -> bool:
    if quote.isascii() or (not start and end == len(quote)):
        return False
    text = normalize_scientific_text(quote)
    if not _ZH_LABEL.search(text):
        return False
    # Fold full-width names in a private view. Keep the two boundaries
    # aligned even when normalizing a character changes its length.
    if text != quote:
        start, end = (len(normalize_scientific_text(quote[:pos])) for pos in (start, end))
    for label in _LABEL.finditer(text):
        if other := _competing_name(label):
            if label.start() < start < other.end() or label.start() < end < other.end():
                return True
    return False


def _intact_excerpt(quote: str, fragment: str, start: int, parse: _Reader, subject: str | None = None,
                    *, snapshot: tuple[str, int] | None = None) -> bool:
    """Check the selected span, keeping offsets in the caller's coordinate system."""
    end = start + len(fragment)
    if _statement_cues(quote, start, end) != _statement_cues(fragment, 0, len(fragment)):
        return False
    if ((start and re.fullmatch(r"[A-Za-z0-9_]{2}", quote[start - 1:start + 1]))
            or re.fullmatch(r"[A-Za-z0-9_]{2}", quote[end - 1:end + 1])):
        return False
    # A sentence break or numeric parsing window may cut through a note.
    # Check modifiers at the original offsets without parsing more numbers.
    source, offset = snapshot or (quote, 0)
    if snapshot is not None:
        left = max(0, start - 128)
        quote = quote[left:end + 128]
        offset += left
        start -= left
        end -= left
    if _cuts_competing_name(quote, start, end):
        return False
    # "A and B achieved ..." cannot become "B achieved ..." by trimming
    # a quotation. A separate result between the two owners breaks the list.
    values = parse(quote)
    if any((m.start() < start < m.end() or m.start() < end < m.end())
           and not _reports_meet_at_unit(quote, m, fragment, subject, values, parse)
           for m in _JOINT_OWNERS.finditer(quote)):
        return False
    original = set()
    for r in values:
        if r.start < start < r.end or r.start < end < r.end:
            return False
        if start <= r.start and r.end <= end:
            # An excerpt must not turn "at most 82%" into "82%" or
            # "did not increase by" into "increase by".
            original_modifiers = _modifiers(source, offset + r.start, offset + r.end)
            if original_modifiers != _modifiers(fragment, r.start - start, r.end - start):
                return False
            original.add((r.start - start, r.end - start, r.key))
    # Removing the prefix of "1,250 ms" or the power in "3 s⁻¹" may create
    # a reading where the full quote had none. The same value elsewhere in
    # the quote cannot support the selected text.
    return all((r.start, r.end, r.key) in original for r in parse(fragment))


def _context_checks(text: str, quote: str, context: dict, local: set, parse: _Reader) -> tuple[list, list, list, bool]:
    conflicts, unchecked, missing = [], [], []
    text, quote = normalize_scientific_text(text), normalize_scientific_text(quote)
    # Identical wording still needs ambiguity, metric and context checks.
    same = text == quote
    given = _labels(text)
    source = given if same else _labels(quote)
    ambiguous = any(len(labels) > 1 for group in (given, source) for labels in group.values())
    for kind, labels in given.items():
        if source.get(kind) != labels:
            conflicts.append(kind)
    # Alphanumeric product/model codes can appear without a label. Require
    # the same complete code, never a substring (for example X-10 vs X-100).
    if not same and set(_CODE.findall(text)) - set(_CODE.findall(quote)):
        conflicts.append("identifier")
    for field, names in _QUALIFIERS.items():
        expected, present = set(), set()
        for name, pattern in names.items():
            qualifier = re.compile(pattern, re.I)
            if qualifier.search(text):
                expected.add(name)
            if not same and qualifier.search(quote):
                present.add(name)
        if same:
            present = expected
        if field in ("arm", "split") and max(len(expected), len(present)) > 1:
            ambiguous = True
        if expected and present and expected != present:
            conflicts.append(field)
        if expected and not present:
            missing.append(field)
        if field == "metric" and context.get("metric") in names and any(
                labels and context["metric"] not in labels for labels in (expected, present)):
            conflicts.append(field)
    for field in CHECKED_CONTEXT_FIELDS:
        if field not in context:
            continue
        value = context[field]
        if not isinstance(value, str) or not value.strip():
            conflicts.append(field)
            continue
        if value in _UNSPECIFIED:
            continue
        if field in _LITERAL_FIELDS:
            if not (_contains(text, value) and _contains(quote, value)):
                conflicts.append(field)
            continue
        # Legacy notes may be prose, translations or interpretations. Expose
        # them as unchecked rather than asserting a semantic equivalence.
        values = parse(value)
        if values:
            if any(r.key not in local for r in values):
                conflicts.append(field)
        elif not _contains(quote, value):
            (conflicts if _contains(text, value) else unchecked).append(field)
    return conflicts, unchecked, missing, ambiguous


def _dimension(key: tuple[str, str]) -> str:
    value, unit = key
    if unit:
        return unit
    if value.lower().startswith(("n", "p", "r")):
        return "statistic:" + value[0].lower()
    return "ratio" if ":" in value else "unitless"


def _shared_value(text: str, values: list) -> bool:
    """A bare neighbour in '0.81 and 0.92' or '82.1 and 92.1%' also needs an owner."""
    for i, reading in enumerate(values):
        start = values[i - 1].end if i else 0
        end = values[i + 1].start if i + 1 < len(values) else len(text)
        if (i and _dimension(values[i - 1].key) == "unitless" and reading.key[1]
                and _BETWEEN_VALUES.fullmatch(text, start, reading.start)):
            return True
        if (_LEFT_VALUE.search(text[max(start, reading.start - 64):reading.start])
                or _RIGHT_VALUE.match(text[reading.end:min(reading.end + 64, end)])):
            return True
    return False


def _uses_condition(context: dict, lost: set, parse: _Reader) -> bool:
    """Context may cite a duration or scale not repeated in the claim text."""
    for field in _CONTEXT_FIELDS:
        value = context.get(field)
        if isinstance(value, str) and value not in _UNSPECIFIED and any(r.key in lost for r in parse(value)):
            return True
    return False


def _record_reader() -> _Reader:
    # Only the raw text determines offsets. Never cache a card, a match,
    # a review decision or normalized text. Nothing survives this record.
    return lru_cache(maxsize=32)(readings)


def check_record_quantities(claims: list[dict], *, pdf_text: str = "") -> None:
    """Attach independent checks to the current eligible claims of one paper."""
    parse = _record_reader() if len(claims) > 1 else None
    cuts = _page_cuts(pdf_text)
    for claim in claims:
        if claim["kind"] == "quantitative":
            claim["quantity_check"] = _check_quantities(
                claim["text"], claim["context"], claim["evidence"], claim.get("attribution"), parse, cuts)


def check_quantities(text: str, context: dict, cards: list[dict], attribution: dict | None = None) -> dict:
    """Check an isolated claim without retaining any evidence between calls."""
    return _check_quantities(text, context, cards, attribution, None)


def _check_quantities(text: str, context: dict, cards: list[dict], attribution: dict | None,
                      parse: _Reader | None, cuts: _PageCuts | None = None) -> dict:
    """Check the claim, its structured reading, and only its explicitly cited cards.

    Offsets in matches are relative to the complete, unchanged card quotation.
    A reviewer can narrow a multi-arm quotation; never pick a convenient number
    from a second arm, an unrelated card or a unit conversion.
    """
    if parse is None:
        parse = _record_reader() if len(cards) > 1 or attribution is not None else readings
    issues: list[str] = []
    result = {"issues": issues, "matches": [], "conflicting_fields": [], "unchecked_fields": []}
    if attribution is not None:
        selected = [card for card in cards if isinstance(attribution, dict)
                    and card["id"] == attribution.get("evidence_id")]
        if len(selected) != 1 or not (span := _excerpt(selected[0], attribution, text, parse)):
            issues.append("invalid_attribution")
            return result
        sources = [(selected[0], *span)]
    else:
        sources = [(card, card["quote"], 0) for card in cards]
    claim = parse(text)
    unit = context["unit"].strip()
    primary = reading_key(context["value"], "" if unit == "not_applicable" else unit)
    keys = {r.key for r in claim}
    if primary not in keys:
        issues.append("context_value_or_unit_not_in_claim")
    available = set()
    units = Counter()
    targets = []
    primary_span = None
    for card, quote, offset in sources:
        uid = card["id"]
        values = claim if quote == text else parse(quote)
        source, projected = quote, values
        clipped = set()
        if "[[PAGE " in quote:
            view = _PageContext(quote, parse)
            source = view.text
            # A named score can be on the other page from its metric. The
            # number itself must still be verbatim on just one page.
            projected, kept = [], []
            for mapped in parse(source):
                if raw := view.original(mapped):
                    kept.append(raw)
                    projected.append(mapped)
            clipped = set(values).difference(kept)
            values = kept
        if cuts and card["source_kind"] == "pdf_results":
            # The second half of a reading may be on another card. Remove
            # just this occurrence before checking claim and context fields.
            starts, ends = cuts
            origin = card["start"] + offset
            clipped.update(r for r in values if origin + r.start in starts or origin + r.end in ends)
            if clipped:
                values = [r for r in values if r not in clipped]
        local = {r.key for r in values}
        if clipped:
            units.update(_dimension(r.key) for r in clipped)
            lost = {r.key for r in clipped} - local
            if "page_split_reading" not in issues and (
                    any(r.key in keys for r in clipped) or
                    (primary in local and lost and _uses_condition(context, lost, parse))):
                issues.append("page_split_reading")
        available.update(local)
        units.update(_dimension(r.key) for r in values)
        if primary in local:
            targets.append((source, local, projected))
        for r in values:
            if r.key in keys:
                if r.key == primary:
                    # The selected excerpt may start just after the statistic.
                    primary_span = (card["quote"], offset + r.start, offset + r.end)
                result["matches"].append({"evidence_id": uid, "reading": r.text,
                                          "start": r.start + offset, "end": r.end + offset,
                                          "primary": r.key == primary})
    if not targets:
        issues.append("context_value_or_unit_not_in_quote")
    if keys - available:
        issues.append("numeric_hint_not_in_evidence_quote")
    if (any(units[_dimension(key)] > 1 for key in keys)
            or any(n > 1 for n in Counter(_dimension(r.key) for r in claim).values())
            or _shared_value(text, claim)):
        issues.append("ambiguous_attribution")
    if len(targets) == 1:
        quote, local, values = targets[0]
        if (keys & available) - local:
            issues.append("unlinked_condition")
        conflicts, unchecked, missing, ambiguous = _context_checks(text, quote, context, local, parse)
        # Only compare different inputs. A page projection can change the
        # readings even when the raw card and the claim are identical.
        same_reading = values is claim and quote == text
        if not same_reading:
            stated, claim_cues = _qualifiers(text, claim, primary)
            reported, quote_cues = _qualifiers(quote, values, primary)
            # Diagnose the role only when both sides have a comparable
            # reading. Missing and ambiguous numbers already have an issue.
            claim_role = stated.pop("confidence_role", None)
            source_role = reported.pop("confidence_role", None)
            if claim_role != source_role and primary in keys and "ambiguous_attribution" not in issues:
                issues.append("confidence_role_mismatch")
            if claim_cues != quote_cues:
                conflicts.append("condition")
            conflicts.extend(k for k in stated.keys() & reported.keys() if stated[k] != reported[k])
            missing.extend(k for k in stated.keys() - reported.keys() if k != "change_negation" or stated[k])
            for field in ("value_relation", "trailing_limit"):
                if field in reported and field not in stated:
                    conflicts.append(field)
            if reported.get("change_negation"):
                for field in ("change_negation", "change_qualifier"):
                    if field in reported and field not in stated:
                        conflicts.append(field)
            if reported.get("change_basis") == "delta" and "change_basis" not in stated:
                conflicts.append("change_basis")
            if ("change_negation" in reported and "change_basis" not in reported
                    and not (stated.keys() - {"trailing_limit", "value_relation"})):
                missing.append("change_basis")
        if "ambiguous_attribution" not in issues and (
                ambiguous or (not same_reading and _shared_value(quote, values))):
            issues.append("ambiguous_attribution")
        if not same_reading and primary_span and not (issues or conflicts or missing or ambiguous):
            r = next(r for r in claim if r.key == primary)
            if issue := _statistic_issue(text, r, primary_span):
                issues.append(issue)
        if conflicts:
            result["conflicting_fields"] = sorted(set(conflicts))
            issues.append("subject_or_condition_mismatch")
        if missing:
            issues.append("unverified_qualifier")
        result["unchecked_fields"] = sorted(set(unchecked + missing))
    return result
