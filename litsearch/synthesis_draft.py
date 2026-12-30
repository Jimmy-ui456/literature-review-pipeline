"""Plain-text working copies. Audit separately from planning, don't infer support from wording."""
from __future__ import annotations

import re
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from pathlib import Path

from .citation_numbers import BRACKETS, NUMERIC_GROUPS
from .claim_checks import CHECKED_CONTEXT_FIELDS, ISSUE_TEXT, check_quantities
from .core import split_sentences
from .jsonio import read_bounded
from .quantities import QuantitySignal, classify_quantity_signal, normalize_scientific_text, readings
from .synthesis_plan import CLAIM_ID, POINT_ID, Assignment, normalize_outline
from .synthesis_sources import Claim, digest, read_json

_HEADER = re.compile(rf"## \[({POINT_ID})\](?: .*)?")
_TAG = re.compile(rf"(?<=\s)\[(@{CLAIM_ID}(?:,\s*@{CLAIM_ID})*)\]$")
_NUMBER = re.compile(r"[+−-]?\d+(?:[.,]\d+)?(?:[eE][+−-]?\d+)?(?:\s*(?:%|‰|倍|[a-zA-Zµμ]+(?:/[\wµμ]+)?))?")
_COMPARISON = re.compile(r"优于|高于|低于|超过|最佳|最好|显著|更好|强于|优越|outperform|better than|superior|significan", re.I)
_CAUSAL = re.compile(r"导致|引起|证明|决定了|必然|caus(?:e|al)|proves?|results? in", re.I)
_CITED_ID = re.compile(r"10\.\d{4,9}(?:/|%2f)|\bPMID\s*[:：]?\s*[0-9]", re.I)
_NEGATION = re.compile(r"\b(?:not|never|no|without)\b|(?:并)?(?:没有|未曾|未|不|无|并非)", re.I)
_BREAKS = re.compile(r"[;；，]|,(?!\d)|\b(?:whereas|while)\b", re.I)
_UNSAFE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ufffe\uffff]")
_MAX_DRAFT = 16 * 1024 * 1024


def _heading(spec: dict) -> str:
    return f'## [{spec["id"]}] {spec["section"]} · {spec["question"]}'


def read_draft(path: Path, outline: dict) -> dict[str, list[str]]:
    text = read_bounded(path, _MAX_DRAFT, "工作稿超过 16 MiB").decode("utf-8-sig")
    headers = {p["id"]: _heading(p) for p in outline["points"]}
    blocks = {}
    lines = None
    for n, raw in enumerate(text.splitlines(), 1):
        raw = raw.strip()
        if not raw:
            continue
        marker = _HEADER.fullmatch(raw)
        if marker and (raw == headers.get(marker[1]) or not _TAG.search(raw)):
            uid = marker[1]
            if uid not in headers or uid in blocks or raw != headers[uid]:
                raise ValueError(f"工作稿第 {n} 行的问题标题重复或不匹配，请在大纲中调整标题")
            lines = blocks[uid] = []
        elif lines is None:
            raise ValueError(f"工作稿第 {n} 行缺少问题标题，请基于生成的 draft.txt 副本修改")
        else:
            lines.append(raw)
    if list(blocks) != list(headers):
        raise ValueError("请保留工作稿的所有问题标题和顺序，每句独占一行")
    return blocks


@dataclass
class Previous:
    outline: dict
    lines: dict[str, list[str]]
    locked: set[str]
    version: str
    bindings: dict[str, str] = field(default_factory=dict)
    automatic: dict[str, dict[str, int | None] | None] = field(default_factory=dict)


def _sha256(value: object) -> bool:
    return isinstance(value, str) and bool(re.fullmatch("[a-f0-9]{64}", value))


def _check_automatic(auto, lines: list[str], linked: set[str], claims: set[str]) -> bool:
    if auto is None:
        return not lines
    if not isinstance(auto, dict) or auto.keys() - claims:
        return False
    for uid, n in auto.items():
        if n is None:
            if uid in linked:
                return False
        elif (uid not in linked or type(n) is not int or not 0 <= n < len(lines)
              or not lines[n].endswith(f" [@{uid}]")):
            return False
    return True


