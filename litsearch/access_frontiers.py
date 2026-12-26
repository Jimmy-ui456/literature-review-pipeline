"""Read Frontiers article files only through a licensed and identified public journal page."""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date
from html.parser import HTMLParser

from .access_checks import AccessIssue, Publication, Reading, inspect_article, parse_xml
from .access_registry import WORKS, _preprint_only, registered_version
from .core import norm_doi, title_key, title_notice
from .models import Record
from .net import Response, registry_failed

HOST = "www.frontiersin.org"
PAGE_LIMIT = 4 * 1024 * 1024
_SITE = "https://" + HOST + "/"
_DOI = r"10\.3389/[a-z][a-z0-9]{1,18}\.(?:19|20)[0-9]{2}\.[0-9]{4,10}"
_ENTRY = re.compile(re.escape(_SITE) + r"articles?/(" + _DOI + ")/full")
_PAGE = re.compile(re.escape(_SITE) + r"journals/(?!testfieldhumanities/)[a-z][a-z0-9-]{0,80}/articles/("
                   + _DOI + r")/(full|xml|pdf)")
_GRANT = re.compile(r"https?://creativecommons\.org/licenses/by/4\.0/?")
_TYPES = {"Original Research": "research-article", "Methods": "research-article", "Review": "review-article",
          "Systematic Review": "systematic-review", "Case Report": "case-report",
          "Brief Research Report": "brief-report", "Mini Review": "review-article"}


@dataclass(frozen=True)
class Registration:
    doi: str
    entry: str
    issn: str
    volume: str
    number: str
    effective: str
    has_preprint: bool
    published: str = ""


@dataclass(frozen=True)
class Version:
    registration: Registration
    page: str
    article_type: str
    xml: str
    pdf: str
    category: str = ""

    def matches_type(self, kind: str | None) -> bool:
        # The journal uses two XML labels for its Methods category.
        return kind == self.article_type or (self.category == "Methods" and kind == "methods-article")

    def receipt(self) -> dict:
        grant = self.registration
        info = {"url": self.page, "status": "vor", "registry": registry_url(grant.doi),
                "license": "CC BY 4.0", "effective": grant.effective, "has_preprint": grant.has_preprint}
        if self.category:
            info["category"] = self.category
        if grant.published:
            info["published"] = grant.published
        return info


def registry_url(doi: str) -> str:
    return WORKS + doi if re.fullmatch(_DOI, doi) else ""


def endpoint(url: str) -> bool:
    return bool((url.startswith(WORKS) and url == registry_url(url[len(WORKS):]))
                or _ENTRY.fullmatch(url) or _PAGE.fullmatch(url))


def redirect(source: str, target: str) -> bool:
    initial, final = _ENTRY.fullmatch(source), _PAGE.fullmatch(target)
    if not initial:
        return False
    # Older deposits take exactly one same-host /article/ -> /articles/ step.
    if source.startswith(_SITE + "article/"):
        if target == _SITE + "articles/" + initial[1] + "/full":
            return True
    return bool(final and initial[1] == final[1] and final[2] == "full")


def _article_links(relation: object, doi: str) -> bool:
    """The primary work can list its own numbered supplementary parts. Never request their files."""
    if _preprint_only(relation, doi):
        return True
    if not isinstance(relation, dict) or set(relation) != {"has-part"}:
        return False
    parts = relation["has-part"]
    if not isinstance(parts, list) or not 1 <= len(parts) <= 100:
        return False
    seen = set()
    for part in parts:
        if (not isinstance(part, dict) or set(part) != {"id-type", "id", "asserted-by"}
                or part["id-type"] != "doi" or part["asserted-by"] != "subject"
                or not isinstance(part["id"], str)):
            return False
        key = part["id"].removeprefix("https://doi.org/")
        if not re.fullmatch(re.escape(doi) + r"\.s(?!000)[0-9]{3}", key) or key in seen:
            return False
        seen.add(key)
    return True


