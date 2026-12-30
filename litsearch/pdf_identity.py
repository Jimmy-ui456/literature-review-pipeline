"""Conservative checks on the first page, without inserting metadata into quotations."""
from __future__ import annotations

import math
import re

from .core import norm_doi, norm_title, notice_text, title_key
from .models import Record
from .pdf_forms import FormTextHold
from .pdf_notation import measurement_text


class PdfIdentityHold(ValueError):
    """A file-level signal needs human inspection before it can support a quote."""


def pdf_issue_code(message: str) -> str:
    """Expose only known labels in machine-readable receipts."""
    return next((key for key, label in PDF_ISSUES.items() if message == label), "")


_PLOS_WRAP = re.compile(
    r"(?i)(?P<start>https?://doi\.org/10\.1371/(?:journal\.(?:[a-z]+\.)?)?)"
    r"[ \t]*\r?\n[ \t]*(?P<end>(?:journal\.)?(?:[a-z]+\.)?[0-9]+)(?=\s|$)"
)


def _opening_text(text: str) -> str:
    first = re.split(r"\[\[PAGE (?:[2-9]|\d{2,})]]", text, maxsplit=1)[0][:12_000]
    return _REFERENCES.split(first, maxsplit=1)[0]


def duplicate_resolver_text(text: str, page, doi: str, notes: list[str]) -> str:
    """Remove one typesetting space only in a corroborated, repeated resolver URL."""
    if not re.fullmatch(r"10\.2147/[a-z]{2,12}\.s[0-9]{4,12}", doi):
        return text
    opening = _opening_text(text)
    split = re.search(r"(?m)^(https?://(?:dx\.)?doi\.org/10\.2147/[A-Z]{2,12}) (\.S[0-9]{4,12})[ \t]*\r?$",
                      opening)
    if not split:
        return text
    target = split[1] + split[2]
    if norm_doi(target) != doi or not re.search(r"(?m)^DOI:[ \t]+" + re.escape(target) + r"[ \t]*\r?$", opening):
        return text
    # Require the same complete, unambiguous local link too. Do not follow it.
    refs = page["/Annots"] if "/Annots" in page else None
    if not isinstance(refs, list) or len(refs) > 512:
        return text
    resolvers = []
    for ref in refs:
        link = ref.get_object()
        if link.get("/Subtype") != "/Link" or "/A" not in link:
            continue
        action = link["/A"]
        uri = action.get("/URI") if action.get("/S") == "/URI" else None
        if isinstance(uri, str) and re.match(r"(?ai)^https?://(?:dx\.)?doi\.org/", uri):
            resolvers.append(uri)
    if resolvers != [target]:
        return text
    notes.append("首页重复印刷的 DOI 中有一个空格，合并后与完整 DOI 和文件内的链接一致。")
    return text[:split.end(1)] + text[split.start(2):]


def plos_comparison_text(text: str, doi: str, notes: list[str]) -> str:
    """Join a wrapped *second* citation for comparison only. Require an intact DOI too."""
    if not re.fullmatch(r"10\.1371/journal\.[a-z]+\.[0-9]+", doi):
        return text
    opening = _opening_text(text)
    full = re.search(r"(?<![\w./])https?://doi\.org/" + re.escape(doi) + r"(?=\s|$)", opening, re.I)

    def joined(match: re.Match) -> str:
        candidate = match["start"] + match["end"]
        if not full or norm_doi(candidate) != doi:
            raise PdfIdentityHold("PDF 首页换行处的 DOI 无法与完整编号核对")
        return candidate

    normalized = _PLOS_WRAP.sub(joined, opening)
    # Older PLOS ONE issues repeat the article number in the citation.
    # The intact footer and both printed copies of that number must agree.
    legacy = re.fullmatch(r"10\.1371/journal\.pone\.([0-9]{7})", doi)
    if legacy and re.search(r"(?im)^[ \t]*PLOS ONE[ \t]*\|[ \t]*DOI:[ \t]*" +
                            re.escape(doi) + r"(?=\s|$)", opening):
        citation = (r"(?im)^([ \t]*PLOS ONE [0-9]{1,2}\([0-9]{1,2}\): e" + legacy[1] +
                    r"\. doi:[ \t]*10\.1371/journal\.)[ \t]*\r?\n[ \t]*(pone\." + legacy[1] + r")(?=\s|$)")
        normalized = re.sub(citation, r"\1\2", normalized)
    normalized += text[len(opening):]
    if normalized != text:
        notes.append("首页另有一处换行的 PLOS 引用，合并后与完整 DOI 一致。")
    return normalized


