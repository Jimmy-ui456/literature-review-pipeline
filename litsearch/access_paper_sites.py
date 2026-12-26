"""First-party JOSS and ACL metadata. Article addresses are built from a single DOI."""
from __future__ import annotations

import re
from dataclasses import dataclass, replace
from datetime import date
from html.parser import HTMLParser

from . import access_registry
from .access_checks import AccessIssue, eligible
from .article_ids import valid_orcid
from .core import doi_url, norm_doi, registry_label, title_notice
from .models import Record
from .net import registry_failed

JOSS = "Journal of Open Source Software"
ACL = "Association for Computational Linguistics"
_JOSS = "https://joss.theoj.org/papers/"
_ACL = "https://aclanthology.org/"
_JOSS_ID = r"10\.21105/joss\.(?!00000)[0-9]{5}"
_ACL_ID = r"10\.18653/v1/20[2-9][0-9]\.[a-z][a-z0-9]*(?:-[a-z0-9]+)*\.[1-9][0-9]{0,4}"
_LICENSE = "https://creativecommons.org/licenses/by/4.0/"
_LICENSES = {_LICENSE, _LICENSE.replace("https:", "http:")}
_NOTICE = re.compile(r"\b(?:withdrawn|retracted|erratum|corrigendum|expression of concern|"
                     r"paper retraction|correction to|superseded by)\b", re.I)


@dataclass(frozen=True)
class Site:
    doi: str
    name: str
    page: str

    @property
    def registry(self) -> str:
        return access_registry.WORKS + self.doi

    @property
    def pdf(self) -> str:
        return self.page.rstrip("/") + ".pdf"

    @property
    def conference(self) -> bool:
        return self.name == "ACL Anthology"


def site(doi: str) -> Site | None:
    if not isinstance(doi, str) or len(doi) > 100:
        return None
    if re.fullmatch(_JOSS_ID, doi):
        return Site(doi, "JOSS", _JOSS + doi)
    if re.fullmatch(_ACL_ID, doi):
        return Site(doi, "ACL Anthology", _ACL + doi.split("/")[-1] + "/")
    return None


def endpoint(url: str) -> bool:
    if url.startswith(access_registry.WORKS):
        item = site(url[len(access_registry.WORKS):])
        return bool(item and item.registry == url)
    if url.startswith(_JOSS):
        item = site(url[len(_JOSS):].removesuffix(".pdf"))
    elif url.startswith(_ACL):
        item = site("10.18653/v1/" + url[len(_ACL):].removesuffix("/").removesuffix(".pdf"))
    else:
        return False
    return bool(item and url in (item.page, item.pdf))


@dataclass(frozen=True)
class Registration:
    site: Site
    title: str
    authors: tuple[str, ...]
    venue: str
    year: str
    date: str
    pages: str
    volume: str = ""
    issue: str = ""
    effective: str = ""
    families: tuple[str, ...] = ()
    orcids: tuple[str, ...] = ()
    event_month: int = 0
    pdf_authors: tuple[str, ...] = ()
    legacy_joss: bool = False

    def receipt(self) -> dict:
        data = {"registry": self.site.registry, "page": self.site.page, "version": "vor",
                "license": "CC BY 4.0", "license_url": _LICENSE}
        if self.site.conference:
            data.update(policy=_ACL + "faq/copyright/", page_range=self.pages)
        else:
            data.update(effective=self.effective)
        return data


def _journal_relation(rel: object, doi: str) -> bool:
    """The review and the software release are not alternative copies of this paper."""
    if not isinstance(rel, dict) or set(rel) != {"has-review", "references"}:
        return False
    review = "https://github.com/openjournals/joss-reviews/issues/" + str(int(doi.split(".")[-1]))
    other = rel["references"]
    if (rel["has-review"] != [{"id-type": "uri", "id": review, "asserted-by": "subject"}]
            or not isinstance(other, list) or len(other) != 1 or not isinstance(other[0], dict)):
        return False
    ref = other[0].get("id")
    return (isinstance(ref, str) and bool(re.fullmatch(r"10\.5281/zenodo\.[1-9][0-9]{1,12}", ref))
            and other[0] == {"id-type": "doi", "id": ref, "asserted-by": "subject"})


def _compact(value: str) -> str:
    return " ".join(value.split())


def author_spacing(name: str) -> str:
    """Treat adjacent capital initials like J.R. as J. R. without folding any letters."""
    return re.sub(r"(?<!\w)([A-Z]\.)(?=[A-Z]\.(?: |[A-Z]\.|$))", r"\1 ", name)


def _field(obj: dict, name: str) -> str:
    value = obj.get(name)
    if not isinstance(value, str) or not value.strip():
        raise ValueError
    return _compact(value)


_MONTHS = ("", "January", "February", "March", "April", "May", "June", "July",
           "August", "September", "October", "November", "December")


