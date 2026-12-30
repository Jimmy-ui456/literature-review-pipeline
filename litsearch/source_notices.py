"""Retain explicitly labelled source notices separately from verification.

An empty later query must not erase an earlier signal. A source flag alone is
not independent confirmation that a particular publication was retracted.
"""
from __future__ import annotations

import re


RELATED_WORK = {
    "retraction": "撤稿通知", "correction": "更正通知", "corrigendum": "更正通知", "erratum": "更正通知",
    "expression of concern": "关注声明", "withdrawal": "撤回通知", "addendum": "补充通知",
    "retraction in": "撤稿通知", "retraction of": "被撤稿原文",
    "retracted and republished in": "撤稿后重发的版本", "retracted and republished from": "被撤稿原文",
    "erratum in": "更正通知", "erratum for": "被更正原文",
    "expression of concern in": "关注声明", "expression of concern for": "声明涉及的原文",
    "update in": "更新版", "update of": "原版本",
    "republished in": "再版", "republished from": "原版本",
    "corrected and republished in": "更正后再版", "corrected and republished from": "被更正原文",
    "reprint in": "重印版", "reprint of": "原版本", "addendum in": "补充通知", "addendum to": "通知涉及的原文",
}
_KINDS = {kind.replace(" ", ""): kind for kind in RELATED_WORK}
_ORIGINAL = {"retraction in", "retracted and republished in", "retraction flag"}
# These labels are attached to a *different* record that points at the work.
# Keep the observed direction instead of inventing a reverse database entry.
BATCH_TARGETS = {
    "retraction of": "撤稿通知", "retracted and republished from": "撤稿后重发的版本",
    "erratum for": "更正通知", "expression of concern for": "关注声明",
    "corrected and republished from": "更正后再版", "update of": "更新版", "addendum to": "补充通知",
}
NON_NOTICE_LINKS = frozenset({
    "comment in", "comment on", "preprint in", "preprint of", "original report in",
    "summary for patients in", "dataset use reported in", "dataset described in",
    "associated dataset", "associated publication", "cites",
})
INCOMPLETE = "incomplete"


def typed_notices(links: list[dict]) -> bool:
    return any(link["type"] != INCOMPLETE for link in links)


def incomplete_notices(links: list[dict]) -> bool:
    return any(link["type"] == INCOMPLETE for link in links)


def notice_kind(value: str) -> str:
    """Map spaced labels and compact XML spellings such as RetractedandRepublishedFrom."""
    words = re.sub(r"(?<=[a-z])(?=[A-Z])", " ", value.strip())
    kind = re.sub(r"[\s_-]+", " ", words.casefold().rstrip(":")).strip()
    return _KINDS.get(kind.replace(" ", ""), kind)


def article_link(source: str, kind: object, pmid: object, own: str) -> dict[str, str] | None:
    """Keep typed links, never a reference's title, arbitrary label or other ID."""
    if not isinstance(kind, str) or (name := notice_kind(kind)) not in RELATED_WORK:
        return None
    link = {"source": source, "type": name}
    if pmid != own and isinstance(pmid, str) and re.fullmatch(r"[1-9][0-9]{0,15}", pmid):
        link["pmid"] = pmid
    return link


def crossref_links(payload: dict) -> list[dict[str, str]]:
    """Keep the direction. An update-to link belongs to the notice itself."""
    from .core import norm_doi

    own = norm_doi(payload.get("DOI"))
    links = []
    for relation in ("updated-by", "update-to"):
        entries = payload.get(relation, [])
        if not isinstance(entries, list):
            raise ValueError("Invalid Crossref update list")
        for row in entries:
            if not isinstance(row, dict) or not isinstance(row.get("type"), str) or not row["type"].strip():
                raise ValueError("Invalid Crossref update link")
            kind = notice_kind(row["type"])
            # Unknown labels still warrant review. Never copy free text from a response.
            link = {"source": "crossref", "relation": relation, "type": kind if kind in RELATED_WORK else "update"}
            target = norm_doi(row.get("DOI"))
            if target and target != own:
                link["doi"] = target
            links.append(link)
    return distinct_links(links)


def checked_link(link: dict) -> bool:
    if "related_doi" in link:
        from .core import norm_doi
        provider = link.get("provider") if link.get("source") == "batch" else link.get("source")
        if (provider != "pubmed" or not isinstance(link.get("type"), str) or link["type"] not in BATCH_TARGETS
                or not (link.get("pmid") or link.get("target_id"))
                or not link["related_doi"] or norm_doi(link["related_doi"]) != link["related_doi"]):
            return False
        link = {key: value for key, value in link.items() if key != "related_doi"}
    if link.get("source") == "batch":
        if (set(link) != {"source", "provider", "type", "target_id", "notice_id"}
                or not all(isinstance(value, str) for value in link.values())
                or not link["target_id"] or link["target_id"] == link["notice_id"]):
            return False
        identifiers = (link["target_id"], link["notice_id"])
        if link["provider"] == "crossref":
            from .core import norm_doi
            return ((link["type"] in RELATED_WORK or link["type"] == "update")
                    and all(norm_doi(value) == value for value in identifiers if value))
        if link["provider"] == "pubmed" and link["target_id"].startswith("10.") and not link["notice_id"]:
            from .core import norm_doi
            return link["type"] in BATCH_TARGETS and norm_doi(link["target_id"]) == link["target_id"]
        return (link["provider"] in ("pubmed", "europepmc") and link["type"] in BATCH_TARGETS
                and all(re.fullmatch(r"[1-9][0-9]{0,15}", value) for value in identifiers if value))
    if link.get("type") == INCOMPLETE:
        return link.get("source") in ("pubmed", "europepmc") and set(link) == {"source", "type"}
    if link.get("source") == "openalex":
        return link == {"source": "openalex", "type": "retraction flag"}
    if link.get("source") == "crossref":
        from .core import norm_doi
        return (link.get("relation") in ("update-to", "updated-by")
                and isinstance(link.get("type"), str) and (link["type"] in RELATED_WORK or link["type"] == "update")
                and ("doi" not in link or (bool(link["doi"]) and norm_doi(link["doi"]) == link["doi"]))
                and not link.keys() - {"source", "relation", "type", "doi"})
    return (link.get("source") in ("pubmed", "europepmc")
            and link == article_link(link["source"], link.get("type"), link.get("pmid"), ""))


def source_withdrawal(links: list[dict]) -> bool:
    return any((link.get("relation") == "updated-by" and link["type"] in ("retraction", "withdrawal"))
               or (link["source"] == "batch" and link["type"] in (
                   "retraction", "withdrawal", "retraction of", "retracted and republished from"))
               or (link["source"] != "crossref" and link["type"] in _ORIGINAL) for link in links)


def distinct_links(links: list[dict]) -> list[dict]:
    by_key = {tuple(sorted(link.items())): link for link in links}
    return [by_key[key] for key in sorted(by_key)]