def read_previous(folder: Path) -> Previous:
    info = read_json(folder / "synthesis_manifest.json")
    if (not isinstance(info, dict) or type(info.get("schema_version")) is not int
            or info["schema_version"] not in (1, 2)
            or not isinstance(info.get("state"), dict) or digest(info["state"]) != info.get("version")):
        raise ValueError("上一版的版本记录不完整")
    state = info["state"]
    legacy = info["schema_version"] == 1
    fields = {"outline", "draft", "locked", "parent", "inputs"}
    inputs, points = state.get("inputs"), info.get("points")
    if (set(state) != (fields if legacy else fields | {"bindings", "automatic"})
            or state["parent"] is not None and not _sha256(state["parent"])
            or not isinstance(inputs, list) or not isinstance(points, list)
            or any(not isinstance(row, dict) or not all(_sha256(row.get(k)) for k in
                   ("topic_hash", "review_sha256", "screened_sha256", "retained_sha256")) for row in inputs)):
        raise ValueError("上一版的输入或版本记录不完整")
    outline = normalize_outline(read_json(folder / "outline.json"))
    lines = read_draft(folder / "draft.txt", outline)
    locked = state.get("locked")
    if (not isinstance(locked, list) or any(not isinstance(k, str) or k not in lines for k in locked)
            or locked != sorted(set(locked)) or len(points) != len(lines)
            or state.get("outline") != digest(outline) or state.get("draft") != digest(lines)):
        raise ValueError("上一版的大纲或工作稿已变化，请保留原目录，在副本上修改")
    bindings, automatic = state.get("bindings", {}), state.get("automatic", {})
    if not legacy and any(not isinstance(table, dict) or table.keys() != lines.keys()
                          for table in (bindings, automatic)):
        raise ValueError("上一版的问题绑定不完整")
    for spec, point in zip(outline["points"], points, strict=True):
        key, claims = spec["id"], set(spec["claims"])
        linked = point.get("linked") if isinstance(point, dict) else None
        if (not isinstance(linked, list) or any(not isinstance(k, str) or k not in claims for k in linked)
                or len(linked) != len(set(linked)) or point.get("id") != key
                or point.get("locked") is not (key in locked)
                or key in locked and (point.get("exported") is not True or not lines[key] or set(linked) != claims)):
            raise ValueError("上一版的问题、关联或锁定记录不一致")
        if not legacy and (not _sha256(bindings[key]) or
                           not _check_automatic(automatic[key], lines[key], set(linked), claims)):
            raise ValueError("上一版的证据绑定或自动行记录有误")
    # Without provenance, preserve every line and require a fresh unlocked review.
    return Previous(outline, lines, set(locked), info["version"], bindings, automatic)


@dataclass
class Sentence:
    text: str
    refs: list[Claim]
    issues: list[tuple[str, str]] = field(default_factory=list)


@dataclass
class Block:
    item: Assignment
    lines: list[str]
    sentences: list[Sentence]
    changes: str
    locked: bool = False
    issues: list[tuple[str, str]] = field(default_factory=list)
    binding: str = ""
    # None marks an intentionally blank block. Within a map, None marks
    # an unavailable automatic claim that may be restored on a later run.
    automatic: dict[str, int | None] | None = None

    def findings(self):
        for level, reason in self.issues:
            yield 0, level, reason
        for n, sentence in enumerate(self.sentences, 1):
            for level, reason in sentence.issues:
                yield n, level, reason

    @property
    def exportable(self) -> bool:
        return bool(self.sentences) and not any(
            level == "阻止" or (level == "待确认" and not self.locked)
            for _, level, _ in self.findings())


def _numbers(text: str) -> Counter:
    normalized = normalize_scientific_text(text).replace("−", "-")
    values = Counter(r.key for r in readings(normalized))
    values.update(re.sub(r"\s+", "", x) for x in _NUMBER.findall(normalized))
    return values


def _has_marker(text: str) -> bool:
    return ("[@" in text or NUMERIC_GROUPS.search(text) is not None
            or any(_CITED_ID.search(m[0]) for m in BRACKETS.finditer(text)))


def has_citation(text: str) -> bool:
    # Word conversion sees the original text. Claim matching drops zero-width spaces.
    return _has_marker(text) or ("\u200b" in text and _has_marker(text.replace("\u200b", "")))


