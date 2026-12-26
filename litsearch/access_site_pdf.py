"""Layout and pagination checks for two fixed first-party PDF editions."""
from __future__ import annotations

import re

from .access_checks import AccessIssue
from .access_paper_sites import ACL, JOSS, Registration, author_spacing, site
from .core import norm_doi
from .models import Record
from .pdf_notation import measurement_text

_LIGATURES = str.maketrans({"ﬀ": "ff", "ﬁ": "fi", "ﬂ": "fl", "ﬃ": "ffi", "ﬄ": "ffl"})
_SEPARATOR = r"(?: ?,? (?:and )?)"
_DOI_MARK = re.compile(r"\bdoi\b|10\s*\.\s*[0-9]{4,9}\s*(?:/|%2f)|\bPM(?:C)?ID\b", re.I)
_JOURNAL_LICENSE = ("License Authors of papers retain copyright and release the work under a Creative "
                    "Commons Attribution 4.0 International License (CC BY 4.0).")


def _legacy_license(first: str) -> bool:
    """Only rejoin the three line breaks of the narrow copyright column."""
    block = re.sub(r"(?m)(copy|un|Attri)-[ \t]*\r?\n[ \t]*(?=right |der |bution )", r"\1", first)
    expected = _JOURNAL_LICENSE.replace("(CC BY 4.0).", "(CC-BY).")
    return _text(block).count(expected) == 1


def _text(s: str) -> str:
    return " ".join(s.translate(_LIGATURES).split())


def _unspace_run(s: str, runs: set[str]) -> str:
    # pypdf can insert whitespace for positive adjustments in a TJ array. Accept the
    # joined spelling only when the original run has no word space at that position.
    if s in runs:
        return s
    matches = [run for run in runs if len(s) > len(run)
               and run.replace(" ", "") == s.replace(" ", "")
               and re.fullmatch(" ?".join(re.escape(c) for c in run), s)]
    return matches[0] if len(matches) == 1 else s


def _capitalized_family_match(text: str, paper: Registration) -> bool:
    """A conference may typeset the family field in capitals. Do not infer surnames from the last word."""
    if not paper.site.conference or len(paper.families) != len(paper.authors):
        return False
    names = []
    for display, family in zip(paper.authors, paper.families, strict=True):
        name = author_spacing(display)
        if re.fullmatch(r"[A-Z][a-z]{1,39}", family) and name.endswith(" " + family):
            names.append(re.escape(name[:-len(family)]) + "(?:" + family + "|" + family.upper() + ")")
        else:
            names.append(re.escape(name))
    return bool(re.fullmatch(_SEPARATOR.join(names), author_spacing(text)))


