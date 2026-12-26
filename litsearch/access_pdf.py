"""Check an optional PDF against the open article and the provider's file inventory."""
from __future__ import annotations

from contextlib import contextmanager
import re

from . import access_frontiers, access_paired_pdf, access_paper_sites, access_scielo, access_scielo_article, access_site_pdf
from .access_checks import MAX_ARTICLE_BYTES, AccessIssue, OpenFile, Reading
from .access_plos import NOTICE as _PLOS_NOTICE, reconcile
from .core import norm_doi
from .models import Record
from .pdf_identity import PDF_ISSUES, PdfIdentityHold, pdf_identity_issue, pdf_issue_code, plos_comparison_text
from .table_crosscheck import OpeningIssue, check_opening


class _PdfMismatch(AccessIssue):
    def __init__(self, issue: str):
        super().__init__("pdf_identity", "PDF 首页未能确认题名、唯一 DOI 或出版版本")
        self.issue = issue


def failure_reason(exc: AccessIssue) -> dict[str, str]:
    if isinstance(exc, _PdfMismatch) and exc.issue in PDF_ISSUES:
        return {"reason": exc.code, "identity_issue": exc.issue}
    return {"reason": exc.code}


@contextmanager
def _upright_text(document, index: int):
    """Short-lived PDFium handles for coordinate-specific checks."""
    page = document[index]
    try:
        if page.get_rotation() != 0:
            raise ValueError("unexpected rotation")
        text = page.get_textpage()
        try:
            yield text, page.get_bbox()
        finally:
            text.close()
    finally:
        page.close()


def _crystallography_footer(raw: bytes, record: Record) -> bool:
    """Confirm a short Section E paper whose footer is extracted after the bibliography.

    The opening check must already have accepted the heading and found no DOI.
    A citation in a reference list alone must never identify the document.
    """
    doi = norm_doi(record.doi)
    if (not re.fullmatch(r"10\.1107/s16005368[0-9]{7}[0-9x]", doi)
            or "1600-5368" not in record.standard_numbers or len(record.authors) < 2
            or not re.fullmatch(r"o[1-9]\d{0,4}(?:-o[1-9]\d{0,4})?", record.pages)
            or not re.fullmatch("[0-9]{4}", record.year) or not re.fullmatch("[1-9][0-9]?", record.volume)):
        return False
    name = record.authors[0].split()
    if len(name) < 2 or not name[-1].isalpha():
        return False
    first = record.pages.partition("-")[0]
    expected = (f"{first} {name[-1]} et al. doi:{doi} Acta Cryst. ({record.year}). "
                f"E{record.volume}, {record.pages}")
    try:
        import pypdfium2 as pdfium

        with pdfium.PdfDocument(raw) as doc:
            if doc.get_metadata_value("Title") != record.title:
                return False
            with _upright_text(doc, 0) as (text, box):
                left, bottom, right, top = box
                footer = text.get_text_bounded(left, bottom, right, bottom + (top - bottom) * .05)
                whole = text.get_text_bounded()
    except Exception:
        return False
    ids = re.findall(r"10\.[0-9]{4,9}(?:/|%2f)\S+", whole.lower())
    return (ids == [doi] and "ISSN 1600-5368" in whole and "References" in whole
            and " ".join(footer.split()).replace("–", "-").casefold() == expected.casefold())


def paired_pdf(raw: bytes, entry: OpenFile, record: Record, article: Reading) -> list[str]:
    """Return layout notes for an inventory-backed file, without changing PDF approval."""
    entry.check(raw)
    if not (1_000 <= len(raw) <= MAX_ARTICLE_BYTES and raw.startswith(b"%PDF-")):
        raise AccessIssue("invalid_pdf", "未收到可核对的 PDF 文件")
    try:
        key, notes = check_opening(raw, {"title": record.title, "doi": record.doi,
                                         "article_type": article.article_type})
    except OpeningIssue as exc:
        if (exc.issue == "title" and article.article_type == "research-article" and article.license_url
                and access_paired_pdf.paired_heading(raw, record)):
            return ["首页希腊字母使用单独的数学字体。已核对原始题名、字体、第一作者、卷页和唯一 DOI，请复核符号。"]
        if (exc.issue == "identifier" and article.article_type == "brief-report"
                and article.license_code == "CC BY" and article.license_url == _BY4
                and access_paired_pdf.paired_heading(raw, record, brief=True)):
            return ["首页未印 DOI，已用两种解析结果核对首页题名、作者姓氏及首字母、日期和末页完整引用中的 DOI。"]
        if (exc.issue == "identifier" and article.license_code == "CC BY" and article.license_url
                and article.article_type == "research-article" and _crystallography_footer(raw, record)):
            return ["首页 DOI 排在参考文献后，已核对实际页脚、唯一 DOI、作者、期刊、年份、卷页和文件题名。"]
        if (exc.issue in {"title", "identifier"} and article.license_code == "CC BY" and article.license_url == _BY4
                and article.article_type == "research-article" and access_frontiers.registry_url(norm_doi(record.doi))
                and (extra := _inventory_frontiers(raw, record))):
            return extra
        raise _PdfMismatch(exc.issue) from exc
    except ValueError as exc:
        raise _PdfMismatch("") from exc
    if key != norm_doi(record.doi):
        raise AccessIssue("pdf_identity", "PDF 标识符不符")
    return notes