def _quantity_findings(text: str, refs: list[Claim]):
    """Use the original card and context for each unambiguously attributed reading."""
    actual = readings(text)
    if not actual and classify_quantity_signal(text) == QuantitySignal.NONE:
        return
    quantitative = [r for r in refs if r.data["kind"] == "quantitative"]
    if not quantitative:
        yield "阻止", "疑似定量结论缺少已审定量依据"
        return
    if len(quantitative) == 1:
        parts = [(text, quantitative[0])]
    else:
        owners = defaultdict(set)
        for i, claim in enumerate(quantitative):
            for value in readings(claim.text):
                owners[value.key].add(i)
        parts = []
        for clause in _BREAKS.split(text):
            values = readings(clause)
            if not values:
                continue
            # Do not pool cards across studies. When a clause cannot be
            # attributed, keep its ambiguity visible to the reviewer.
            choices = set.intersection(*(owners[value.key] for value in values))
            if len(choices) == 1:
                parts.append((clause, quantitative[next(iter(choices))]))
            else:
                yield "待确认", "同一分句的读数无法唯一对应到一项研究，请分开写明各自的对象和依据"
    for clause, claim in parts:
        data = claim.data
        check = check_quantities(clause, data["context"], data["evidence"], data.get("attribution"))
        for issue in check["issues"]:
            yield "阻止", f'{ISSUE_TEXT.get(issue, "请核对数值和原文")}（{claim.uid}）'


def _negation_change(text: str, source: str) -> tuple[str, str] | None:
    if bool(_NEGATION.search(text)) == bool(_NEGATION.search(source)):
        return None

    def remaining(value: str) -> str:
        return re.sub(r"[\s。.!！？?]+", "", _NEGATION.sub("", value)).casefold()

    if remaining(text) == remaining(source):
        return "阻止", "只增删了否定词，可能颠倒原意，请重新核对并修订论点"
    return "待确认", "否定表述发生变化，核对是否把未观察到差异写成了肯定结论"


def _line(line: str, allowed: dict[str, Claim], all_ids: set[str]) -> Sentence:
    marker = _TAG.search(line)
    if not marker:
        return Sentence(line, [], [("阻止", "句末缺少有效的论点编号")])
    text = line[:marker.start()].strip()
    ids = [k.strip()[1:] for k in marker[1].split(",")]
    sentence = Sentence(text, [allowed[k] for k in ids if k in allowed])
    note = sentence.issues.append
    if not text or has_citation(text):
        reason = "正文为空或夹有额外引文，请仅在句末填写论点编号"
        if "\u200b" in text:
            reason += "。正文含不可见的零宽空格（U+200B），请核对方括号内的标记"
        note(("阻止", reason))
    if _UNSAFE.search(text) or _HEADER.fullmatch(text):
        note(("阻止", "正文含不可显示字符或问题标题，请检查原文"))
    if len(ids) != len(set(ids)):
        note(("阻止", "同一句重复标注论点编号"))
    for key in ids:
        if key not in allowed:
            reason = "未关联到本问题或不符合条件" if key in all_ids else "不是当前已审论点"
            note(("阻止", f"{key} {reason}"))
    if sentence.issues:
        return sentence
    if sum(bool(re.search(r"\w", part)) for part in split_sentences(text)) > 1:
        note(("阻止", "一行含多句话，请逐句标注依据"))
    exact = len(ids) == 1 and text == sentence.refs[0].text
    if not exact:
        source = " ".join(r.text for r in sentence.refs)
        if _numbers(text) - _numbers(source):
            note(("阻止", "出现已审表述中没有的数字或单位，请核对数值、方向及条件"))
        else:
            sentence.issues.extend(dict.fromkeys(_quantity_findings(text, sentence.refs)))
        if len(ids) == 1 and (negation := _negation_change(text, source)):
            note(negation)
        if _CAUSAL.search(text):
            note(("待确认", "核对因果表述，区分观察关联和直接验证"))
        if _COMPARISON.search(text):
            note(("待确认", "核对比较方向、基线、样本和统计依据"))
        note(("待确认", "表述有改写或综合，逐项核对原句、否定词和适用范围"))
    if any(not r.pdf for r in sentence.refs):
        note(("提示", "含仅依据摘要的论点，请回查全文"))
    return sentence


def revision_state(blocks: list[Block]) -> dict:
    return {"bindings": {b.item.uid: b.binding for b in blocks},
            "automatic": {b.item.uid: b.automatic for b in blocks}}


CHANGE_COLUMNS = ["问题编号", "状态", "核对事项", "原顺序", "现顺序", "增加的论点", "移除的论点",
                  "新增或改写行", "移除或替换行", "当前锁定"]