def _workshop_month(event, venue: str, year: int) -> int:
    """An event name and its proceedings are comparable only with independent matching event metadata."""
    if (not isinstance(event, dict) or registry_failed(event) or event.get("name") != venue
            or not venue.startswith("The ") or " Workshop " not in venue):
        return 0
    for month in range(1, 13):
        date_parts = {"date-parts": [[year, month]]}
        if all(event.get(k) == date_parts and all(type(t) is int for t in event[k]["date-parts"][0])
               for k in ("start", "end")):
            return month
    return 0


def _journal_urls(primary: object, links: object, source: Site) -> bool:
    """Match one complete deposit pattern. Fetch only the canonical HTTPS pair in Site."""
    if primary == source.page:
        pdf = source.pdf
    elif primary == source.page.replace("https://", "http://"):
        # Older deposits use an archive path containing the article suffix twice.
        suffix = source.doi.split("/")[1]
        pdf = f"http://www.theoj.org/joss-papers/{suffix}/10.21105.{suffix}.pdf"
    else:
        return False
    return links == [{"content-type": "application/pdf", "content-version": "vor",
                      "intended-application": "text-mining", "URL": pdf}]


def _citation(work: dict, record: Record, source: Site, effective: str) -> Registration:
    title = _compact(registry_label(work["title"][0]))
    names = work["author"]
    primary = work["resource"]["primary"]
    journal = work["container-title"]
    if (not isinstance(names, list) or not 1 <= len(names) <= 200
            or not isinstance(journal, list) or len(journal) != 1 or not isinstance(journal[0], str)
            or not journal[0].strip() or not isinstance(primary, dict) or registry_failed(primary)
            or registry_failed(work["resource"]) or any(
                not isinstance(a, dict) or registry_failed(a) or a.get("suffix") or a.get("name") for a in names)):
        raise ValueError
    authors = tuple(_field(a, "given") + " " + _field(a, "family") for a in names)
    venue, pages = _compact(registry_label(journal[0])), _field(work, "page")
    parts, = work["published"]["date-parts"]
    if (not isinstance(parts, list) or not parts or not all(type(i) is int for i in parts)
            or any(work.get(k, work["published"]) != work["published"]
                   for k in ("issued", "published-print", "published-online"))
            or not 2016 <= parts[0] <= date.today().year):
        raise ValueError
    year = str(parts[0])
    if (_compact(record.title).removesuffix(".") != title.removesuffix(".") or title.endswith("..")
            or title_notice(title) or (record.year and record.year != year)
            or (record.pages and record.pages != pages) or (record.journal and record.journal != venue)
            or (record.authors and tuple(record.authors) != authors)):
        raise AccessIssue("version_conflict", "作者、题名、年份或出版位置不符")
    if source.conference:
        key = source.doi.split("/")[-1]
        if (work["publisher"] != ACL or primary.get("URL") not in {
                source.page.rstrip("/"), source.page, "https://www.aclweb.org/anthology/" + key}
                or len(parts) != 1 or not key.startswith(year + ".") or record.standard_numbers
                or work.get("link") or work.get("alternative-id") or work.get("ISSN")
                or record.issue or record.volume or record.article_number
                or not re.fullmatch(r"[1-9][0-9]{0,5}-[1-9][0-9]{0,5}", pages)):
            raise ValueError
        start, end = map(int, pages.split("-"))
        if not 2 <= end - start + 1 <= 60:
            raise ValueError
        return Registration(source, title, authors, venue, year, year, pages,
                            families=tuple(_field(a, "family") for a in names),
                            event_month=_workshop_month(work.get("event"), venue, parts[0]))

    volume, issue = _field(work, "volume"), _field(work, "issue")
    if (venue != JOSS or work["publisher"] != "The Open Journal"
            or work.get("alternative-id") != [source.doi] or work.get("ISSN") != ["2475-9066"]
            or (record.standard_numbers and set(record.standard_numbers) != {"2475-9066"})
            or (record.volume and record.volume != volume) or (record.issue and record.issue != issue)
            or record.article_number not in ("", pages) or work.get("article-number", pages) != pages
            or not all(re.fullmatch(r"[1-9][0-9]{0,4}", n) for n in (volume, issue))
            or pages != str(int(source.doi.split(".")[-1])) or len(parts) != 3
            or date(*parts) > date.today()
            or not _journal_urls(primary.get("URL"), work.get("link"), source)):
        raise ValueError
    return Registration(source, title, authors, venue, year, date(*parts).strftime("%Y/%m/%d"),
                        pages, volume, issue, effective,
                        legacy_joss=primary["URL"] != source.page,
                        orcids=tuple(a["ORCID"] if isinstance(a.get("ORCID"), str) else "" for a in names))