def _citation_text(first: str, doi: str, notes: list[str]) -> str:
    """Handle a space inside a second printed citation, strictly for the identity comparison."""
    if not re.fullmatch(r"10\.37547/tajet/volume[0-9]+issue[0-9]+-[0-9]+", doi):
        return first
    match = re.search(r"\bDOI[ \t]*:?[ \t]+" + re.escape(doi) + r"(?=\s|$)", first[:2000], re.I)
    if not match:
        return first
    # Require an intact header, an explicit citation label and the complete
    # same identifier again. Do not join digits or ignore other DOI tokens.
    label = re.search(r"\bCite This Article:", first[match.end():], re.I)
    if not label:
        return first
    start = match.end() + label.end()
    link = re.search(r"(?<![\w./])https://doi\.org/(10\.37547/tajet/v) (olume[0-9]+issue[0-9]+-[0-9]+)(?=\s|$)",
                     first[start:start + 800], re.I)
    if not link or (link[1] + link[2]).lower() != doi:
        return first
    notes.append("首页引用行的 DOI 内有空格，去除后与页首完整 DOI 一致。")
    return first[:start + link.end(1)] + first[start + link.start(2):]


_DIGITS = "zero one two three four five six seven eight nine".split()
_TABULAR = re.compile(r"/(" + "|".join(_DIGITS) + r")\.tnum")


def _independent_opening(raw: bytes) -> str:
    """Optional second text decoder. Never create a quote from it."""
    try:
        import pypdfium2 as pdfium

        with pdfium.PdfDocument(raw) as document:
            page = document[0]
            try:
                text = page.get_textpage()
                try:
                    return text.get_text_bounded()
                finally:
                    text.close()
            finally:
                page.close()
    except Exception:
        return ""


def _tabular_digits(raw: bytes, first: str, record: Record, notes: list[str]) -> str:
    """Keep the original unless two independent readings agree on the title and unique DOI."""
    if ".tnum" not in first or len(first) > 50_000:
        return first
    candidate = _TABULAR.sub(lambda m: str(_DIGITS.index(m[1])), first)
    if (".tnum" in candidate or norm_doi(record.doi) not in candidate
            or pdf_identity_issue(record, candidate, require_unique_doi=True)):
        return first
    other = _independent_opening(raw)
    if (not other or "[[PAGE " in other or ".tnum" in other or norm_doi(record.doi) not in other
            or pdf_identity_issue(record, other, require_unique_doi=True)):
        return first
    notes.append("首页含等宽数字字形名，已用另一种解析器独立核对完整题名和唯一 DOI。")
    return candidate


def _inventory_frontiers(raw: bytes, record: Record) -> list[str]:
    """A second parser must confirm the same title and unique DOI independently."""
    from io import BytesIO
    from pypdf import PdfReader

    from .pdf_identity import checked_first_page

    try:
        reader = PdfReader(BytesIO(raw))
        if reader.is_encrypted or len(reader.pages) < 2:
            return []
        first = checked_first_page(reader, reader.pages[0])
        if "[[PAGE " in first:
            return []
        notes: list[str] = []
        decoded = _tabular_digits(raw, first, record, notes)
        header = (r"^TYPE Original Research PUBLISHED [0-9]{1,2} [A-Za-z]+ [0-9]{4} DOI "
                  + re.escape(norm_doi(record.doi)) + r" OPEN ACCESS\b")
        return notes if notes and re.match(header, " ".join(decoded.split())) else []
    except Exception:
        return []