_POINT_FIELDS = {"section": "章节", "question": "问题", "terms": "检索词", "dois": "指定 DOI",
                 "role": "文献用途", "min_papers": "篇数", "pdf": "全文要求",
                 "quantitative": "定量要求", "claims": "关联论点"}


def revision_notes(outline: dict, blocks: list[Block], previous: Previous | None) -> list[dict]:
    """Compare by question ID. A removal leaves a pointer, never a copy of a discarded sentence."""
    if previous is None:
        return []
    prior = {p["id"]: (n, p) for n, p in enumerate(previous.outline["points"], 1)}
    current = {b.item.uid: (n, b) for n, b in enumerate(blocks, 1)}
    result = []
    surviving = [key for key in prior if key in current]
    reordered = {a for a, b in zip(surviving, (k for k in current if k in prior), strict=True) if a != b}
    for key in dict.fromkeys([*current, *prior]):
        old_pos, old = prior.get(key, ("", {}))
        new_pos, block = current.get(key, ("", None))
        new = block.item.spec if block else {}
        changes = []
        before = previous.lines.get(key, [])
        after = block.lines if block else []
        lines_changed = before != after
        if old and block:
            if previous.outline["title"] != outline["title"]:
                changes.append("综述题目")
            if previous.outline["sources"] != outline["sources"]:
                changes.append("检索来源")
            if key in reordered:
                changes.append("问题顺序")
            changes.extend(label for field, label in _POINT_FIELDS.items() if old[field] != new[field])
            if key not in previous.bindings:
                changes.append("旧版缺少证据绑定")
            elif previous.bindings[key] != block.binding:
                changes.append("证据依据")
            if lines_changed:
                changes.append("工作稿")
            if (key in previous.locked) != block.locked:
                changes.append("已锁定" if block.locked else "已解锁")
            if not changes:
                continue
        old_claims, new_claims = old.get("claims", ()), new.get("claims", ())
        added = removed = ""
        if old_claims != new_claims:
            old_ids, new_ids = set(old_claims), set(new_claims)
            added = " ".join(k for k in new_claims if k not in old_ids)
            removed = " ".join(k for k in old_claims if k not in new_ids)
        state = "新增" if not old else "移除" if not block else "变更"
        inserted = deleted = 0
        if lines_changed:
            count_before, count_after = Counter(before), Counter(after)
            inserted = sum((count_after - count_before).values())
            deleted = sum((count_before - count_after).values())
        result.append(dict(zip(CHANGE_COLUMNS, (
            key, state, "、".join(changes), old_pos, new_pos, added, removed, inserted, deleted,
            "是" if block and block.locked else "否" if block else "",
        ), strict=True)))
    return result


def _binding(item: Assignment) -> str:
    # Ignore run numbers and the paper's other claims. The reference digest
    # covers the validated bibliography, and data includes the evidence cards.
    fields = ("topic_hash", "record_key", "record_hash", "reference_sha256", "role")
    return digest({row.uid: [{k: row.paper[k] for k in fields}, row.data] for row in item.linked})


def _inherit(item: Assignment, prior: dict | None, previous: Previous | None,
             edited: list[str] | None) -> tuple[list[str], dict[str, int | None] | None]:
    defaults = {r.uid: f"{r.text} [@{r.uid}]" for r in item.linked}
    claims = item.spec["claims"]
    old = previous.lines[item.uid] if previous and prior else []
    auto = previous.automatic.get(item.uid) if previous and prior else {}
    if edited is not None:
        if not edited and (old or not prior or auto is None):
            return [], None
        # A copied line can remain automatic only if it was automatic before.
        # Repeated identical lines have ambiguous authorship. Preserve both.
        positions = {line: n for n, line in enumerate(edited)}
        counts = Counter(edited)
        kept = {}
        for uid, n in (auto or {}).items():
            if n is None and uid in item.rejected:
                kept[uid] = None
            elif n is not None and uid in defaults and counts[old[n]] == 1:
                kept[uid] = positions[old[n]]
        return edited, kept
    if auto is None and not old:
        return [], None
    indices = {n: uid for uid, n in (auto or {}).items() if n is not None}
    wanted = (set(auto or {}) | (set(claims) - set(prior["claims"] if prior else []))) & set(claims)
    lines, generated = [], {}
    original_order = [auto[k] for k in prior["claims"] if auto and auto.get(k) is not None] if prior else []
    if original_order != list(range(len(old))):
        # Keep manual text in place, replacing or dropping only generated slots.
        for n, line in enumerate(old):
            if n not in indices:
                lines.append(line)
            elif (uid := indices[n]) in defaults:
                generated[uid] = len(lines)
                lines.append(defaults[uid])
    for uid in claims:
        if uid in wanted and uid not in generated:
            generated[uid] = len(lines) if uid in defaults else None
            if uid in defaults:
                lines.append(defaults[uid])
    return lines, generated