def registration(data: dict, record: Record) -> Registration:
    source = site(norm_doi(record.doi))
    if not source or record.pmcid or record.pmid or not eligible(record):
        raise AccessIssue("not_applicable", "缺少可核对的正式出版 DOI")
    try:
        if source.conference:
            work = access_registry.registered_work(data, record, platform=source.name, prefix="10.18653",
                                                   member="1643", kind="proceedings-article")
            if "license" in work:
                access_registry._effective(work["license"])
            return _citation(work, record, source, "")
        work, start = access_registry.registered_version(data, record, platform=source.name, prefix="10.21105",
                                                        member="8722", permitted_relation=_journal_relation)
        return _citation(work, record, source, start)
    except AccessIssue:
        raise
    except (ValueError, KeyError, TypeError, OverflowError, OSError) as exc:
        raise AccessIssue("version_conflict", "出版登记与正式版页面、许可或卷页不符") from exc


class _Page(HTMLParser):
    def __init__(self):
        super().__init__()
        self.fields: dict[str, list[str]] = {}
        self.canonical: list[str] = []
        self.licenses: set[str] = set()
        self.links: list[str] = []
        self.visible: list[str] = []
        self.skip = ""

    def handle_starttag(self, tag, attrs):
        if self.skip:
            return
        if tag in {"script", "style", "template", "noscript"}:
            self.skip = tag
            return
        if tag not in ("meta", "a", "link"):
            return
        data = dict(attrs)
        if len(data) != len(attrs) or any(k in data and not isinstance(data[k], str)
                                          for k in ("name", "property", "href", "content", "rel")):
            raise ValueError
        if tag == "meta":
            if "name" in data and "property" in data and data["name"] != data["property"]:
                raise ValueError
            key = (data.get("name") or data.get("property") or "").strip().casefold()
            if key.startswith("citation_") or key in {"og:url", "og:title"}:
                self.fields.setdefault(key, []).append(_compact(data.get("content", "")))
        else:
            roles = data.get("rel", "").lower().split()
            url = data.get("href", "")
            if "license" in roles:
                self.licenses.add(url)
            if "canonical" in roles:
                self.canonical.append(url)
            if tag == "a":
                self.links.append(url)

    def handle_endtag(self, tag):
        if self.skip == tag:
            self.skip = ""

    def handle_data(self, data):
        if not self.skip:
            self.visible.append(data)


def _initials_with_id(page: _Page, visible: str, label: str, expected: str, orcid: str) -> bool:
    """JOSS occasionally lowercases the second of two initials. The PDF still needs the original byline."""
    fixed, count = re.subn(r"(?<!\w)([A-Z]\.) ?([a-z])\.(?= )",
                           lambda m: m[1] + " " + m[2].upper() + ".", label)
    if count != 1 or fixed != expected:
        return False
    return _profile_matches(page, visible, label, orcid)


def _profile_matches(page: _Page, visible: str, label: str, orcid: str) -> bool:
    key = orcid.removeprefix("https://orcid.org/")
    if (not orcid.startswith("https://orcid.org/") or not valid_orcid(key)
            or visible.count(label + " ( " + key + " )") != 1 or visible.count(key) != 1):
        return False
    profile = "/papers/by/" + label.replace(".", "%2E")
    if page.links.count(profile) != 1:
        return False
    i = page.links.index(profile) + 1
    return i < len(page.links) and page.links[i] in (orcid, "http://orcid.org/" + key)


def _extra_initials(page: _Page, paper: Registration, visible: str, names: list[str]) -> bool:
    """An omitted middle initial needs every profile, full name and ORCID in order."""
    if (paper.site.conference or len(paper.orcids) != len(names) or not names
            or len(set(paper.orcids)) != len(names) or names == list(paper.authors)):
        return False
    profiles = ["/papers/by/" + label.replace(".", "%2E") for label in names]
    if [url for url in page.links if url.startswith("/papers/by/")] != profiles:
        return False
    byline = []
    for label, name, uri in zip(names, paper.authors, paper.orcids, strict=True):
        parts = label.split()
        if label != name and (len(parts) != 3 or not re.fullmatch(r"[A-Z]\.", parts[1])
                              or not parts[0].isalpha() or not parts[2].isalpha()
                              or parts[0] + " " + parts[2] != name):
            return False
        if not _profile_matches(page, visible, label, uri):
            return False
        byline.append(label + " ( " + uri.removeprefix("https://orcid.org/") + " )")
    return visible.count(", ".join(byline)) == 1


