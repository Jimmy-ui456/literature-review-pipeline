"""Require independent author identity before accepting an index's numeric name suffix."""
from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import date
import re

from .access_checks import AccessIssue
from .article_ids import valid_orcid
from .models import Record

# These are positions in a single byline. The graph's unconfirmed IDs are only leads.
Bindings = tuple[tuple[int, str], ...]


@dataclass(frozen=True)
class Evidence:
    names: tuple[tuple[str, str], ...] = ()
    ids: Bindings = ()
    number: str = ""
    published: tuple[int, ...] = ()


def family_first(indexed: str, display: str) -> tuple[str, str] | None:
    """Compare unabridged names at a fixed position. Never guess where to split 'Given Family'."""
    if indexed.count(",") != 1:
        return None
    family, given = (part.strip() for part in indexed.split(","))
    if not all(re.fullmatch(r"[^\W\d_]{2,}(?:[-'’ ][^\W\d_]{2,})*", p) for p in (family, given)):
        return None
    return (family, given) if (given + " " + family).casefold() == display.casefold() else None


def _suffixed(authors: list[dict], record: Record, indexed: Record) -> Bindings:
    """Never remove a number from a record or equate names on the basis of a suffix alone."""
    if len(record.authors) != len(authors) or len(indexed.authors) != len(authors):
        return ()
    ids = []
    changed = False
    for i, (row, name, linked) in enumerate(zip(authors, record.authors, indexed.authors)):
        if row.get("fullName") != linked or row.get("rank") != i + 1:
            return ()
        pid = row.get("pid")
        if pid is None and name == linked:
            continue
        item = pid.get("id") if isinstance(pid, dict) else None
        if (not isinstance(item, dict) or item.get("scheme") not in ("orcid", "orcid_pending")
                or not valid_orcid(item.get("value"))):
            return ()
        if name != linked:
            if not re.fullmatch(re.escape(name) + r" (?!0000)[0-9]{4}", linked):
                return ()
            changed = True
        ids.append((i, "https://orcid.org/" + item["value"]))
    if not changed or len({uri for _, uri in ids}) != len(ids):
        return ()
    return tuple(ids)


def proposal(authors: list[dict], record: Record, indexed: Record) -> Evidence | None:
    if not 1 <= len(authors) == len(record.authors) == len(indexed.authors):
        return None
    names = tuple(family_first(a, b) for a, b in zip(indexed.authors, record.authors))
    if all(names):
        return Evidence(names=names)
    if not record.pages:
        return None
    ids = _suffixed(authors, record, indexed)
    return Evidence(ids=ids) if ids else None


def confirm_registration(proof: Evidence, work: dict, deposited: Record, record: Record, indexed: Record) -> Evidence:
    """Require the byline in the selected citation, the exact identifiers and one edition."""
    authors = work.get("author")
    if (not isinstance(authors, list) or len(authors) != len(record.authors)
            or not all(isinstance(a, dict) and not (a.get("suffix") or a.get("name"))
                       and isinstance(a.get("family"), str) and isinstance(a.get("given"), str) for a in authors)
            or deposited.authors != record.authors):
        raise AccessIssue("author_conflict", "出版登记未能确认全部署名")
    if proof.names:
        if any((a.get("family", "").casefold(), a.get("given", "").casefold())
               != (last.casefold(), given.casefold()) for a, (last, given) in zip(authors, proof.names, strict=True)):
            raise AccessIssue("author_conflict", "出版登记的姓与名不符")
    elif not proof.ids or tuple((i, a["ORCID"]) for i, a in enumerate(authors) if "ORCID" in a) != proof.ids:
        raise AccessIssue("author_conflict", "出版登记未能逐位确认作者和 ORCID")
    number = record.pages or deposited.article_number
    if not re.fullmatch(r"[1-9][0-9]{0,10}", number):
        raise AccessIssue("version_conflict", "出版登记缺少可供核对的文章号")
    for peer in (indexed, deposited):
        if (peer.title != record.title or peer.journal != record.journal
                or set(peer.standard_numbers) != set(record.standard_numbers)
                or (peer.doi, peer.year, peer.volume, peer.pages) != (
                    record.doi, record.year, record.volume, record.pages)
                or peer.article_number not in ("", number)
                or peer.issue not in ("", record.issue)):
            raise AccessIssue("version_conflict", "作者编号对应的书目与登记不一致")
    published = ()
    stamp = work.get("published-online")
    if isinstance(stamp, dict) and stamp == work.get("published") == work.get("issued"):
        rows = stamp.get("date-parts")
        if (isinstance(rows, list) and len(rows) == 1 and isinstance(rows[0], list) and len(rows[0]) == 3
                and all(type(v) is int for v in rows[0]) and str(rows[0][0]) == record.year):
            try:
                date(*rows[0])
            except (ValueError, OverflowError):
                raise AccessIssue("version_conflict", "出版日期无效") from None
            published = tuple(rows[0])
    return replace(proof, number=number, published=published)