# The review queue only displays these fixed labels, never paths or parser errors.
PDF_ISSUES = {
    "notice": "PDF含撤回或更新通知标记，请核对文件版本",
    "overlay": "PDF首页有整页透明图层覆盖文字，请核对水印和版本",
    "clipped": "PDF首页嵌入图形的文字与裁切范围待核对，请查看原页",
    "contents": "PDF可能是目录，请核对正文",
    "supplement": "检测到补充材料标记，请核对正文",
    "title": "PDF首页未匹配完整题名，请核对正文",
    "comment": "PDF可能是对该文的评论或答复，请核对正文",
    "identifier": "PDF首页未匹配 DOI 或 PMID，请核对正文",
    "conflicting_doi": "PDF 首页出现其他 DOI，请核对正文和版本",
}
BODY_FORM_HOLD = "PDF正文嵌入图形的文字与裁切范围待核对，已暂停自动摘录 Results。"


# A top-of-page label is different from mentioning corrections in the abstract.
_SECTION = re.compile(r"(?im)^[ \t]*(?:abstract|introduction|results|摘要|引言|结果)(?:\s|[:：]|$)")
_REFERENCES = re.compile(
    r"(?im)^[ \t]*(?:\d+[. \t]+)?(?:references?|bibliography|literature cited|参考文献)[ \t:：.]*\r?$"
)
_WORK = r"(?:article|paper|publication)"
_STATUS = r"(?:retracted|withdrawn)"
_NOTICE = re.compile(
    r"(?im)^[ \t]*(?:[\[(【][ \t]*)?(?:"
    r"(?:(?:author|publisher|editor(?:ial)?)(?:['’]s)?[ \t]*)?(?:notice[ \t]+of[ \t]+)?"
    r"(?:correction(?![ \t]+of[ \t]+\w)|corrigendum|erratum|addendum|withdrawal|retraction|republication)"
    r"(?:[ \t]*(?:notice|note))?"
    r"|(?:editor(?:ial)?(?:['’]s)?[ \t]*)?(?:expression|note)[ \t]*of[ \t]*concern"
    rf"|{_STATUS}(?:[ \t]+{_WORK})?|{_WORK}[ \t]+{_STATUS}"
    r")(?=[ \t]*(?:[)\]】.:\-–—]|(?:to|of|for|regarding)\b|in[ \t]*:|[“\"‘']|$))"
    r"|^[ \t]*(?:[【\[(][ \t]*)?(?:本文|编者|编辑部|出版者|作者)?已?(?:撤稿|撤回|更正|勘[误誤]|关注)"
    r"(?:[声聲]明|公告|通知|启事|通告|表|文章|[论論]文)?[ \t]*(?:[):\]】《。]|$)"
    rf"|^[ \t]*(?:(?:this|the)\s+)?{_WORK}\s+(?:has\s+been|was|is)\s+(?:(?:now|formally)\s+)?{_STATUS}\b"
    rf"|[\[(【][ \t]*(?:{_STATUS}(?:[ \t]+{_WORK})?|(?:本文)?已?撤[稿回])[ \t]*[)\]】]"
)
_CONTENTS = re.compile(r"(?im)^[ \t]*(?:(?:table[ \t]+of[ \t]+)?contents|目[ \t]*录)[ \t:：]*\r?$")
_REPLY = re.compile(r"(?:commentson|commenton|replyto|responseto|editorialon|correctionof)$")
_SUPPLEMENT = re.compile(r"supplementary (?:material|information)|supporting information|additional file", re.I)


def _front_matter_issue(text: str, expected_title: str = "") -> str:
    opening = notice_text(text[:2400]).replace("\r", "\n")
    front = _SECTION.split(opening, maxsplit=1)[0]
    # Some exports merge a label and the cited title onto a single line.
    # A title boundary is required before treating a bare prefix as a stamp.
    expected = norm_title(expected_title).casefold()
    prefix = front.casefold().partition(expected)[0] if expected else ""
    if _NOTICE.search(front) or (prefix[-1:].isspace() and _NOTICE.search(prefix.rstrip())):
        return PDF_ISSUES["notice"]
    if label := _CONTENTS.search(front):
        # An article title can begin with the word Contents on a separate line.
        if not (expected.startswith("contents ") and
                norm_title(front[label.start():]).casefold().startswith(expected)):
            return PDF_ISSUES["contents"]
    if _SUPPLEMENT.search(text[:1500]):
        return PDF_ISSUES["supplement"]
    return ""


