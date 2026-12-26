"""Hold records targeted by explicit editorial notices elsewhere in this batch."""
from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterator
from typing import NamedTuple

from .article_ids import valid_pmid
from .core import norm_doi
from .models import Record
from .source_notices import BATCH_TARGETS, RELATED_WORK, distinct_links, notice_kind


class _Notice(NamedTuple):
    provider: str
    kind: str
    target: str
    sender: str
    related_doi: str = ""


def _matches(rec: Record) -> Iterator[dict]:
    """Use matched work metadata only. A lookup must corroborate an input identifier."""
    if rec.identity_status in ("invalid_identifier", "metadata_conflict"):
        return
    for check in rec.identity_checks:
        if check.get("status") != "matched" or check.get("source") not in ("crossref", "europepmc"):
            continue
        doi = norm_doi(check.get("remote_doi"))
        pmid = check.get("remote_pmid") if check["source"] == "europepmc" else None
        if (doi and rec.doi and doi != norm_doi(rec.doi)) or (pmid and rec.pmid and pmid != rec.pmid):
            continue
        if (doi and doi == norm_doi(rec.doi)) or (valid_pmid(pmid) and pmid == rec.pmid):
            yield check


def _outgoing(rec: Record, use_checks: bool) -> Iterator[_Notice]:
    """Read only forward notice-to-article links. Derived holds cannot relay a link."""
    for link in rec.source_notices:
        source, kind = link["source"], link["type"]
        if source == "crossref" and link.get("relation") == "update-to":
            yield _Notice(source, kind, norm_doi(link.get("doi")), norm_doi(rec.doi))
        elif source in ("pubmed", "europepmc") and kind in BATCH_TARGETS:
            related = norm_doi(link.get("related_doi"))
            yield _Notice(source, kind, link.get("pmid", ""), rec.pmid if valid_pmid(rec.pmid) else "",
                          related if related != norm_doi(rec.doi) else "")
    if not use_checks:
        return
    for check in _matches(rec):
        # Verification stores Crossref update-to separately from incoming
        # notice_pairs. Europe PMC supplies a PMID only for MED links.
        links = check.get("publication_links")
        for link in links if isinstance(links, list) else ():
            if not isinstance(link, dict) or not isinstance(link.get("type"), str):
                continue
            kind = notice_kind(link["type"])
            if check["source"] == "crossref":
                yield _Notice("crossref", kind if kind in RELATED_WORK else "update",
                              norm_doi(link.get("doi")), norm_doi(check.get("remote_doi")))
            elif kind in BATCH_TARGETS:
                sender = check.get("remote_pmid")
                yield _Notice("europepmc", kind, link.get("pmid", ""), sender if valid_pmid(sender) else "")


def _identifiers(rec: Record, use_checks: bool) -> set[tuple[str, str]]:
    keys = set()
    if doi := norm_doi(rec.doi):
        keys.add(("doi", doi))
    if valid_pmid(rec.pmid):
        keys.add(("pmid", rec.pmid))
    if use_checks:
        for check in _matches(rec):
            if check["source"] != "europepmc":
                continue
            if doi := norm_doi(check.get("remote_doi")):
                keys.add(("doi", doi))
            if valid_pmid(pmid := check.get("remote_pmid")):
                keys.add(("pmid", pmid))
    return keys


def link_batch_notices(records: list[Record], *, use_checks: bool = False) -> None:
    """Add local warnings without changing IDs, merging articles or confirming retractions."""
    index = defaultdict(dict)
    for rec in records:
        for notice in _outgoing(rec, use_checks):
            field = "doi" if notice.provider == "crossref" else "pmid"
            if (not notice.target or notice.target == notice.sender
                    or (field == "pmid" and not valid_pmid(notice.target))):
                continue
            # Bound fan-out for repeated identifiers. When more than one
            # notice makes the same assertion, do not pick one arbitrarily.
            keys = [(field, notice.target)]
            if notice.related_doi:
                keys.append(("doi", notice.related_doi))
            for key in keys:
                labels = index[key]
                group = notice.provider, notice.kind
                if labels.setdefault(group, notice) != notice:
                    previous = labels[group]
                    if previous.target != notice.target:
                        # Multiple explicitly labelled PubMed references agree
                        # on this DOI but disagree on the PMID. Keep the DOI
                        # hold and do not attribute it to one of those PMIDs.
                        labels[group] = _Notice(notice.provider, notice.kind, key[1], "")
                    else:
                        labels[group] = previous._replace(
                            sender=previous.sender if previous.sender == notice.sender else "",
                            related_doi=previous.related_doi if previous.related_doi == notice.related_doi else "")
    if not index:
        return
    for rec in records:
        found = [{"source": "batch", "provider": n.provider, "type": n.kind, "target_id": n.target,
                  "notice_id": n.sender, **({"related_doi": n.related_doi} if n.related_doi else {})}
                 for key in _identifiers(rec, use_checks)
                 for n in index.get(key, {}).values()]
        if not found or all(link in rec.source_notices for link in found):
            continue
        rec.source_notices = distinct_links(rec.source_notices + found)
        if rec.identity_status in ("verified", "verified_updates_unknown"):
            rec.identity_status = "publication_update"
        if rec.identity_checks:
            rec.identity_checks = [c for c in rec.identity_checks if c.get("source") != "source_notices"]
            rec.identity_checks.insert(0, {"source": "source_notices", "status": "needs_review",
                                           "publication_links": [dict(link) for link in rec.source_notices]})
        for card in rec.evidence:
            card["eligible"] = False
        if rec.review_status == "approved":
            rec.review_status, rec.review_notes = "pending", ""