def _layout(page, paper: Registration, number: int, notes: list[str]) -> str:
    box = page.mediabox
    if (page.rotation or page.cropbox != box or box.left or box.bottom
            or not 590 <= box.width <= 600 or not 838 <= box.height <= 845):
        raise ValueError("unexpected page geometry")
    heading, authors, footers = [], [], []
    runs: dict[tuple, set[str]] = {}

    def operand(op, args, cm, tm):
        if op != b"TJ" or number or not args or not 580 < tm[5] < 750 or list(cm) != [1, 0, 0, 1, 0, 0]:
            return
        # Restrict reconstruction to literal ASCII, word spaces, and small kerns.
        parts = []
        for token in args[0]:
            if isinstance(token, bytes) and token.isascii():
                token = token.decode("ascii")
            if isinstance(token, str) and token.isascii() and token.isprintable():
                parts.append(token)
            elif isinstance(token, (float, int)) and -350 <= token <= -200:
                parts.append(" ")
            elif not isinstance(token, (float, int)) or not 0 <= token <= 150:
                return
        runs.setdefault(tuple(tm), set()).add(_text("".join(parts)))

    def visit(value, cm, tm, font, size):
        s = _text(value)
        if not s:
            return
        x, y = tm[4], tm[5]
        if paper.legacy_joss:
            # Older TeX editions translate the text origin to the page margin.
            if list(cm[:4]) != [1, 0, 0, 1]:
                raise ValueError("unexpected page transform")
            x, y = x + cm[4], y + cm[5]
        if paper.site.conference and 265 <= x <= 310 and 47 <= y <= 59:
            footers.append(s)
        elif number or y < 465:
            return
        elif y > 600 and size >= 13.9:
            heading.append(value if paper.legacy_joss else s)
        elif paper.legacy_joss and y > 600 and size >= 10:
            if (not 11 <= size <= 12.5 or not font
                    or not str(font["/BaseFont"]).endswith(("-Bold", "-Bold-Identity-H"))):
                raise AccessIssue("author_conflict", "旧版软件论文署名区有未识别的文字")
            authors.append((s, tuple(tm)))
        elif (not paper.legacy_joss and 11 <= size <= 12.5 and font and str(font["/BaseFont"]).endswith(("-Medi", "-Bold"))
              and s != ("Abstract" if paper.site.conference else "Summary")):
            authors.append((s, tuple(tm)))
        else:
            return
        if ((not paper.legacy_joss and list(cm) != [1, 0, 0, 1, 0, 0])
                or list(tm[1:4]) != [0, 0, 1] or not 0.95 <= tm[0] <= 1.05
                or not 0 < x < box.width or y >= box.height):
            raise ValueError("unexpected text transformation")

    # Check the second page's body and print footer in one pass over its graphics.
    if number == 1:
        raw = measurement_text(page, observe_text=visit)
    else:
        raw = page.extract_text(visitor_text=visit, visitor_operand_before=operand)
    text = _text(raw)
    if not number:
        title = _text("".join(heading)) if paper.legacy_joss else " ".join(heading)
        if title != paper.title:
            raise AccessIssue("pdf_identity", "首页大字标题与出版登记不符")
        byline = " ".join(s for s, _ in authors)
        names = paper.pdf_authors or paper.authors
        pattern = _SEPARATOR.join(re.escape(author_spacing(a)) for a in names)
        if not re.fullmatch(pattern, author_spacing(byline)):
            joined = " ".join(_unspace_run(s, runs.get(pos, set())) for s, pos in authors)
            if not re.fullmatch(pattern, author_spacing(joined)):
                if not _capitalized_family_match(joined, paper):
                    raise AccessIssue("author_conflict", "PDF 署名或作者顺序与出版登记不符")
                notes.append("会议 PDF 将姓氏排成大写，已逐位比对登记中的姓氏、名字和顺序。")
            if joined != byline:
                notes.append("作者名中的间距已与 PDF 字符排版指令核对。")
    if paper.site.conference:
        expected = int(paper.pages.split("-")[0]) + number
        if footers != [str(expected)]:
            raise AccessIssue("version_conflict", "会议 PDF 印刷页码缺失或不连续")
    else:
        doi = r"/ ?".join(map(re.escape, paper.site.doi.split("/")))
        separator = r"\. "
        if paper.legacy_joss:
            citation, _, counter = raw.rstrip().rpartition("\n")
            if not citation.rstrip().endswith(paper.site.doi) or counter.strip() != str(number + 1):
                raise AccessIssue("version_conflict", "旧版软件论文的 DOI 与单独印刷的页码不符")
            separator = " "
        footer = (re.escape(JOSS) + r" ?, " + paper.volume + r" ?\(" + paper.issue + r"\), " + paper.pages
                  + r"\. https: ?//doi\.org/" + doi + separator + str(number + 1))
        if not re.search(footer + r"$", text):
            raise AccessIssue("version_conflict", "期刊 PDF 的卷期、DOI 或逐页页码不符")
    return text


_MONTH = r"(?:January|February|March|April|May|June|July|August|September|October|November|December)"
_DAY = r"(?:0?[1-9]|[12][0-9]|3[01])"
_DATES = _MONTH + " " + _DAY + r"(?: ?[-–] ?(?:" + _MONTH + " )?" + _DAY + r")?, "