def _published(work: dict, token: str, year: str, active: str) -> str:
    """A number in a DOI is not the publication date. Require agreement across the deposit."""
    dates = [key for key in ("published", "published-online", "issued") if key in work]
    if not dates and (not year or year == token):
        return ""
    try:
        values = []
        for key in dates:
            stamp = work[key]
            if not isinstance(stamp, dict) or registry_failed(stamp) or not isinstance(stamp.get("date-parts"), list):
                raise ValueError
            parts, = stamp["date-parts"]
            if not isinstance(parts, list) or len(parts) != 3 or any(type(n) is not int for n in parts):
                raise ValueError
            values.append(date(*parts).isoformat())
        if (not values or "published" not in dates or len(set(values)) != 1
                or (year and values[0][:4] != year) or values[0] > date.today().isoformat()
                or (values[0][:4] != token and (len(values) != 3 or values[0] != active[:10]))):
            raise ValueError
        return values[0]
    except (ValueError, OverflowError, TypeError) as exc:
        raise AccessIssue("identifier_conflict", "期刊出版日期与所选书目或登记不一致") from exc


def registration(data: dict, record: Record) -> Registration:
    doi = norm_doi(record.doi)
    if not registry_url(doi):
        raise AccessIssue("not_applicable", "需要支持的 Frontiers 论文 DOI")
    work, active = registered_version(data, record, platform="Frontiers", prefix="10.3389", member="1965",
                                      permitted_relation=_article_links)
    issns, volume, number = work.get("ISSN"), work.get("volume"), work.get("article-number")
    token, identifier = doi.rsplit(".", 2)[1:]
    published = _published(work, token, record.year, active)
    if (work.get("publisher") != "Frontiers Media SA" or work.get("alternative-id") != [doi]
            or not isinstance(issns, list) or len(issns) != 1 or not isinstance(issns[0], str)
            or not re.fullmatch(r"[0-9]{4}-[0-9]{3}[0-9X]", issns[0])
            or (record.standard_numbers and issns[0] not in record.standard_numbers)
            or not isinstance(volume, str) or not re.fullmatch(r"[1-9][0-9]{0,3}", volume)
            or (record.volume and volume != record.volume) or (record.article_number and record.article_number != number)
            or number != str(int(identifier))):
        raise AccessIssue("identifier_conflict", "Frontiers 期刊、年份、卷号或文章编号不符")
    # Similarity-checking links in Crossref are not public download grants.
    resource = work.get("resource")
    primary = resource.get("primary") if isinstance(resource, dict) and not registry_failed(resource) else None
    url = primary.get("URL") if isinstance(primary, dict) and not registry_failed(primary) else None
    if (not isinstance(url, str) or not (_ENTRY.fullmatch(url) or _PAGE.fullmatch(url))
            or not url.endswith("/" + doi + "/full")):
        raise AccessIssue("no_confirmed_link", "没有可核对的 Frontiers 论文入口")
    return Registration(doi, url, issns[0], volume, number, active, "has-preprint" in work.get("relation", {}), published)


_FIELDS = frozenset({"citation_doi", "citation_publisher", "citation_volume", "citation_firstpage",
                     "citation_issn", "citation_title", "citation_article_type", "citation_publication_date", "dc.rights",
                     "citation_fulltext_world_readable", "citation_pdf_url", "citation_xml_url"})


class _Page(HTMLParser):
    """Read the citation block, without using script data, link text or a page-supplied base URL."""

    def __init__(self):
        super().__init__()
        self.fields: dict[str, str] = {}
        self.in_head = self.closed_head = False
        self.files: set[str] = set()
        self.grants: set[str] = set()
        self.citations: list[tuple[str, str]] = []
        self._paragraph: str | None = None

    def handle_starttag(self, tag, attrs):
        if tag == "head":
            if self.in_head or self.closed_head:
                raise AccessIssue("invalid_metadata", "期刊页存在多个文档头")
            self.in_head = True
        if self.closed_head and tag == "p":
            self._paragraph = ""
        if tag not in {"link", "meta", "a"}:
            return
        data = dict(attrs)
        if self.in_head:
            name = (data.get("name") or "").lower()
            if tag == "meta" and name in _FIELDS:
                self._remember(name, data.get("content"), len(attrs))
            elif tag == "meta" and data.get("property") == "og:image":
                self._remember("og:image", data.get("content"), len(attrs))
            elif tag == "link" and data.get("rel") == "canonical":
                self._remember("canonical", data.get("href"), len(attrs))
            else:
                return
            if len(data) != len(attrs):
                raise AccessIssue("invalid_metadata", "期刊元数据属性不唯一")
        elif self.closed_head and tag == "a" and len(data) == len(attrs):
            href = data.get("href") or ""
            if "Summary__doi" in (data.get("class") or "").split():
                self.citations.append((href, (self._paragraph or "").rstrip()))
            if _PAGE.fullmatch(href):
                self.files.add(href)
            if "creativecommons.org/licenses/" in href.lower():
                self.grants.add(href)

    def _remember(self, name, value, count):
        if name in self.fields or not value or count > 32:
            raise AccessIssue("invalid_metadata", "期刊元数据缺失或重复")
        self.fields[name] = value

    def handle_data(self, data):
        if self._paragraph is not None:
            self._paragraph = (self._paragraph + data)[-120:]

    def handle_endtag(self, tag):
        if tag == "p":
            self._paragraph = None
        if tag == "head" and self.in_head:
            self.in_head = False
            self.closed_head = True


