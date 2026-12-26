"""A reversible index of duplicate verification work, independent of evidence selection."""
from __future__ import annotations

from collections import defaultdict
from pathlib import Path

from .outputs import _write_csv
from .synthesis_plan import LEAD_COLUMNS, LEAD_GROUPS
from .synthesis_sources import Catalog, Lead, _identifiers

# A bound on the length of the locator cell. The full table remains unchanged.
_MAX_SOURCES = 200
_LOCATORS = {"来源组", "总表序号", "候选序号"}


def _blocked(catalog: Catalog) -> set[str]:
    """A later warning, review or incompatible reference takes precedence in every input order."""
    blocked: set[str] = set()
    for claim in catalog.claims.values():
        blocked.update(_identifiers(claim.paper["doi"], claim.paper["pmid"]))
    seen: dict[str, str] = {}
    for row in catalog.leads:
        ids = _identifiers(row.doi, row.pmid)
        if not row.copy_key or row.caution or row.step != "verify" or row.candidate is None:
            blocked.update(ids)
            continue
        edition = row.copy_key[1]
        for key in ids:
            if seen.setdefault(key, edition) != edition:
                blocked.add(key)
    return blocked


def _key(row: Lead, entry: dict, catalog: Catalog, blocked: set[str]) -> tuple | None:
    if (not row.copy_key or row.step != "verify" or row.caution or row.candidate is None
            or entry["复核分组"] != LEAD_GROUPS["verify"] or row.candidate != entry["候选序号"]):
        return None
    ids = _identifiers(row.doi, row.pmid)
    if not ids or not ids.isdisjoint(blocked):
        return None
    # Include every question, selected DOI, action and any extra reading-list fields.
    scope = tuple(sorted((k, v) for k, v in entry.items() if k not in _LOCATORS))
    return catalog.runs[row.run - 1]["topic_hash"], row.copy_key, scope


def _groups(catalog: Catalog, leads: list[dict]) -> dict[int, list[int]]:
    """Map the first ordinal to every matching ordinal. Never fold duplicates within one source."""
    if len(catalog.runs) < 2 or len(leads) < 2:
        return {}
    blocked = _blocked(catalog)
    lookup = {(row.run, row.number): row for row in catalog.leads}
    buckets = defaultdict(list)
    for i, entry in enumerate(leads):
        row = lookup[entry["来源组"], entry["总表序号"]]
        key = _key(row, entry, catalog, blocked)
        if key is not None:
            buckets[key].append(i)
    return {members[0]: members for members in buckets.values()
            if 2 <= len(members) <= _MAX_SOURCES
            and len({leads[i]["来源组"] for i in members}) == len(members)}


def write_check_index(folder: Path, catalog: Catalog, leads: list[dict]) -> dict:
    """One ordered navigation row per check. All original positions remain directly recoverable."""
    groups = _groups(catalog, leads)
    repeats = {i for members in groups.values() for i in members[1:]}
    if repeats:
        fields = [key for key in LEAD_COLUMNS if key not in _LOCATORS]
        extra = dict.fromkeys(key for row in leads for key in row if key not in LEAD_COLUMNS)
        columns = ["核对序号", "原记录数", "线索表记录序号", "来源位置", *fields, *extra]

        def rows():
            number = 0
            for i, entry in enumerate(leads):
                if i in repeats:
                    continue
                number += 1
                members = groups.get(i, [i])
                locations = []
                for index in members:
                    ref = leads[index]
                    candidate = f'，候选 {ref["候选序号"]}' if ref["候选序号"] else ""
                    locations.append(f'组 {ref["来源组"]}，总表 {ref["总表序号"]}{candidate}')
                yield {**entry, "核对序号": number, "原记录数": len(members),
                       "线索表记录序号": " ".join(f"L{p+1}" for p in members),
                       "来源位置": " / ".join(locations)}

        _write_csv(folder / "reading_checks.csv", rows(), columns)
    return {"check_rows": len(leads) - len(repeats), "repeat_groups": len(groups),
            "repeat_rows": len(repeats)}