def checked_first_page(reader, page) -> str:
    """Inspect the same snapshot as the text. Do not decode arbitrary embedded images."""
    title = getattr(getattr(reader, "metadata", None), "title", None)
    if isinstance(title, str) and (issue := _front_matter_issue(title)):
        raise PdfIdentityHold(issue)
    box = getattr(page, "mediabox", None)
    if box is None:
        return page.extract_text()
    seen_text = overlay = False

    def inspect(op, operands, matrix, _text_matrix):
        nonlocal seen_text, overlay
        if op in (b"Tj", b"TJ", b"'", b'"'):
            seen_text = True
        if not seen_text or overlay or op != b"Do" or not operands:
            return
        # A masked image painted over the page can carry a stamp absent
        # from the text layer. Ignore small logos and backgrounds below text.
        a, b, c, d, x, y = matrix
        width, height = float(box.width), float(box.height)
        if (not width or not height or abs(a * d - b * c) < .90 * width * height
                or abs(x + (a + c) / 2 - (float(box.left) + width / 2)) > .05 * width
                or abs(y + (b + d) / 2 - (float(box.bottom) + height / 2)) > .05 * height):
            return
        resources = page["/Resources"]
        if "/XObject" in resources and operands[0] in resources["/XObject"]:
            item = resources["/XObject"][operands[0]]
            overlay = item.get("/Subtype") == "/Image" and ("/SMask" in item or "/Mask" in item)

    try:
        text = measurement_text(page, observe=inspect)
    except FormTextHold as exc:
        raise PdfIdentityHold(PDF_ISSUES["clipped"]) from exc
    if overlay:
        raise PdfIdentityHold(PDF_ISSUES["overlay"])
    return text


def _printed_doi_matches(expected: str, match: re.Match) -> bool:
    """Only trim literal prose delimiters. Never strip encoded DOI punctuation."""
    proxy = match["url"] or ""
    printed = match["doi"]
    candidate = norm_doi(proxy + printed)
    if not proxy and not candidate.startswith(expected):
        # Preserve the historical typesetting allowance for bare PDF text.
        # It must not alter a machine-readable resolver path.
        candidate = re.sub(r"[‐‑‒–—−]", "-", candidate)
    if candidate == expected:
        return True
    if not candidate.startswith(expected) or (proxy and re.search(r"[?#]", printed)):
        return False
    extra = candidate[len(expected):]
    if not printed.endswith(extra):
        return False
    closing_quote = {'"': '"', "'": "'", "“": "”", "‘": "’"}.get(match["quote"])
    spare = {end: candidate.count(end) - candidate.count(start) for start, end in ("()", "[]", "{}", "<>")}
    for char in reversed(extra):
        if char == closing_quote:
            closing_quote = None
        elif char in ".,;:!。；，：！？":
            continue
        elif spare.get(char, 0) > 0:
            spare[char] -= 1
        else:
            return False
    return True


def _compact_title(key: str) -> tuple[str, set[int]]:
    """Tolerate missing spaces within printed words, keeping number and word edges."""
    chunks: list[str] = []
    boundaries = {0}
    size = 0
    for word in key.split():
        if chunks and chunks[-1][-1].isdecimal() and word[0].isdecimal():
            chunks.append(" ")
            size += 1
            boundaries.add(size)
        chunks.append(word)
        size += len(word)
        boundaries.add(size)
    return "".join(chunks), boundaries


def _title_position(page: str, boundaries: set[int], title: str, *, limit: int = 2000) -> int:
    if sum(char.isalnum() for char in title) < 25:
        return -1
    start = page.find(title)
    while 0 <= start <= limit:
        end = start + len(title)
        if start in boundaries and end in boundaries:
            # A separate symbol can change a printed number even when whitespace
            # separates them, e.g. "≤ 5" or "50 %".
            prefix = start > 0 and title[0].isdecimal() and page[start - 1] in "<>=≤≥≠≈±∓+-×÷/^"
            suffix = end < len(page) and (page[end] in "%‰‱°+#^" or
                                         title[-1].isdecimal() and page[end] in "-:×÷/±∓*")
            if not prefix and not suffix:
                return start
        start = page.find(title, start + 1)
    return -1


