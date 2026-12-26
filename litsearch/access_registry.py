"""Validate a publisher's Crossref work and active CC BY 4.0 version-of-record grant."""
from __future__ import annotations

from datetime import date, datetime, timezone
import re
from typing import Callable

from .access_checks import AccessIssue
from .core import doi_url, norm_doi, title_key, title_notice
from .models import Record
from .net import registry_failed

WORKS = "https://api.crossref.org/works/"


def _publication_day(work: dict, expected: str) -> date:
    """Require one independently corroborated date before using a delayed grant."""
    day = date.fromisoformat(expected)
    if expected != day.isoformat():
        raise ValueError
    for field in ("published", "published-online", "issued", "published-print"):
        if field == "published-print" and field not in work:
            continue
        value = work.get(field)
        if (value != {"date-parts": [[day.year, day.month, day.day]]}
                or not all(type(n) is int for n in value["date-parts"][0])):
            raise ValueError
    return day


def checked_timestamp(value: object) -> datetime:
    """Require all three Crossref representations of a past timestamp to agree."""
    if not isinstance(value, dict) or registry_failed(value) or type(value.get("timestamp")) is not int:
        raise ValueError
    stamp = datetime.fromtimestamp(value["timestamp"] / 1000, tz=timezone.utc)
    if (value.get("date-time") != stamp.strftime("%Y-%m-%dT%H:%M:%SZ") or stamp.microsecond
            or value.get("date-parts") != [[stamp.year, stamp.month, stamp.day]]
            or not all(type(n) is int for n in value["date-parts"][0])
            or stamp > datetime.now(timezone.utc)):
        raise ValueError
    return stamp


def _effective(items, publication: date | None = None) -> str:
    """One active CC BY 4.0 VOR grant. Other versions cannot authorise this file."""
    dates = []
    if not isinstance(items, list):
        raise ValueError
    for item in items:
        if (not isinstance(item, dict) or registry_failed(item)
                or item.get("content-version") not in ("vor", "am", "tdm")):
            raise ValueError
        if item["content-version"] != "vor":
            continue
        uri, start = item.get("URL"), item.get("start")
        if (not isinstance(uri, str) or not re.fullmatch(r"https?://creativecommons\.org/licenses/by/4\.0/?", uri)
                or type(item.get("delay-in-days")) is not int or item["delay-in-days"] < 0):
            raise ValueError
        stamp = checked_timestamp(start)
        delay = item["delay-in-days"]
        if publication is not None:
            if (stamp.date() - publication).days != delay or stamp.time() != datetime.min.time():
                raise ValueError
        elif delay:
            raise ValueError
        dates.append(start["date-time"])
    if len(dates) != 1:
        raise ValueError
    return dates[0]


def _preprint_only(relation: object, doi: str) -> bool:
    """A journal deposit can point back to a preprint. Never follow it or accept the inverse."""
    if not isinstance(relation, dict) or set(relation) != {"has-preprint"}:
        return False
    links = relation["has-preprint"]
    if not isinstance(links, list) or len(links) != 1 or not isinstance(links[0], dict):
        return False
    item = links[0]
    key = item.get("id")
    return bool(set(item) == {"id-type", "id", "asserted-by"} and item["id-type"] == "doi"
                and item["asserted-by"] in ("object", "subject") and isinstance(key, str)
                and re.fullmatch(r"10\.[0-9]{4,9}/[a-z0-9][a-z0-9._-]{0,160}", key)
                and key == norm_doi(key) and key != doi)


def registered_work(data: dict, record: Record, *, platform: str, prefix: str, member: str | None,
                    kind: str = "journal-article",
                    permitted_relation: Callable[[object, str], bool] | None = None) -> dict:
    """Check the work and known notices. This does not confer a licence or clear retractions."""
    from .verification import _publication_signals

    doi = norm_doi(record.doi)
    work = data.get("message") if isinstance(data, dict) else None
    if (not doi.startswith(prefix + "/") or not isinstance(work, dict) or data.get("status") != "ok"
            or data.get("message-type") != "work" or registry_failed(data) or registry_failed(work)):
        raise AccessIssue("invalid_response", f"{platform} 出版登记无效")
    if (not isinstance(work.get("DOI"), str) or work["DOI"].casefold() != doi
            or work.get("URL") != doi_url(doi) or work.get("prefix") != prefix
            or work.get("source") != "Crossref"
            or (member is not None and work.get("member") != member)
            or (member is None and (not isinstance(work.get("member"), str)
                                    or not re.fullmatch(r"[1-9][0-9]{0,9}", work["member"])))):
        raise AccessIssue("identifier_conflict", f"{platform} 的出版登记与 DOI 不一致")
    if work.get("type") != kind:
        raise AccessIssue("not_article", "登记的出版类型与所选途径不符")
    titles = work.get("title")
    if (not isinstance(titles, list) or len(titles) != 1 or not isinstance(titles[0], str)
            or not title_key(record.title) or title_key(titles[0]) != title_key(record.title)):
        raise AccessIssue("title_conflict", f"{platform} 的题名与清单不符")
    if (title_notice(titles[0]) or _publication_signals(work, "crossref") != (False, False, True)
            or any(k in work for k in ("updated-by", "update-to", "retraction", "correction"))
            or work.get("is-retracted", False) is not False):
        raise AccessIssue("notice", "出版登记存在更新提示")
    relation = work.get("relation", {})
    if relation != {} and not (permitted_relation and permitted_relation(relation, doi)):
        raise AccessIssue("notice", "出版登记含有待核对的关联版本或更新提示")
    return work


def registered_version(data: dict, record: Record, *, platform: str, prefix: str, member: str | None,
                       permitted_relation: Callable[[object, str], bool] | None = None,
                       publication_day: str = "") -> tuple[dict, str]:
    """Confirm an active journal grant, never an arbitrary download URL."""
    work = registered_work(data, record, platform=platform, prefix=prefix, member=member,
                           permitted_relation=permitted_relation)
    try:
        day = _publication_day(work, publication_day) if publication_day else None
        active = _effective(work.get("license"), day)
    except (ValueError, OverflowError, OSError) as exc:
        raise AccessIssue("license_unconfirmed", "登记中没有确认已生效的正式版 CC BY 4.0 许可") from exc
    return work, active