def _workshop_heading(page, text: str, paper: Registration, notes: list[str]) -> str:
    """Undo only spacing inserted after a capital, with a first-party workshop name and a matching PDF kern."""
    if not paper.event_month or text.startswith(paper.venue):
        return text
    observed = text.partition(", pages ")[0].rstrip()
    split = re.match(r"([A-Z]) ([a-z]{2,})\b", observed[4:]) if observed.startswith("The ") else None
    if not split or observed.replace(split[0], split[1] + split[2], 1) != paper.venue:
        return text
    found = []

    def inspect(op, args, cm, tm):
        if (op != b"TJ" or not args or not 28 <= tm[5] <= 43 or list(cm) != [1, 0, 0, 1, 0, 0]
                or list(tm[:4]) != [1, 0, 0, 1] or len(args[0]) < 5):
            return
        start, space, letter, kern, suffix = args[0][:5]
        if (start in ("The", b"The") and isinstance(space, (int, float)) and -350 <= space <= -200
                and letter in (split[1], split[1].encode()) and suffix in (split[2], split[2].encode())
                and isinstance(kern, (int, float)) and 0 < kern <= 150):
            found.append(tuple(tm))

    page.extract_text(visitor_operand_before=inspect)
    if len(found) != 1:
        return text
    notes.append("已用原始 PDF 字距和会议登记核对研讨会名称中多出的空格。")
    return paper.venue + text[len(observed):]


def _conference_marker(text: str, paper: Registration, notes: list[str]) -> bool:
    """ACL prints some track headings without parentheses or a volume label."""
    start, end = paper.pages.split("-")
    tail = (r" ?, pages " + start + r" ?[-–] ?" + end + r"(?: " + _DATES + paper.year
            + r"\.?)? c?©" + paper.year + " " + ACL + r"\b")
    if re.match(re.escape(paper.venue) + tail, text):
        return True
    match = re.fullmatch(r"(Proceedings of the .+) \(Volume ([12]): (Long|Short) Papers\)", paper.venue)
    if not match or not re.search(r"\.acl-" + match[3].lower() + r"\.[0-9]+$", paper.site.doi):
        return False
    stem = re.escape(match[1]) + " "
    label = match[3] + " Papers"
    full = "V ?olume " + match[2] + ": " + label
    if re.match(stem + r"(?:" + full + r"|\(" + full + r"\))" + tail, text):
        notes.append("已核对会议名称、分册号和长短论文分组，卷标的排版间距或括号与登记不同。")
        return True
    if re.match(stem + r"\(" + label + r"\)" + tail, text):
        notes.append("首页按长短论文分组，未印分册号。会议全名、分组、DOI 的组别及页码范围一致。")
        return True
    return False


def verify_pages(reader, first: str, record: Record, paper: Registration, notes: list[str]) -> str:
    """Require the exact edition, a full byline and uninterrupted print pagination."""
    if site(norm_doi(record.doi)) != paper.site or not paper.authors or len(reader.pages) > 60:
        raise AccessIssue("identifier_conflict", "PDF 与本文的出版登记不一致")
    text = _text(first)
    if paper.site.conference:
        start, end = paper.pages.split("-")
        text = _workshop_heading(reader.pages[0], text, paper, notes)
        if (not _conference_marker(text, paper, notes) or len(reader.pages) != int(end) - int(start) + 1
                or _DOI_MARK.search(text)):
            raise AccessIssue("version_conflict", "会议、版权年、标识符或出版页码待核对")
        notes.append("PDF 首页未印 DOI。已核对 Crossref 和 ACL 的 DOI、指定文件、标题、署名、会议和逐页页码。"
                     "CC BY 4.0 依据 ACL 出版页列明的 2016 年起许可政策。")
    else:
        if "DOI: " + paper.site.doi + " Software" not in text:
            raise AccessIssue("identifier_conflict", "软件论文首页缺少正式 DOI")
        if paper.legacy_joss:
            if not _legacy_license(first):
                raise AccessIssue("license_unconfirmed", "旧版软件论文未列明完整 CC BY 4.0 许可")
            notes.append("旧版 JOSS 登记仅用于比对。文件取自当前 HTTPS 出版页，许可栏分行与逐页编号已核对。")
        elif _JOURNAL_LICENSE not in re.sub(r"\( ?CC BY 4\.0 ?\)", "(CC BY 4.0)", text):
            raise AccessIssue("license_unconfirmed", "软件论文 PDF 未列明 CC BY 4.0 许可")
        notes.append("已核对 Crossref 和 JOSS 出版页、PDF 标题、署名、DOI、逐页卷期和 CC BY 4.0 许可。")
    second = ""
    for i, page in enumerate(reader.pages):
        body = _layout(page, paper, i, notes)
        if i == 1:
            second = body
    return second