def _check_authors(page: _Page, paper: Registration, visible: str) -> tuple[Registration, tuple[str, ...]]:
    names = page.fields.get("citation_author", [])
    if len(names) != len(paper.authors):
        raise AccessIssue("author_conflict", "出版页面与登记作者人数不一致")
    if _extra_initials(page, paper, visible, names):
        return replace(paper, pdf_authors=tuple(names)), (
            "网页署名比登记多中间名首字母。已逐位核对网页与登记的 ORCID，PDF 需与网页完整署名一致。",)
    notes = []
    for i, (label, name) in enumerate(zip(names, paper.authors, strict=True)):
        if author_spacing(label) == author_spacing(name):
            continue
        if (paper.site.conference or len(paper.orcids) != len(names)
                or paper.orcids.count(paper.orcids[i]) != 1
                or not _initials_with_id(page, visible, label, name, paper.orcids[i])):
            raise AccessIssue("author_conflict", "出版页面与登记作者或顺序不一致")
        notes.append(f"第 {i + 1} 位作者的缩写大小写有变化，网页与登记标注的 ORCID 一致，署名另核对 PDF。")
    return paper, tuple(notes)


def confirm_page(raw: bytes, paper: Registration) -> tuple[str, ...]:
    return confirm_edition(raw, paper)[1]


def confirm_edition(raw: bytes, paper: Registration) -> tuple[Registration, tuple[str, ...]]:
    """Check the exact publication, not merely the domain or a licence in the site footer."""
    page = _Page()
    try:
        if len(raw) > 1_000_000:
            raise ValueError
        page.feed(raw.decode("utf-8-sig"))
        page.close()
        if page.skip:
            raise ValueError
    except (ValueError, AssertionError) as exc:
        raise AccessIssue("invalid_metadata", "出版页面结构异常") from exc
    source = paper.site
    fields = page.fields
    visible = _compact(" ".join(page.visible))
    if _NOTICE.search(visible):
        raise AccessIssue("notice", "出版页有撤回、勘误或版本提示")
    if (fields.get("citation_doi") != [source.doi] or fields.get("og:url") != [source.page]
            or fields.get("citation_pdf_url") != [source.pdf] or source.pdf not in page.links
            or fields.get("citation_title") != [paper.title] or fields.get("og:title") != [paper.title]
            or (page.canonical and page.canonical != [source.page])):
        raise AccessIssue("identifier_conflict", "出版页面、题名或 PDF 标识符不符")
    edition, notes = _check_authors(page, paper, visible)
    if (not page.licenses or not page.licenses <= _LICENSES
            or re.search(r"\ball rights reserved\b|\bCC[- ]BY[- ](?:NC|ND|SA)\b", visible, re.I)):
        raise AccessIssue("license_conflict", "出版页许可链接不唯一或不符")
    if source.conference:
        dates = fields.get("citation_publication_date", [])
        venue = fields.get("citation_conference_title")
        if paper.event_month and venue != [paper.venue]:
            volume = "Proceedings of the " + paper.venue[4:]
            expected = f"Volume: {volume} Month: {_MONTHS[paper.event_month]} Year: {paper.year} "
            if (venue == [volume] and expected in visible
                    and dates in ([f"{paper.year}/{paper.event_month}"], [f"{paper.year}/{paper.event_month:02}"])):
                notes += ("ACL 页面列论文集名，已核对登记的研讨会全名、起止年月和论文页码。",)
                venue = [paper.venue]
        if (page.canonical != [source.page] or doi_url(source.doi) not in page.links
                or venue != [paper.venue]
                or len(dates) != 1 or not re.fullmatch(paper.year + r"/(?:0?[1-9]|1[0-2])", dates[0])
                or "Publisher: " + ACL not in visible
                or {"citation_journal_title", "citation_issn", "citation_volume", "citation_issue",
                    "citation_pmid", "citation_pmcid"}.intersection(fields)
                or fields.get("citation_firstpage") != [paper.pages.split("-")[0]]
                or fields.get("citation_lastpage") != [paper.pages.split("-")[1]]):
            raise AccessIssue("version_conflict", "会议、出版机构或页码范围与登记不符")
        if ("Materials published in or after 2016 are licensed on a Creative Commons Attribution 4.0 "
                "International License" not in visible):
            raise AccessIssue("license_unconfirmed", "出版页面未标明该年度的 ACL 许可")
    else:
        expected = {"citation_journal_title": JOSS, "citation_publication_date": paper.date,
                    "citation_volume": paper.volume, "citation_issue": paper.issue, "citation_firstpage": paper.pages,
                    "citation_abstract_html_url": source.page, "citation_issn": "2475-9066"}
        if (any(fields.get(k) != [v] for k, v in expected.items())
                or {"citation_conference_title", "citation_lastpage", "citation_pmid", "citation_pmcid"}.intersection(fields)):
            raise AccessIssue("version_conflict", "期刊、期次或文章号与登记不符")
        if "This work is licensed under a Creative Commons Attribution 4.0 International" not in visible:
            raise AccessIssue("license_unconfirmed", "期刊页面缺少针对本文的许可说明")
    return edition, notes