def _journal_number(page: _Page, grant: Registration) -> bool:
    """Old layouts put an asset ID in citation_firstpage. Require the actual journal citation."""
    asset = page.fields.get("citation_firstpage", "")
    if not page.citations:
        return asset == grant.number
    if len(page.citations) != 1:
        return False
    href, prefix = page.citations[0]
    if (not re.fullmatch(r"https?://(?:dx\.)?doi\.org/" + re.escape(grant.doi), href)
            or not prefix.endswith(f" {grant.volume}:{grant.number}. doi:")):
        return False
    if asset == grant.number:
        return True
    if (not re.fullmatch(r"[1-9][0-9]{4,9}", asset)
            or not grant.doi.endswith("." + grant.number.zfill(5))):
        return False
    # Only compare the asset identifier in markup. Never request an image.
    slug, _, number = grant.doi.split("/", 1)[1].split(".")
    article = rf"{slug}-0*{grant.volume}-{number}"
    return bool(re.fullmatch(re.escape(_SITE) + r"api/ipx/[a-z0-9=&-]{1,100}/" + re.escape(_SITE)
                             + rf"files/Articles/{asset}/{article}-HTML(?:-r[0-9]+)?/image_m/"
                             + article + r"-g[0-9]+\.jpg", page.fields.get("og:image", "")))


def published(response: Response, grant: Registration, record: Record) -> Version:
    url = response.final_url
    if (response.status != 200 or not isinstance(response.body, bytes) or len(response.body) > PAGE_LIMIT
            or not isinstance(response.content_type, str)
            or response.content_type.split(";")[0].strip().lower() != "text/html"
            or not isinstance(url, str) or not _PAGE.fullmatch(url)
            or (url != grant.entry and not redirect(grant.entry, url))):
        raise AccessIssue("invalid_response", "期刊页地址或响应无效")
    page = _Page()
    try:
        page.feed(response.body.decode("utf-8-sig"))
        page.close()
    except (UnicodeError, AssertionError) as exc:
        raise AccessIssue("invalid_metadata", "期刊网页格式异常") from exc
    fields = page.fields
    if (not page.closed_head or fields.get("canonical") != url or fields.get("citation_publisher") != "Frontiers"
            or fields.get("citation_doi") != grant.doi or grant.doi != norm_doi(record.doi)
            or fields.get("citation_issn") != grant.issn or fields.get("citation_volume") != grant.volume
            or (grant.published and fields.get("citation_publication_date") != grant.published.replace("-", "/"))
            or not _journal_number(page, grant)):
        raise AccessIssue("identifier_conflict", "期刊页与所选论文或出版登记不符")
    title = fields.get("citation_title", "")
    if not title or title_key(title) != title_key(record.title):
        raise AccessIssue("title_conflict", "期刊页题名与书目不符")
    if title_notice(title):
        raise AccessIssue("notice", "期刊页标有出版通知")
    kind = _TYPES.get(fields.get("citation_article_type"))
    if not kind:
        raise AccessIssue("not_article", "期刊未标明支持的文章类型")
    if fields.get("citation_fulltext_world_readable") != "yes" or not page.grants:
        raise AccessIssue("license_unconfirmed", "期刊未明确标注全文开放许可")
    if "dc.rights" in fields:
        page.grants.add(fields["dc.rights"])
    if not all(_GRANT.fullmatch(link) for link in page.grants):
        raise AccessIssue("license_conflict", "期刊页与出版登记的许可不一致")
    xml, pdf = url[:-4] + "xml", url[:-4] + "pdf"
    if fields.get("citation_xml_url") != xml or xml not in page.files:
        raise AccessIssue("no_confirmed_link", "期刊页没有提供一致的原文链接")
    return Version(grant, url, kind, xml, pdf if fields.get("citation_pdf_url") == pdf and pdf in page.files else "",
                   fields["citation_article_type"])