# Preserve the order of existing hints. Compare only fields the claim checks recognize.
_COMPARISON_FIELDS = tuple(dict.fromkeys((
    "metric", "unit", "comparator", "time", "scale", "host", "cultivation", "medium", *CHECKED_CONTEXT_FIELDS,
)))


def _contexts(rows: list[Claim]) -> None | str:
    values = [r.data["context"] for r in rows if r.data["kind"] == "quantitative"]
    if len(values) < 2:
        return None
    reference = values.pop()
    differences = []
    for key in _COMPARISON_FIELDS:
        value = reference.get(key)
        for context in values:
            if context.get(key) != value:
                differences.append(key)
                break
    if differences:
        return "勿直接排名，请核对 " + "、".join(differences)
    return "同字段不保证可比，请核对研究对象、样本和对照"


def review_draft(items: list[Assignment], all_ids: set[str], previous: Previous | None,
                 edited: dict[str, list[str]] | None, lock: set[str], unlock: set[str],
                 *, title: str | None = None) -> list[Block]:
    """Preserve edits across versions. A lock protects a complete question and its bindings."""
    prior = {p["id"]: p for p in previous.outline["points"]} if previous else {}
    frozen = previous.locked if previous else set()
    current = {item.uid for item in items}
    if lock & unlock or not unlock <= frozen or not lock <= current.intersection(prior):
        raise ValueError("请对上一版已有问题分别指定锁定或解除锁定")
    if frozen - unlock - current:
        raise ValueError("不能删除已锁定问题，请先明确解除锁定")
    blocks = []
    used_cards, used_lines = defaultdict(set), defaultdict(set)
    for item in items:
        key, spec = item.uid, item.spec
        old = previous.lines[key] if previous and key in prior else None
        lines, automatic = _inherit(item, prior.get(key), previous, edited[key] if edited is not None else None)
        binding = _binding(item)
        same = (previous is not None and old == lines and spec == prior.get(key)
                and (title is None or title == previous.outline["title"])
                and previous.bindings.get(key) == binding)
        protected = key in (frozen - unlock | lock)
        if protected and not same:
            raise ValueError(f"{key} 的大纲、证据或表述有变化或缺少旧版绑定，请先解除已有锁定，另存并核对后再锁定")
        linked = {row.uid: row for row in item.linked}
        sentences = [_line(line, linked, all_ids) for line in lines]
        block = Block(item, lines, sentences, "未变" if same else "新增" if old is None else "有修改",
                      protected, binding=binding, automatic=automatic)
        blocks.append(block)
        note = block.issues.append
        for reason in item.gaps:
            note(("阻止", reason))
        if not lines and not item.gaps:
            note(("阻止", "尚未填写句子"))
        cited = {r.uid for sentence in sentences for r in sentence.refs}
        if linked.keys() - cited:
            note(("阻止", "已关联但正文未引用，请补写或调整大纲中的关联"))
        if protected and not block.exportable:
            raise ValueError(f"{key} 存在引用或证据问题，不能维持锁定，请复核上一版并明确解除锁定")
        if warning := _contexts(item.linked):
            note(("提示", warning))
        for row in item.linked:
            for card in row.data["evidence"]:
                # The same locator can be assigned different IDs by different topics.
                locator = (card["source_text_sha256"], card["start"], card["end"])
                used_cards[locator].add((key, row.uid))
        for n, sentence in enumerate(sentences, 1):
            used_lines[sentence.text].add((key, n))
    overlap = {key for group in used_cards.values() if len(group) > 1 for key, _ in group}
    repeated = {key for group in used_lines.values() if len(group) > 1 for key, _ in group}
    for block in blocks:
        if block.item.uid in overlap:
            block.issues.append(("提示", "多个论点或问题共用同一证据位置，勿重复计算为独立研究"))
        if block.item.uid in repeated:
            block.issues.append(("提示", "相同表述重复出现，检查章节分工"))
    return blocks


def draft_text(blocks: list[Block]) -> str:
    return "\n\n".join("\n".join([_heading(b.item.spec), *b.lines]) for b in blocks) + "\n"
