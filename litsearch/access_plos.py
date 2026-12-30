"""PLOS ONE rights printed in older article front matter, separate from the site license."""
from __future__ import annotations

import re
from dataclasses import replace
from xml.etree import ElementTree as ET

from .access_checks import AccessIssue, Reading, _XLINK, _cc_code, parse_xml

NOTICE = ("This is an open access article distributed under the terms of the "
          "Creative Commons Attribution License, which permits unrestricted use, "
          "distribution, and reproduction in any medium, provided the original "
          "author and source are credited.")
DEDICATION = ("This is an open-access article, free of all copyright, and may be freely reproduced, "
              "distributed, transmitted, modified, built upon, or otherwise used by anyone for any lawful purpose. "
              "The work is made available under the Creative Commons CC0 public domain dedication.")
_TYPE = "{http://www.w3.org/1999/xlink}type"


def _bare(container: ET.Element, children: list[str]) -> bool:
    return (not (container.text or "").strip() and [node.tag for node in container] == children
            and not any((node.tail or "").strip() for node in container))


def _checked_link(link: ET.Element) -> str:
    value = link.get(_XLINK, "")
    if _cc_code(value) != "CC BY":
        raise AccessIssue("license_conflict", "期刊原文的许可链接未确认署名许可")
    return "https://" + value.split("://", 1)[1].rstrip("/") + "/"


def _dedicated_article(journal: ET.Element, group: ET.Element) -> bool:
    """An older PLOS ONE format identifies the journal by three IDs, with no license URL."""
    ids = {"nlm-ta": "PLoS ONE", "publisher-id": "plos", "pmc": "plosone"}
    markers = journal.findall("journal-id")
    if (journal.find("journal-title-group") is not None or journal.find("journal-title") is not None
            or len(markers) != len(ids)
            or any(len(e) or set(e.attrib) != {"journal-id-type"} for e in markers)
            or {e.get("journal-id-type"): e.text for e in markers} != ids
            or group.attrib or not _bare(group, ["license"])):
        return False
    grant = group[0]
    return (grant.attrib == {_TYPE: "simple"} and _bare(grant, ["license-p"])
            and not grant[0].attrib and not len(grant[0])
            and " ".join((grant[0].text or "").split()) == DEDICATION)


def article_rights(root: ET.Element, reading: Reading) -> Reading:
    """Called only after the direct journal XML passed identity and content checks."""
    if reading.license_url:
        for line in root.findall("./front/article-meta/permissions/license/license-p"):
            text = " ".join("".join(line.itertext()).split())
            if reading.license_code != "CC0" and "cc0 public domain dedication" in text.casefold():
                raise AccessIssue("license_conflict", "期刊文章的许可链接与正文声明不一致")
        for node in root.findall("./front/article-meta/permissions/license/license-p/ext-link"):
            if ("creativecommons.org/" in node.get(_XLINK, "") or "Creative Commons" in "".join(node.itertext())):
                if _checked_link(node) != reading.license_url:
                    raise AccessIssue("license_conflict", "期刊原文的两处许可不一致")
        return reading

    journal = root.findall("./front/journal-meta")
    rights = root.findall("./front/article-meta/permissions")
    if len(journal) != 1 or len(rights) != 1 or reading.license_code:
        return reading
    for path, expected in (("issn", "1932-6203"), ("publisher/publisher-name", "Public Library of Science")):
        if [e.text for e in journal[0].findall(path)] != [expected]:
            return reading
    group = rights[0]
    if _dedicated_article(journal[0], group):
        return replace(reading, license_code="CC0")
    if [e.text for e in journal[0].findall("journal-title-group/journal-title")] != ["PLoS ONE"]:
        return reading
    if (group.attrib or not _bare(group, ["copyright-year", "copyright-holder", "license"])
            or any(len(e) or e.attrib or not (e.text or "").strip() for e in group[:2])):
        return reading
    if (len(group[0].text) != 4 or not group[0].text.isdecimal()
            or any(term in group[1].text.lower() for term in ("rights reserved", "license", "not permitted"))):
        return reading
    notice = group[2]
    if (notice.attrib not in ({}, {_TYPE: "simple"}) or not _bare(notice, ["license-p"])):
        return reading
    line = notice[0]
    text = " ".join("".join(line.itertext()).split())
    if line.attrib or text not in (NOTICE, NOTICE.replace("open access", "open-access")):
        return reading
    url = ""
    if len(line):
        anchor = line[0]
        if (len(line) != 1 or anchor.tag != "ext-link" or len(anchor)
                or anchor.text != "Creative Commons Attribution License"
                or anchor.get("ext-link-type") != "uri" or anchor.get(_TYPE) != "simple"
                or set(anchor.attrib) != {_XLINK, _TYPE, "ext-link-type"}):
            return reading
        url = _checked_link(anchor)
    # The old statement names the license family only. Never infer a version from a date.
    return replace(reading, license_code="CC BY", license_url=url)