def confirm_xml(proof: Evidence, tree, record: Record, license_url: str):
    """The actual journal XML must attest each ID, name, position and citation."""
    front = tree.find("front")
    meta = front.find("article-meta")

    def values(node, path):
        return [" ".join("".join(e.itertext()).split()) for e in node.findall(path)]

    dates = meta.findall("pub-date")
    issues = values(meta, "issue")
    if not issues and record.issue == "1" and proof.names and proof.published and not record.pages:
        # Continuous publication can omit issue 1. Require the complete online date and journal title.
        online = meta.findall("pub-date[@pub-type='epub']")
        keys = meta.findall("issue-id")
        if (len(online) != 1 or len(dates) != 2 or len(meta.findall("pub-date[@pub-type='collection']")) != 1
                or values(front, "journal-meta/journal-title-group/journal-title") != [record.journal]
                or len(keys) > 1 or any(k.get("pub-id-type") != "pmc-issue-id" or len(k)
                                       or not re.fullmatch(r"[1-9][0-9]{0,12}", k.text or "") for k in keys)
                or meta.find("fpage") is not None
                or any(values(online[0], tag) != [str(expected)]
                       for tag, expected in zip(("year", "month", "day"), proof.published))):
            raise AccessIssue("version_conflict", "缺少期号时需要原文确认完整出版日期和期刊")
    elif issues != [record.issue]:
        raise AccessIssue("version_conflict", "原文期号与登记不符")
    if (license_url != "https://creativecommons.org/licenses/by/4.0/"
            or len(front.findall("journal-meta")) != 1
            or sorted(values(front, "journal-meta/issn")) != sorted(record.standard_numbers)
            or values(meta, "title-group/article-title") != [record.title]
            or values(meta, "volume") != [record.volume]
            or values(meta, "elocation-id") != [proof.number] or not dates
            or any(values(node, "year") != [record.year] for node in dates)):
        raise AccessIssue("version_conflict", "原文未能确认出版登记的刊号、年份、题名、卷期、文章号及许可")
    authors = meta.findall("contrib-group/contrib[@contrib-type='author']")
    observed = []
    if len(authors) != len(record.authors):
        raise AccessIssue("author_conflict", "原文作者人数不符")
    for i, (a, expected) in enumerate(zip(authors, record.authors)):
        given, family = values(a, "name/given-names"), values(a, "name/surname")
        if (len(a.findall("name")) != 1 or len(given) != 1 or len(family) != 1
                or a.find("name/suffix") is not None or a.find("collab") is not None
                or given[0] + " " + family[0] != expected):
            raise AccessIssue("author_conflict", "原文署名与出版登记不一致")
        if proof.names:
            last, first = proof.names[i]
            if (family[0].casefold(), given[0].casefold()) != (last.casefold(), first.casefold()):
                raise AccessIssue("author_conflict", "原文姓与名的分栏不符")
            continue
        for node in a.findall("contrib-id"):
            if (node.get("contrib-id-type") != "orcid" or len(node) or node.get("authenticated") != "true"):
                raise AccessIssue("author_conflict", "未确认原文作者编号")
            observed.append((i, node.text))
    if tuple(observed) != proof.ids:
        raise AccessIssue("author_conflict", "原文没有在同一位置确认 ORCID")