def _printed_heading(page, title: str, *, centered: bool = False, journal: str = "") -> bool:
    """A late text stream can paint the title first. Require the complete, prominent heading."""
    if page.rotation or page.user_unit != 1:
        return False
    box = page.cropbox
    top, height = float(box.top), float(box.height)
    left, right = float(box.left), float(box.right)
    runs: list[tuple[str, float, float, float]] = []
    subheads: list[tuple[str, float, float, float]] = []
    regular = math.inf
    visible = True
    states = []

    def operand(op, args, _cm, _tm):
        nonlocal visible
        if op == b"q":
            states.append(visible)
        elif op == b"Q":
            visible = states.pop() if states else False
        elif op == b"Tr" and args[0] != 0:
            visible = False
        elif op == b"gs":
            resources = page["/Resources"].get("/ExtGState")
            ext = resources.get_object().get(args[0]) if resources else None
            if ext:
                state = ext.get_object()
                visible &= state.get("/ca", 1) == 1 and state.get("/SMask", "/None") == "/None"
            else:
                visible = False

    def visit(value, cm, tm, _font, size):
        nonlocal regular
        if not value.strip() or cm[1] or cm[2] or tm[1] or tm[2] or min(cm[0], cm[3], tm[0], tm[3], size) <= 0:
            return
        x, y = cm[4] + tm[4] * cm[0], top - (cm[5] + tm[5] * cm[3])
        points = size * cm[3] * tm[3]
        if points < 12 or y > height / 3:
            return
        if points < 15:
            if not (centered and journal):
                return
            if not _font or not str(_font.get("/BaseFont", "")).endswith("-Bold"):
                regular = min(regular, y)
                return
            if not any(c.isalnum() for c in value):
                return
        if (not visible or not all(map(math.isfinite, (x, y, points))) or not left <= x < right
                or not points <= y or len(runs) + len(subheads) >= 64):
            raise PdfIdentityHold("无法确认页首大字标题")
        (runs if points >= 15 else subheads).append((value, x, y, points))

    page.extract_text(visitor_text=visit, visitor_operand_before=operand)
    # Some multilingual journals print a large masthead above the bold
    # primary title and regular translations. Only the two-parser path
    # with an independently verified journal may select that title.
    if (centered and journal and len(runs) == 1 and runs[0][0].strip() == journal
            and runs[0][3] >= 24 and runs[0][2] <= height / 8):
        if (not subheads or subheads[0][2] <= runs[0][2] + 12
                or subheads[-1][2] >= regular or subheads[-1][2] >= height / 4):
            return False
        runs = subheads
    if not runs or max(p for _, _, _, p in runs) - min(p for _, _, _, p in runs) > 0.5:
        return False
    # Only permit varying indents when a second parser has also confirmed the top third.
    indent = 0.06 * (right - left) if centered else 3
    if centered and not left <= runs[0][1] <= left + (right - left) / 3:
        return False
    for (_, old_x, old_y, _), (_, x, y, points) in zip(runs, runs[1:]):
        if abs(y - old_y) < 0.5:
            if x < old_x:
                return False
        elif not (0.7 * points <= y - old_y <= 1.8 * points and abs(x - runs[0][1]) <= indent):
            return False
    heading, _ = _compact_title(title_key(" ".join(value for value, *_ in runs)))
    return heading == title


def pdf_identity_issue(record: Record, text: str, *, require_unique_doi: bool = False,
                       comparison_page=None, comparison_notes: list[str] | None = None,
                       centered_heading: bool = False, verified_journal: str = "") -> str:
    """Return an actionable reason when first-page identity is not confirmed."""
    opening = _opening_text(text)
    if issue := _front_matter_issue(opening, record.title):
        return issue
    # Preserve a printed sign split across lines in a parenthesized name.
    # Never change the input to the notification, DOI or quotation checks.
    heading = opening
    if comparison_page is not None and require_unique_doi:
        heading = re.sub(r"(?<=\)-)\r?\n(?=[0-9])", "", opening)
        if heading != opening and comparison_notes is not None:
            comparison_notes.append("核对题名时保留了右括号后、数字前的连字符，只合并其后的换行。")
    normalized, boundaries = _compact_title(title_key(heading))
    title, _ = _compact_title(title_key(record.title))
    start = _title_position(normalized, boundaries, title)
    if start < 0 and comparison_page is not None and require_unique_doi and norm_doi(record.doi):
        candidate = _title_position(normalized, boundaries, title, limit=5000)
        if candidate > 2000 and _printed_heading(comparison_page, title, centered=centered_heading,
                                                journal=verified_journal):
            start = candidate
            if comparison_notes is not None:
                comparison_notes.append("首页文字提取顺序与排版不同，已核对页首大字标题和完整 DOI。")
    if start < 0:
        return PDF_ISSUES["title"]
    if _REPLY.search(normalized[:start]):
        return PDF_ISSUES["comment"]
    if record.doi:
        expected = norm_doi(record.doi)
        matches = re.finditer(
            r"""(?<![\w./])(?P<quote>["'“‘])?(?P<url>(?ai:https?://(?:dx\.)?doi\.org/))?"""
            r"(?P<doi>10\.[0-9]{4,9}(?:/|%2[fF])[^\s\x00-\x1f]+)", opening,
        )
        if expected and require_unique_doi:
            found = False
            for match in matches:
                if not _printed_doi_matches(expected, match):
                    return PDF_ISSUES["conflicting_doi"]
                found = True
            if found:
                return ""
        elif expected and any(_printed_doi_matches(expected, match) for match in matches):
            return ""
    elif record.pmid and re.search(r"(?i)PMID\s*:?\s*" + re.escape(record.pmid) + r"\b", opening):
        return ""
    return PDF_ISSUES["identifier"]


def pdf_matches_record(record: Record, text: str) -> bool:
    """Text-only opening-page check. File checks also inspect title metadata and overlays."""
    return not pdf_identity_issue(record, text)