_MONTHS = ("January February March April May June July August September October November December").split()
_NUMBER = re.compile(r"(?i)10\.[0-9]{4,9}(?:/|%2f)")


def _citation(meta: ET.Element, doi: str, first: str, other: str, second: str) -> tuple[str, str, str] | None:
    """Only the journal's own citation followed by the editor and corroborated page footers."""
    dates = meta.findall("pub-date[@pub-type='epub']")
    if len(dates) != 1:
        return None
    for parent, tag in ((dates[0], "year"), (dates[0], "month"), (meta, "volume"), (meta, "issue"),
                        (meta, "elocation-id")):
        if len(parent.findall(tag)) != 1 or len(parent.find(tag)):
            return None
    volume, issue = meta.findtext("volume"), meta.findtext("issue")
    year, month = dates[0].findtext("year"), dates[0].findtext("month")
    number = meta.findtext("elocation-id")
    suffix = doi.rsplit(".", 1)[-1]
    if (not re.fullmatch(r"20[0-9]{2}", year) or not re.fullmatch(r"0?[1-9]|1[0-2]", month)
            or not re.fullmatch(r"[1-9][0-9]?", volume) or not re.fullmatch(r"[1-9]|1[0-2]", issue)
            or number != "e" + suffix.lstrip("0") or not int(suffix)):
        return None
    prefix = f"PLoS ONE {volume}({issue}): {number}. doi:"
    footer = (f"PLOS ONE | www.plosone.org {{}} {_MONTHS[int(month) - 1]} {year} | "
              f"Volume {volume} | Issue {issue} | {number}")
    if not second.rstrip().endswith(footer.format(2)):
        return None
    wrapped = re.compile(re.escape(prefix) +
                         r"(10\.1371/(?:\r?\njournal\.pone\.|journal\.pone ?\.\r?\n)[0-9]{7})(?=\r?\nEditor: )")
    corrected = []
    for text in (first, other):
        match = wrapped.search(text)
        if (not match or not text.rstrip().endswith(footer.format(1)) or len(_NUMBER.findall(text)) != 1
                or "".join(match[1].split()) != doi):
            return None
        corrected.append(text[:match.start(1)] + doi + text[match.end(1):])
    return corrected[0], corrected[1], "首页 DOI 换行。已用两种解析结果核对原文编号、卷期和前两页页脚。"


def _figshare(value: ET.Element, doi: str, first: str, other: str, second: str) -> tuple[str, str, str] | None:
    """Account for versioned deposit links only inside the publisher's data statement."""
    links = []
    if value.attrib or not 1 <= len(value) <= 4:
        return None
    for node in value:
        url = node.text or ""
        if (node.tag != "ext-link" or len(node) or url in links
                or node.attrib != {"ext-link-type": "uri", _XLINK: url, _TYPE: "simple"}
                or not re.fullmatch(r"https://doi\.org/10\.6084/m9\.figshare\.[1-9][0-9]{0,11}\.v[1-9][0-9]{0,3}", url)):
            return None
        links.append(url)
    sentence = " ".join("".join(value.itertext()).split())
    intro = r"All files are available from (?:these databases?|this database): "
    if not re.fullmatch(intro + re.escape(" ".join(links)) + r"\.", sentence):
        return None
    article = "https://doi.org/" + doi
    footer = re.compile(r"(?m)^PLOS ONE \| " + re.escape(article) +
                        r" ([A-Z][a-z]+ [1-9][0-9]?, 20[0-9]{2}) 1 / ([1-9][0-9]{0,3})\r?$")
    header = "Data Availability Statement:"
    # Accept a wrap after 'm9.' and adjacent links, never a split within a record or version number.
    lead = sentence.partition("https://")[0]
    urls = r"\s*".join(re.escape(url).replace(r"m9\.", r"m9\.\s*") for url in links)
    comparison = re.compile(re.escape(header) + r"\s*" + re.escape(lead).replace(r"\ ", r"\s*")
                            + urls + r"\.\r?")
    corrected = []
    for text in (first, other):
        foot = footer.findall(text)
        if (len(foot) != 1 or text.lower().count(header.lower()) != 1 or header not in text
                or text.count("RESEARCH ARTICLE") != 1
                or len(re.findall(re.escape(article) + r"(?=\s|$)", text)) != 2
                or len(_NUMBER.findall(text)) != 2 + len(links)):
            return None
        date, pages = foot[0]
        next_line = f"PLOS ONE | {article} {date} 2 / {pages}"
        if int(pages) < 2 or second.splitlines().count(next_line) != 1:
            return None
        start = text.index(header)
        end = text.find("\nFunding:", start)
        if (start == 0 or text[start - 1] != "\n" or end < 0 or end - start > 800
                or not comparison.fullmatch(text[start:end])):
            return None
        # Keep other text at its original offset for the heading, notice and DOI checks.
        body = start + len(header)
        corrected.append(text[:body] + " " * (end - body) + text[end:])
    return corrected[0], corrected[1], f"已核对期刊 XML、两种 PDF 解析结果和前两页页脚。另有 {len(links)} 个 Figshare 资料编号。"