_PLOS_LICENSE = re.compile(r"\b" + re.escape(_PLOS_NOTICE).replace(r"open\ access", "open[- ]access"), re.I)
_RESTRICTED = re.compile(r"\bCC[- ]BY[- ]+(?:NC|ND|SA)\b|creativecommons\.\s*org/licenses/by-"
                         r"|all rights reserved|non[- ]?commercial|no[- ]?derivatives|share[- ]?alike", re.I)


_BY4 = "https://creativecommons.org/licenses/by/4.0/"
_OTHER_VERSION = re.compile(
    r"(?:\bCC[- ]BY |Creative Commons Attribution (?:License )?|creativecommons\.\s*org/licenses/by/)"
    r"(?!4\.0\b)[0-9]+\.[0-9]+", re.I)


def _by4_links(page, *, required: bool = False) -> bool:
    """A missing link is different from a link to conflicting or ambiguous terms."""
    links = page["/Annots"] if "/Annots" in page else []
    if not isinstance(links, list) or len(links) > 512:
        return False
    found = False
    for ref in links:
        item = ref.get_object()
        if item.get("/Subtype") == "/Link" and "/A" in item and item["/A"].get("/S") == "/URI":
            href = str(item["/A"].get("/URI", ""))
            if "creativecommons.org" in href.casefold():
                if href not in (_BY4, _BY4.replace("https:", "http:")):
                    return False
                found = True
    return found or not required


def _plos_packed_license(raw: bytes, record: Record, text: str, notes: list[str], *, checked_text: str = "") -> bool:
    """For a missing space, require every word and punctuation mark in both readings."""
    if len(text) > 50_000 or "Copyright:" not in text:
        return False
    after = text.partition("Copyright:")[2][:600]
    if _PLOS_NOTICE.replace(" ", "") not in after.replace(" ", ""):
        return False
    opening = checked_text or _independent_opening(raw)
    if not 0 < len(opening) <= 50_000 or "[[PAGE " in opening:
        return False
    # Preserve line breaks until the second reading has checked both printed DOIs.
    checked: list[str] = []
    other = plos_comparison_text(opening, norm_doi(record.doi), checked)
    flat = " ".join(other.split())
    if (not _PLOS_LICENSE.search(flat.partition("Copyright:")[2][:600])
            or _RESTRICTED.search(flat) or _OTHER_VERSION.search(flat)
            or pdf_identity_issue(record, other, require_unique_doi=True)):
        return False
    notes.extend(note for note in checked if note not in notes)
    return True


def _plos_margin_license(raw: bytes, reader, doi: str, first: str, second: str) -> bool:
    """Read a notice continuing from the left column of page one to the same column of page two."""
    header = (r"^(PLOS [A-Za-z ]+ \| https://doi\.org/" + re.escape(doi)
              + r" [A-Z][a-z]+ [0-9]{1,2}, [0-9]{4}) 1 / " + str(len(reader.pages)) + r" ")
    match = re.match(header, first)
    if (not match or not second.startswith(f"{match[1]} 2 / {len(reader.pages)} ")
            or _RESTRICTED.search(second) or "Creative Commons Attribution License" not in first):
        return False
    try:
        import pypdfium2 as pdfium

        columns = []
        with pdfium.PdfDocument(raw) as doc:
            for index in (0, 1):
                with _upright_text(doc, index) as (text, box):
                    left, bottom, right, top = box
                    value = text.get_text_bounded(left, bottom + .07 * (top - bottom),
                                                  left + .31 * (right - left), top - .075 * (top - bottom))
                    columns.append(" ".join(value.split()))
    except Exception:
        return False
    notice = _PLOS_LICENSE.search(" ".join(columns))
    return bool(notice and notice.start() < len(columns[0]) < notice.end())


def _scielo_heading(raw: bytes, record: Record) -> bool:
    """Check the heading and unique DOI independently of the PDF content-stream order."""
    try:
        import pypdfium2 as pdfium

        with pdfium.PdfDocument(raw) as doc, _upright_text(doc, 0) as (text, box):
            top_third = text.get_text_bounded(bottom=box[3] - (box[3] - box[1]) / 3)
            return not pdf_identity_issue(record, top_third, require_unique_doi=True)
    except Exception:
        return False