def _license(meta, grant: Registration) -> bool:
    """Match either the legacy xlink or the dated ALI declaration, including simultaneous grants."""
    nodes = meta.findall("permissions/license")
    if len(nodes) != 1:
        return False
    license_node = nodes[0]
    href = license_node.get("{http://www.w3.org/1999/xlink}href")
    links = license_node.findall("{http://www.niso.org/schemas/ali/1.0/}license_ref")
    if links != meta.findall(".//{*}license_ref") or len(links) > 1:
        return False
    if href is not None and not _GRANT.fullmatch(href):
        return False
    if not links:
        return bool(href)
    link = links[0]
    return not len(link) and link.attrib == {"start_date": grant.effective[:10]} and bool(
        _GRANT.fullmatch((link.text or "").strip()))


def _publication_date_matches(meta, published: str) -> bool:
    stamps = [e for e in meta.findall("pub-date") if e.get("date-type") == "pub" or e.get("pub-type") == "epub"]
    if len(stamps) != 1 or stamps[0].get("iso-8601-date", published) != published:
        return False
    for tag, part in zip(("year", "month", "day"), published.split("-")):
        nodes = stamps[0].findall(tag)
        if len(nodes) != 1 or len(nodes[0]) or nodes[0].text not in (part, str(int(part))):
            return False
    return True


def article(raw: bytes, version: Version, record: Record, pub: Publication | None = None) -> Reading:
    tree = parse_xml(raw)
    reading = inspect_article(tree, record, pub.pmcid if pub else "", pub=pub,
                              methods_page=version.category == "Methods")
    grant = version.registration
    front = tree.find("front")
    meta = front.find("article-meta")
    versions = meta.findall("article-version")
    if (not version.matches_type(tree.get("article-type")) or meta.find(".//related-article") is not None
            or len(versions) > 1 or any(
                v.attrib != {"article-version-type": "Version of Record", "vocab": "NISO-RP-8-2008"}
                or len(v) or (v.text or "").strip() for v in versions)):
        raise AccessIssue("version_conflict", "原文版本或文章类型待核对")
    for path, expected in (("journal-meta/issn", grant.issn), ("article-meta/volume", grant.volume),
                           ("article-meta/elocation-id", grant.number)):
        tags = front.findall(path)
        if len(tags) != 1 or len(tags[0]) or (tags[0].text or "").strip() != expected:
            raise AccessIssue("identifier_conflict", "原文的期刊、卷号或文章编号不一致")
    if grant.published and not _publication_date_matches(meta, grant.published):
        raise AccessIssue("version_conflict", "原文电子出版日期与登记或期刊页面不一致")
    if reading.license_code != "CC BY" or not _license(meta, grant):
        raise AccessIssue("license_conflict", "原文未确认正式版 CC BY 4.0 许可")
    return reading



def confirm_counterpart(raw: bytes, version: Version) -> None:
    """An inventory-backed substitute must have the same article number and licence version."""
    tree = parse_xml(raw)
    grant = version.registration
    meta = tree.find("front/article-meta")
    if (meta is None or not version.matches_type(tree.get("article-type"))
            or [e.text for e in meta.findall("volume")] != [grant.volume]
            or [e.text for e in meta.findall("elocation-id")] != [grant.number]
            or grant.issn not in [e.text for e in tree.findall("front/journal-meta/issn")]):
        raise AccessIssue("version_conflict", "两站的文章类型或期刊编号不一致")
    nodes = meta.findall("permissions/license")
    if len(nodes) != 1:
        raise AccessIssue("license_unconfirmed", "开放库原文未标明唯一许可")
    urls = []
    xlink = "{http://www.w3.org/1999/xlink}href"
    if xlink in nodes[0].attrib:
        urls.append(nodes[0].get(xlink))
    for ref in nodes[0].findall("{http://www.niso.org/schemas/ali/1.0/}license_ref"):
        if len(ref) or ref.get("start_date", grant.effective[:10]) != grant.effective[:10] or "end_date" in ref.attrib:
            raise AccessIssue("license_conflict", "开放库原文的许可日期与期刊不符")
        urls.append((ref.text or "").strip())
    if not urls or not all(_GRANT.fullmatch(s) for s in urls):
        raise AccessIssue("license_conflict", "开放库原文与期刊的许可版本不一致")