def _data_reference(meta: ET.Element, doi: str, first: str, other: str, second: str) -> tuple[str, str, str] | None:
    """Require both readers and the original JATS to agree on the deposit links."""
    entries = [e for e in meta.findall("custom-meta-group/custom-meta")
               if e.get("id") == "data-availability" or e.findtext("meta-name") == "Data Availability"]
    if len(entries) != 1:
        return None
    entry = entries[0]
    if (entry.get("id") != "data-availability" or not _bare(entry, ["meta-name", "meta-value"])
            or entry[0].text != "Data Availability" or len(entry[0])):
        return None
    value = entry[1]
    if "Data Availability Statement:" in first:
        return _figshare(value, doi, first, other, second)
    if len(value) != 2:
        return None
    record = value[0].text or ""
    key = re.fullmatch(r"https://zenodo\.org/records/([1-9][0-9]{0,11})", record)
    if not key:
        return None
    code = "10.5281/zenodo." + key[1]
    resolver = "https://doi.org/" + code
    for anchor, url in zip(value, (record, resolver), strict=True):
        if (anchor.tag != "ext-link" or len(anchor) or anchor.text != url
                or anchor.attrib != {"ext-link-type": "uri", _XLINK: url, _TYPE: "simple"}):
            return None
    if " ".join("".join(value.itertext()).split()) != f"All datasets are available at {record} (DOI: {resolver}).":
        return None
    statement = re.compile(
        r"(?m)^Data availability statement: All ?datasets ?are\s+available ?at\s+" + re.escape(record)
        + r" ?\(DOI:\s+https://doi\.org/(" + re.escape(code) + r")\)\.\r?\n(?=RESEARCH ARTICLE\r?$)")
    corrected = []
    for text in (first, other):
        match = statement.search(text)
        copies = len(re.findall(r"https://doi\.org/" + re.escape(doi) + r"(?=\s|$)", text))
        if (not match or copies < 2 or text.count("Data availability statement:") != 1
                or len(_NUMBER.findall(text)) != copies + 1):
            return None
        # Change only the temporary comparison string. The original bytes are never rewritten.
        corrected.append(text[:match.start(1)] + "[dataset]" + text[match.end(1):])
    return corrected[0], corrected[1], f"期刊 XML 和两种 PDF 解析结果一致，另列的 {code} 为数据集 DOI。"


def reconcile(xml: bytes, doi: str, first: str, other: str, second: str) -> tuple[str, str, str] | None:
    """The caller must still run the full identity check on *both* returned readings."""
    if (not re.fullmatch(r"10\.1371/journal\.pone\.[0-9]{7}", doi)
            or any(not 0 < len(t) <= 50_000 or "[[PAGE " in t for t in (first, other))):
        return None
    front = parse_xml(xml).findall("./front/article-meta")
    if len(front) != 1 or [n.text for n in front[0].findall("article-id[@pub-id-type='doi']")] != [doi]:
        return None
    if "data availability statement:" in first.lower():
        return _data_reference(front[0], doi, first, other, second)
    return _citation(front[0], doi, first, other, second)