def publisher_pdf(raw: bytes, record: Record, *, plos_notes: list[str] | None = None, plos_license: str = "",
                  elife: bool = False, archive: bool = False, plos_xml: bytes = b"",
                  journal_notes: list[str] | None = None, scielo: access_scielo.Version | None = None,
                  scielo_article: access_scielo_article.Version | None = None,
                  frontiers: access_frontiers.Registration | None = None,
                  paper: access_paper_sites.Registration | None = None) -> int:
    """Require a readable article linked to one DOI and a confirmed CC BY licence."""
    from io import BytesIO
    from pypdf import PdfReader

    from .pdf_identity import checked_first_page
    from .pdf_notation import measurement_text

    if (not 1_000 <= len(raw) <= MAX_ARTICLE_BYTES or not raw.startswith(b"%PDF-")
            or not raw.rstrip().endswith(b"%%EOF")):
        raise AccessIssue("invalid_pdf", "返回内容不是完整的 PDF")
    try:
        reader = PdfReader(BytesIO(raw))
        count = len(reader.pages)
        if count < 2 or reader.is_encrypted:
            raise AccessIssue("body_missing", "文件过短或需要密码")
        first = checked_first_page(reader, reader.pages[0])
        if plos_notes is not None:
            first = plos_comparison_text(first, norm_doi(record.doi), plos_notes)
        if journal_notes is not None and not frontiers and not paper:
            first = _citation_text(first, norm_doi(record.doi), journal_notes)
        if "[[PAGE " in first:
            raise _PdfMismatch("")
        issue = pdf_identity_issue(record, first, require_unique_doi=True)
        alternate = ""
        if (plos_notes is not None and plos_xml and pdf_issue_code(issue) in {"identifier", "conflicting_doi"}
                and not any((frontiers, paper, archive, elife, scielo, scielo_article))):
            doi = norm_doi(record.doi)
            other = plos_comparison_text(_independent_opening(raw), doi, [])
            pair = reconcile(plos_xml, doi, first, other, measurement_text(reader.pages[1]))
            if (pair and not _RESTRICTED.search(" ".join(pair[1].split()))
                    and not pdf_identity_issue(record, pair[1], require_unique_doi=True)):
                first, alternate, note = pair
                issue = pdf_identity_issue(record, first, require_unique_doi=True)
                if not issue:
                    plos_notes.append(note)
        if scielo_article is not None:
            grant = scielo_article.grant
            if (any((plos_notes is not None, elife, archive, scielo, frontiers, paper)) or journal_notes is None
                    or not access_scielo_article.valid_file(scielo_article, scielo_article.pdf)
                    or grant.doi != norm_doi(record.doi)
                    or (grant.last and count != int(grant.last) - int(grant.first) + 1)):
                raise AccessIssue("identifier_conflict", "SciELO 的 PDF 与正文或页码范围不符")
            if issue == PDF_ISSUES["title"] and _scielo_heading(raw, record):
                issue = pdf_identity_issue(record, first, require_unique_doi=True, comparison_page=reader.pages[0],
                                           comparison_notes=journal_notes, centered_heading=True,
                                           verified_journal=grant.journal)
        if (frontiers and journal_notes is not None and pdf_issue_code(issue) in {"title", "identifier"}
                and ".tnum" in first):
            first = _tabular_digits(raw, first, record, journal_notes)
            issue = pdf_identity_issue(record, first, require_unique_doi=True)
        if paper and paper.site.conference and issue == PDF_ISSUES["identifier"]:
            # Only this fixed conference edition omits a DOI. Verify all pages below.
            pass
        elif issue:
            raise _PdfMismatch(pdf_issue_code(issue))
        text = " ".join(first.split())
        if elife and not re.search(r"\bVersion of Record\b", text, re.I):
            raise AccessIssue("version_conflict", "eLife PDF 未标明正式出版版本")
        # Use an explicit article notice, not a CC link in the bibliography.
        notice = re.search(r"\b(?:this (?:is an |article is )?|an )?open[- ]access article\b.{0,220}?"
                           r"\bCC[- ]BY\b", text, re.I)
        if paper:
            if (any((plos_notes is not None, elife, archive, scielo, frontiers)) or journal_notes is None
                    or _OTHER_VERSION.search(text) or _RESTRICTED.search(text)
                    or not _by4_links(reader.pages[0], required=not paper.site.conference)
                    or not _by4_links(reader.pages[1])):
                raise AccessIssue("license_conflict", "PDF 与出版页许可不符或缺少许可链接")
            second = access_site_pdf.verify_pages(reader, first, record, paper, journal_notes)
            if _OTHER_VERSION.search(second) or _RESTRICTED.search(second):
                raise AccessIssue("license_conflict", "PDF 内页的许可与登记不符")
            notice = True
        else:
            second = " ".join(measurement_text(reader.pages[1]).split())
        if scielo_article is not None:
            if (_OTHER_VERSION.search(text + " " + second) or _RESTRICTED.search(text + " " + second)
                    or not _by4_links(reader.pages[0]) or not _by4_links(reader.pages[1])):
                raise AccessIssue("license_conflict", "SciELO 文件的许可与正文不符")
            journal_notes.append("CC BY 4.0 已与出版登记、SciELO 文章页和同版 XML 核对。")
            notice = True
        if archive and (_RESTRICTED.search(second) or not _by4_links(reader.pages[0])
                        or not _by4_links(reader.pages[1]) or _OTHER_VERSION.search(text + " " + second)):
            raise AccessIssue("license_conflict", "PDF 许可与存档列明的 CC BY 4.0 不一致")
        if frontiers:
            notice = re.search(r"\bThis is an open(?:- ?| )access article distributed under the terms of the ?"
                               r"Creative Commons Attribution License \(CC BY(?: 4\.0)?\) ?\.", text, re.I)
            if _OTHER_VERSION.search(text):
                raise AccessIssue("license_conflict", "PDF 许可版本与出版登记不符")
            if frontiers.doi != norm_doi(record.doi):
                raise AccessIssue("identifier_conflict", "期刊登记与 PDF 不符")
            if not notice and access_frontiers.spaced_license(text, frontiers):
                notice = True
                if journal_notes is not None:
                    journal_notes.append("首页许可文字间距异常，完整条款、两处 DOI 和出版日已与正式版核对。")
            if not notice:
                last = " ".join(measurement_text(reader.pages[-1]).split())
                notice = access_frontiers.footer_license(text, last, count, frontiers, second)
                if notice and journal_notes is not None:
                    journal_notes.append("CC BY 声明在末页，已核对首尾两页的期刊、卷号与文章号。")
        if not notice and journal_notes is not None and not frontiers:
            notice = re.search(r"\bThis work is licensed under a Creative Commons Attribution 4\.0 "
                               r"International License \(CC BY 4\.0\)\.", text, re.I)
        if not notice and plos_notes is not None:
            notice = _PLOS_LICENSE.search(text)
            if (not notice and plos_license == _BY4 and not _OTHER_VERSION.search(text + " " + second)
                    and not _RESTRICTED.search(second) and _by4_links(reader.pages[0], required=True)
                    and _by4_links(reader.pages[1])):
                if _plos_margin_license(raw, reader, norm_doi(record.doi), text, second):
                    notice = True
                    plos_notes.append("许可说明延至第二页，已核对两页左栏、DOI、页码及 CC BY 4.0 链接。")
                elif _plos_packed_license(raw, record, text, plos_notes, checked_text=alternate):
                    notice = True
                    plos_notes.append("许可声明有单词粘连，已用第二种解析器核对完整声明、题名、DOI 和 CC BY 4.0 链接。")
        if not notice and elife:
            notice = re.search(r"\bThis article is distributed under the terms of the Creative Commons "
                               r"Attribution License, which permits unrestricted use and redistribution "
                               r"provided that the original author and source are credited\.", text, re.I)
        if scielo is not None:
            if (scielo.doi != norm_doi(record.doi) or scielo.registry != access_scielo.registry_url(scielo.doi)
                    or not access_scielo.endpoint(scielo.file) or scielo.pid not in scielo.file):
                raise AccessIssue("identifier_conflict", "出版登记与 PDF 不符")
            if journal_notes is not None:
                journal_notes.append("CC BY 4.0 来自 Crossref 正式版文件登记，未据首页判定许可。")
        if (not notice and scielo is None) or _RESTRICTED.search(text):
            if scielo is not None:
                raise AccessIssue("license_conflict", "PDF 提示的许可与出版登记不符")
            raise AccessIssue("license_unconfirmed", "未在期刊 PDF 中确认与书目相同的开放许可")
        if len(second) < 300 or len(text) + len(second) < 1_000 or second == text:
            raise AccessIssue("body_missing", "文件可能只有题录或摘要")
    except AccessIssue:
        raise
    except PdfIdentityHold as exc:
        raise _PdfMismatch(pdf_issue_code(str(exc))) from exc
    except Exception as exc:
        raise AccessIssue("pdf_identity", "无法核对期刊 PDF 首页和正文") from exc
    return count