def spaced_license(first: str, grant: Registration) -> bool:
    """Verify the boxed first-page notice when the font splits words into letters."""
    if not grant.published or first.count("COPYRIGHT ©") != 1:
        return False
    published = date.fromisoformat(grant.published)
    marker = f"doi: {grant.doi} COPYRIGHT © {published.year} "
    _, found, tail = first.partition(marker)
    block, kind, footer = tail.partition(" TYPE ")
    if not found or not kind or len(block) > 1500:
        return False
    months = "January February March April May June July August September October November December".split()
    day = f"{published.day} {months[published.month - 1]} {published.year}"
    if not any(footer == f"{label} PUBLISHED {day} DOI {grant.doi}" for label in _TYPES):
        return False
    # Only collapse the typography of the fixed terms. Require every clause
    # in order, a single copyright holder block and no trailing exceptions.
    notice = (".This is an open-access article distributed under the terms of the Creative Commons "
              "Attribution License (CC BY). The use, distribution or reproduction in other forums is permitted, "
              "provided the original author(s) and the copyright owner(s) are credited and that the original "
              "publication in this journal is cited, in accordance with accepted academic practice. "
              "No use, distribution or reproduction is permitted which does not comply with these terms.")
    owners, full, extra = "".join(block.split()).partition(notice.replace(" ", ""))
    if not full or extra or not re.fullmatch(r"[^\W\d_]+(?:[.,’'\-][^\W\d_]+)*", owners):
        return False
    return not re.search(r"allrightsreserved|non-?commercial|no-?derivatives|share-?alike|CC-?BY", owners, re.I)


def footer_license(first: str, last: str, count: int, grant: Registration, second: str = "") -> bool:
    """Older layouts put the article's copyright block immediately above the last page footer."""
    if count < 2:
        return False
    year = grant.published[:4] or grant.doi.rsplit(".", 2)[1]
    label = f" | Volume {grant.volume} | Article {grant.number}"
    # Preserve printed ligatures and spaces exactly across pages, e.g. "Arti ﬁcial".
    journal = r"Frontiers in [A-Za-z\uFB00-\uFB04 &,-]{2,85} \| www\.frontiersin\.org "
    date = r"[A-Z][a-z]{2,8} " + year + re.escape(label)
    # Some fonts emit the page counter just after the article number. It must
    # equal 1 on the opening page and the actual page count on the last one.
    # Require the same layout, journal, month, volume and article on both.
    opening = re.search(r"\b(" + journal + r")(1 )?(" + date + r")(1?)\b", first)
    if not opening or bool(opening[2]) == bool(opening[4]):
        return False
    marker = (f"{count} " + opening[3]) if opening[2] else (opening[3] + str(count))
    boundary = opening[1] + marker
    if last.count(boundary) != 1:
        return False
    before, _, after = last.partition(boundary)
    if after and not after.startswith(" "):
        return False
    if (len(before) <= 300 and opening[2] and count > 2
            and (opening[1] + "2 " + opening[3]) in second):
        # A few templates emit the entire footer before the page text.
        block = after.rstrip()[-1600:]
        after = ""
    else:
        block = before.rstrip()[-1600:]
    if block.count("Copyright ©") != 1 or f"Copyright © {year} " not in block:
        return False
    # Normalize spaces in the fixed legal boilerplate only, never in article identifiers.
    block = "".join(block[block.index("Copyright ©"):].split())
    if re.search(r"allrightsreserved|non-?commercial|no-?derivatives|share-?alike|CC-?BY-?(?:NC|ND|SA)"
                 r"|creativecommons\.org/licenses/", block + "".join(after.split()), re.I):
        return False
    notice = (". This is an open-access article distributed under the terms of the Creative Commons "
              "Attribution License (CC BY). The use, distribution or reproduction")
    ending = "No use, distribution or reproduction is permitted which does not comply with these terms."
    middle, end, extra = block.partition(ending.replace(" ", ""))
    if not end or block.count("CCBY") != 1 or notice.replace(" ", "") not in middle:
        return False
    # The running header can be extracted before or after the footer.
    # Accept it only when independently repeated on an interior page.
    header = extra or "".join(after.split())
    return not header or (not (extra and after) and count > 2 and len(header) <= 200
                          and "etal." in header and header in "".join(second.split()))
