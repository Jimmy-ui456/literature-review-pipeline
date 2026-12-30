"""Convert discovery observations to untrusted Records without losing provenance.

Each usable observation remains a separate Record. Unresolved identity conflicts
are withheld, so a later merge cannot select a winner.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
from pathlib import Path
import re
import shutil
import sys
import tempfile

from .access_checks import safe_for_discovery
from .article_ids import IdentifierIssue, valid_orcid
from .core import article_number, citation_conflicts, doi_url, norm_title, registry_label, standard_numbers, title_key
from .discovery import (_decode_json, _doi, _epmc_id, _is_doi_seed_observation,
                        _original_title_only, _plan_topic, _read_bytes, _read_json, _title_representation_variants,
                        plan_digest, validate_plan)
from .jsonio import _redirected
from .models import Record
from .source_notices import crossref_links
from .topics import KeywordTopic, Topic
from .verification import crossref_date, epmc_record, indexed_date

MAX_INPUT_BYTES = 30 * 1024 * 1024
MAX_OBSERVATIONS = 20_000


def _text(item: dict, key: str, default: str = "") -> str:
    value = item.get(key, default)
    if not isinstance(value, str):
        raise ValueError("Expected string: " + key)
    return value


def _strings(item: dict, key: str) -> list[str]:
    value = item.get(key, [])
    if not isinstance(value, list) or any(not isinstance(x, str) for x in value):
        raise ValueError("Expected string array: " + key)
    return value


def _bounded_shape(data) -> None:
    # Keep one iterator per level, even for a very wide list. The root is at depth zero.
    stack = [iter((data,))]
    nodes = 0
    while stack:
        depth = len(stack) - 1
        for value in stack[-1]:
            nodes += 1
            if depth > 64 or nodes > 1_000_000:
                raise ValueError("Discovery JSON nesting or node budget exceeded")
            if isinstance(value, dict):
                stack.append(iter(value.values()))
            elif isinstance(value, list):
                stack.append(iter(value))
            else:
                continue
            break  # Visit the child container before resuming its siblings.
        else:
            stack.pop()


def _record(payload: dict) -> tuple[Record, list[str]]:
    epmc = _epmc_id(payload.get("source"), payload.get("id"))
    if not epmc and isinstance(payload.get("source"), str) and payload["source"].strip().upper() in ("MED", "PMC"):
        raise IdentifierIssue("Invalid Europe PMC source identifier")
    if epmc:
        source, identifier = epmc
        clean = {key: _text(payload, key) for key in
                 ("title", "doi", "pubYear", "abstractText", "pageInfo")}
        clean.update(source=source, id=identifier)
        for key in ("pmid", "pmcid", "fullTextIdList"):
            if key in payload:
                clean[key] = payload[key]
        if clean["doi"] and not _doi(clean["doi"]):
            raise IdentifierIssue("Invalid Europe PMC DOI")
        for key in ("authorList", "journalInfo", "pubTypeList", "commentCorrectionList"):
            if key in payload:
                if not isinstance(payload[key], dict):
                    raise ValueError("Expected object: " + key)
                clean[key] = payload[key]
        authors = clean.get("authorList", {}).get("author", [])
        if not isinstance(authors, list) or any(not isinstance(a, dict) for a in authors):
            raise ValueError("Invalid Europe PMC authors")
        for author in authors:
            for key in ("fullName", "firstName", "lastName"):
                _text(author, key)
        info = clean.get("journalInfo", {})
        for key in ("volume", "issue"):
            _text(info, key)
        journal = info.get("journal", {})
        if not isinstance(journal, dict):
            raise ValueError("Invalid Europe PMC journal")
        _text(journal, "title")
        if "pubTypeList" in clean:
            _strings(clean["pubTypeList"], "pubType")
        for misplaced in ("commentCorrection", "pubType"):
            if misplaced in payload:
                clean[misplaced] = payload[misplaced]
        record = epmc_record(clean)
        ids = [f"epmc:{source}:{identifier}"]
        if record.doi:
            ids.append("doi:" + record.doi)
    else:
        doi = _doi(payload.get("DOI"))
        if not doi:
            raise ValueError("Unsupported or missing stable source identifier")
        if _original_title_only(payload):
            raise IdentifierIssue("Missing Crossref article title, only original-title is present", conflict=True)
        titles = _strings(payload, "title")
        if not titles or not any(x.strip() for x in titles):
            raise ValueError("Missing Crossref title")
        author_items = payload.get("author", [])
        if not isinstance(author_items, list) or any(not isinstance(a, dict) for a in author_items):
            raise ValueError("Invalid Crossref authors")
        authors = [" ".join(filter(None, (_text(a, "given"), _text(a, "family"))))
                   or _text(a, "name") for a in author_items]
        year = ""
        date = payload.get("issued", payload.get("published", {}))
        if not isinstance(date, dict):
            raise ValueError("Invalid Crossref date")
        parts = date.get("date-parts", [])
        if parts == [[None]]:
            # Crossref uses this sentinel for works without a publication year.
            # Keep the year unknown rather than substituting a deposit date.
            parts = []
        if not isinstance(parts, list) or (parts and (not isinstance(parts[0], list) or not parts[0]
                or type(parts[0][0]) is not int or not 1 <= parts[0][0] <= 9999)):
            raise ValueError("Invalid Crossref date-parts")
        if parts:
            year = str(parts[0][0])
        work_type = _text(payload, "type")
        record = Record(title=norm_title(" ".join(titles)), doi=doi, year=year,
                        publication_types=[work_type] if work_type else [],
                        authors=[a for a in authors if a],
                        journal=registry_label(" ".join(_strings(payload, "container-title"))),
                        abstract=norm_title(_text(payload, "abstract")),
                        volume=_text(payload, "volume"), issue=_text(payload, "issue"),
                        publisher=registry_label(_text(payload, "publisher")),
                        article_number=article_number(payload.get("article-number")),
                        standard_numbers=standard_numbers(_strings(payload, "ISSN") + _strings(payload, "ISBN")),
                        pages=_text(payload, "page"), url=doi_url(doi),
                        source_ids=["Crossref:" + doi], source_notices=crossref_links(payload))
        ids = ["doi:" + doi]
    if not record.title.strip():
        raise ValueError("Missing observation title")
    # Validate the normalized schema and discard every imported trust claim.
    record = Record.from_dict(vars(record))
    record.clear_derived_fields()
    return record, ids


def _reference_year_match(candidate, prepared, links):
    """Keep only independently usable MED queries, never import a brief reference."""
    years = candidate["conflicts"]["pubYear"]
    if (not prepared or len(prepared) == len(links) or not isinstance(years, list) or len(years) != 2
            or {type(y) for y in years} != {int, str}):
        return False
    # Each saved capture numbers its requests independently.
    batched = "batch" in candidate["observations"][0]
    for obs in candidate["observations"]:
        if (not obs.get("request_id") or ("batch" in obs) != batched
                or (batched and (type(obs["batch"]) is not int or obs["batch"] < 1))):
            return False
    identifiers = set(candidate["identifiers"])
    expected, requests = None, set()
    for record, ids, link in prepared:
        obs = link["observation"]
        route, item = obs["route"], obs["payload"]
        year = item.get("pubYear")
        if (route.get("provider") != "europepmc" or route.get("kind") != "query"
                or not isinstance(route.get("query"), str) or not route["query"].strip()
                or item.get("source") != "MED" or not record.pmid or item.get("pmid") != item.get("id")
                or set(ids) != identifiers or candidate["candidate_id"] not in ids
                or "Journal Article" not in record.publication_types or not safe_for_discovery(record)
                or not re.fullmatch(r"[1-9][0-9]{3}", year or "") or year not in years or int(year) not in years):
            return False
        info = item.get("journalInfo", {})
        journal = info.get("journal", {})
        fields = {k: item.get(k) for k in ("source", "id", "title", "authorString", "pageInfo")}
        fields.update(volume=info.get("volume"), journalAbbreviation=journal.get("medlineAbbreviation"))
        if any(not isinstance(v, str) or not v.strip() for v in fields.values()):
            return False
        for key, data in (("issue", info), ("issn", journal), ("essn", journal)):
            if not isinstance(data.get(key, ""), str):
                return False
            if data.get(key):
                fields[key] = data[key]
        fields.update(match="Y", citationType="JOURNAL ARTICLE", pubYear=int(year))
        if expected and fields != expected:
            return False
        expected = fields
        requests.add((obs.get("batch"), obs["request_id"]))
    for link in links:
        if "unresolved_reason" not in link:
            continue
        obs = link["observation"]
        route, item = obs["route"], obs["payload"]
        seed, order, depth = route.get("seed"), item.get("citedOrder"), route.get("depth")
        if ((obs.get("batch"), obs["request_id"]) in requests or route.get("provider") != "europepmc"
                or route.get("kind") != "references" or route.get("direction") != "backward"
                or type(depth) is not int or depth < 1 or not isinstance(seed, dict) or set(seed) != {"source", "id"}
                or seed["source"] != "MED" or seed["id"] == expected["id"] or not _epmc_id("MED", seed["id"])
                or type(order) is not int or order < 1 or type(item.get("pubYear")) is not int
                or item != dict(expected, citedOrder=order)):
            return False
    return True


def _equivalent_doi_conflict_fields(observations, candidate_links, identifiers, conflicts, prepared):
    """Identify declared spelling differences backed by complete matching evidence."""
    if (not any(_is_doi_seed_observation(obs) for obs in observations)
            or any("unresolved_reason" in link and not _is_doi_seed_observation(link["observation"])
                   for link in candidate_links)):
        return set()
    candidate_dois = [_doi(value[4:]) for value in identifiers if value.startswith("doi:")]
    payloads = [obs["payload"] for obs in observations]
    doi_fields = [_doi(payload[field]) for payload in payloads for field in ("doi", "DOI")
                  if field in payload]
    if (not candidate_dois or not doi_fields or not all(candidate_dois + doi_fields)
            or len(set(candidate_dois + doi_fields)) != 1):
        return set()
    if not prepared or any(record.doi != candidate_dois[0] for record, _, _ in prepared):
        return set()
    equivalent = set()
    for field in ("doi", "DOI"):
        observed = [payload[field] for payload in payloads if field in payload]
        declared = conflicts.get(field)
        if (isinstance(declared, list) and all(isinstance(value, str) for value in declared)
                and len(set(observed)) >= 2 and len(declared) == len(set(declared))
                and set(declared) == set(observed)):
            equivalent.add(field)
    return equivalent


def _provider_title(title: str, *, indexed: bool) -> str:
    """Keep case, signs, punctuation and numbers. Only allow specific display differences."""
    text = title.removesuffix(".")
    if indexed and text.startswith("[") and text.endswith("]"):
        text = text[1:-1].strip()
    # Join only alphabetic words. Keep minus signs and numeric ranges distinct.
    text = re.sub(r"(?<=[^\W\d_])[\u2010\u2011](?=[^\W\d_])", "-", text)
    # Unwrapping italic tags may leave a space before a Greek prefix's hyphen.
    return re.sub(r"(?<!\w)([αβ])\s*-", lambda m: "alpha-" if m[1] == "α" else "beta-", text)


def _given_words(text: str) -> list[str]:
    """Ignore stops on individual initials only, including adjacent K.C."""
    words = []
    for word in text.split():
        if re.fullmatch(r"(?:[^\W\d_]\.)+", word):
            words.extend(ch.casefold() for ch in word[::2])
        else:
            words.append(word.casefold())
    return words


def _same_family(last: str, family: str, local: dict, other: dict) -> bool:
    identifier, link = local.get("authorId"), other.get("ORCID")
    key = (identifier.get("value") if isinstance(identifier, dict)
           and identifier.get("type") == "ORCID" else None)
    if key and link and (not valid_orcid(key) or link != "https://orcid.org/" + key):
        return False
    if last.casefold() == family.casefold():
        return True
    # The capital dotted I folds to two code points. Do not strip other
    # diacritics or use an unverified author ID to replace a name.
    return (family.isupper() and "İ" in family and family.replace("İ", "i").casefold() == last.casefold()
            and valid_orcid(key) and link == "https://orcid.org/" + key)


def _shared_author_names(indexed: dict, publisher: dict) -> list[str]:
    """Require complete ordered lists with compatible given names and surnames."""
    authors = indexed.get("authorList", {}).get("author", [])
    partners = publisher.get("author", [])
    if not authors or len(authors) != len(partners):
        return []
    result = []
    for local, other in zip(authors, partners, strict=True):
        first, last = local.get("firstName", "").strip(), local.get("lastName", "").strip()
        given, family = other.get("given", "").strip(), other.get("family", "").strip()
        if (sum(ch.isalpha() for ch in first) < 2 or not last or not _same_family(last, family, local, other)
                or not given or local.get("suffix", "") != other.get("suffix", "")
                or local.get("collectiveName") or other.get("name")):
            return []
        if (given.startswith("Md. ") and first == "Md " + given[4:] and local.get("initials")
                and any(part.isalpha() and len(part) > 1 for part in given[4:].split())):
            given = first
        words, expanded = _given_words(first), _given_words(given)
        # Accept additional middle initials only when the index explicitly corroborates them.
        if expanded[:len(words)] != words or any(
                not re.fullmatch(r"[^\W\d_]\.?", word) for word in expanded[len(words):]):
            return []
        initials = "".join(part[0] for part in expanded)
        if "initials" in local and (not isinstance(local["initials"], str)
                                    or local["initials"].casefold() != initials):
            return []
        if len(expanded) > len(words) and not local.get("initials"):
            return []
        full = local.get("fullName", "").strip().casefold()
        if full and full not in {f"{last} {initials}".casefold(), f"{first} {last}".casefold(),
                                f"{last} {first}".casefold()}:
            return []
        result.append(f"{first} {last}")
    return result


def _provider_display_match(candidate: dict, prepared: list) -> bool:
    """Check provider labels, complete author lists and equivalent titles.

    Discovery declarations and raw observations are preserved. Successful pairs
    still enter the normal identity, update and human review gates as unverified.
    """
    conflicts, identifiers = candidate["conflicts"], candidate["identifiers"]
    if (set(conflicts) not in ({"source"}, {"source", "title"})
            or len(prepared) != len(candidate["observations"]) or len(identifiers) != 2
            or candidate["candidate_id"] not in identifiers):
        return False
    providers = {}
    for record, ids, link in prepared:
        obs = link["observation"]
        route, item = obs["route"], obs["payload"]
        if (not record.doi or not re.fullmatch(r"\d{4}", record.year) or not record.authors
                or route.get("kind") != "query" or not isinstance(route.get("query"), str)
                or not route["query"].strip() or not obs.get("request_id")):
            return False
        provider = route.get("provider")
        if provider == "crossref":
            if (item.get("source") != "Crossref" or len(item.get("title", [])) != 1
                    or any(name in item for name in ("doi", "id", "pmid", "pmcid"))
                    or _doi(item.get("DOI")) != record.doi):
                return False
        elif provider == "europepmc":
            if (item.get("source") not in ("MED", "PPR") or set(ids) != set(identifiers)
                    or "DOI" in item or _doi(item.get("doi")) != record.doi
                    or item.get("pmid", record.pmid) != record.pmid):
                return False
        else:
            return False
        prior = providers.setdefault(provider, (record, item))
        if any(item.get(k) != prior[1].get(k) for k in ("title", "author", "authorList", "type", "source")):
            return False
    if len(providers) != 2:
        return False
    indexed, local = providers["europepmc"]
    publisher, other = providers["crossref"]
    if (local["source"], other.get("type")) not in (("MED", "journal-article"), ("PPR", "posted-content")):
        return False
    if local["source"] == "PPR" and "Preprint" not in indexed.publication_types:
        return False
    labels = [local["source"], "Crossref"]
    titles = [local["title"], other["title"]]
    if (conflicts["source"] not in (labels, labels[::-1])
            or "title" in conflicts and conflicts["title"] not in (titles, titles[::-1])
            or _provider_title(indexed.title, indexed=True) != _provider_title(publisher.title, indexed=False)):
        return False
    names = _shared_author_names(local, other)
    if not names or len(publisher.authors) != len(names):
        return False
    # Keep the raw bylines in provenance. When the dotted uppercase I was
    # corroborated above, use its indexed spelling for the downstream merge.
    display = publisher.authors.copy()
    for n, (author, partner) in enumerate(zip(local["authorList"]["author"], other["author"], strict=True)):
        if author["lastName"].strip().casefold() != partner["family"].strip().casefold():
            display[n] = partner["given"].strip() + " " + author["lastName"].strip()
    if {title_key(a) for a in names}.isdisjoint(title_key(a) for a in display):
        return False
    for record, _, link in prepared:
        record.authors = (names if link["observation"]["route"]["provider"] == "europepmc" else display).copy()
    return True


def _publisher_entity_match(candidate: dict, groups: dict) -> bool:
    """Require the same full text of a title after expanding only named Greek entities."""
    cr, payload = groups["crossref"]
    work, article = groups["openalex"]
    titles = payload.get("title")
    if (set(candidate["conflicts"]) != {"title"} or payload.get("source") != "Crossref"
            or payload.get("type") != "journal-article" or article.get("type") != "article"
            or candidate["identifiers"] != ["doi:" + cr.doi] or candidate["candidate_id"] != "doi:" + cr.doi
            or any(k in payload for k in ("doi", "id", "pmid", "pmcid"))
            or not isinstance(titles, list) or len(titles) != 1 or not isinstance(titles[0], str)
            or not cr.journal or cr.journal.casefold() != work.journal.casefold()
            or (cr.year, cr.volume, cr.issue) != (work.year, work.volume, work.issue)
            or set(cr.standard_numbers) != set(work.standard_numbers)
            or not re.fullmatch(r"\d+(?:-\d+)?", cr.pages) or cr.pages.split("-")[0] != work.pages):
        return False
    observed = []
    for entry in candidate["observations"]:
        if (value := entry["payload"].get("title")) not in observed:
            observed.append(value)
    if len(observed) != 2 or observed != candidate["conflicts"]["title"]:
        return False
    letters = {"alpha": "α", "beta": "β", "gamma": "γ", "delta": "δ"}
    expanded, n = re.subn(r"&(?:amp;)?(alpha|beta|gamma|delta);", lambda m: letters[m[1]], titles[0])
    if not n or expanded != work.title or expanded != article["title"]:
        return False
    authors = payload.get("author", [])
    if len(authors) != len(work.authors):
        return False
    for author, name in zip(authors, work.authors, strict=True):
        first, last = author.get("given", "").strip(), author.get("family", "").strip()
        if (not last or sum(ch.isalpha() for ch in first) < 2 or author.get("name") or author.get("suffix")
                or (first + " " + last).casefold() != name.casefold()):
            return False
    return True


def _graph_publisher_match(candidate: dict, groups: dict) -> bool:
    """An additional graph version cannot weaken the existing publisher/index comparison."""
    cr, payload = groups["crossref"]
    graph, _ = groups["openaire"]
    if (graph.title != cr.title or graph.doi != cr.doi or graph.pmid or graph.pmcid
            or (graph.year, graph.volume, graph.pages) != (cr.year, cr.volume, cr.pages)
            or graph.issue and graph.issue != cr.issue or set(graph.standard_numbers) != set(cr.standard_numbers)
            or graph.journal.casefold() != cr.journal.casefold() or len(graph.authors) != len(cr.authors)):
        return False
    observed, pair, titles = [], [], []
    for obs in candidate["observations"]:
        value = obs["payload"].get("title")
        if value not in observed:
            observed.append(value)
        if obs["route"]["provider"] != "openaire":
            pair.append(obs)
            if value not in titles:
                titles.append(value)
    if candidate["conflicts"] != {"title": observed}:
        return False
    subset = {**candidate, "observations": pair, "conflicts": {"title": titles}}
    if not _publisher_entity_match(subset, groups):
        return False
    for author, name in zip(payload["author"], graph.authors, strict=True):
        first, last = author["given"].strip(), author["family"].strip()
        if name not in {first + " " + last, last + ", " + first}:
            return False
    return True


def _graph_med_match(med: Record, graph: Record, work: Record) -> bool:
    if (not med.pmid or (med.doi, med.pmid, med.pmcid, med.year, med.volume)
            != (graph.doi, graph.pmid, graph.pmcid, graph.year, graph.volume)
            or (graph.issue and graph.issue != med.issue)
            or not set(graph.standard_numbers).intersection(med.standard_numbers)
            or _provider_title(med.title, indexed=True) != _provider_title(graph.title, indexed=False)
            or len(graph.authors) != len(work.authors)):
        return False
    if not graph.pages:
        # Missing article number is only corroborated by two independently aligned records.
        if graph is work or not med.pmcid or work.pages != med.pages:
            return False
    elif graph.pages != med.pages and not (re.fullmatch(r"\d+-\d+", med.pages)
                                           and med.pages.split("-")[0] == graph.pages):
        return False
    return all(_given_words(a) == _given_words(b) for a, b in zip(graph.authors, work.authors, strict=True))


def _doaj_med_match(med: Record, article: Record, work: Record) -> bool:
    # DOAJ has no PMID. A missing or different article locator stays held, even when
    # it could be a PDF page range in place of an article number.
    return ((med.doi, med.year, med.volume, med.issue, med.pages)
            == (article.doi, article.year, article.volume, article.issue, article.pages)
            and bool(set(article.standard_numbers).intersection(med.standard_numbers))
            and med.title.removesuffix(".") == article.title.removesuffix(".")
            and len(article.authors) == len(work.authors)
            and all(_given_words(a) == _given_words(b) for a, b in zip(article.authors, work.authors, strict=True)))


def _graph_byline(candidate: dict, groups: dict) -> list[str]:
    """Require each 'Family, Given' to match the other index, at the same position."""
    from .access_byline import family_first

    graph, _ = groups["openaire"]
    other, payload = groups["crossref" if "crossref" in groups else "doaj"]
    if (graph.doi != other.doi or candidate["identifiers"] != ["doi:" + graph.doi]
            or candidate["candidate_id"] != "doi:" + graph.doi
            or (graph.title, graph.year, graph.volume, graph.pages)
            != (other.title, other.year, other.volume, other.pages)
            or not graph.journal or graph.journal.casefold() != other.journal.casefold()
            or not set(graph.standard_numbers).intersection(other.standard_numbers)
            or len(graph.authors) != len(other.authors)):
        return []
    if "crossref" in groups and (payload.get("type") != "journal-article"
                                 or len(payload.get("author", [])) != len(other.authors)):
        return []
    for i, (name, display) in enumerate(zip(graph.authors, other.authors, strict=True)):
        parts = family_first(name, display)
        if parts is None:
            return []
        family, given = parts
        if "crossref" in groups:
            author = payload["author"][i]
            if (author.get("suffix") or author.get("name") or author.get("given", "").strip().casefold() != given.casefold()
                    or author.get("family", "").strip().casefold() != family.casefold()):
                return []
    return other.authors


def _index_byline_complete(names: list[str], *, dblp: bool) -> bool:
    """The caller separately requires exact author strings in their original order."""
    full = {name for name in names
            if sum(bool(re.search(r"[^\W\d_]{2}", part)) for part in name.split()) >= 2}
    if all(name in full for name in names):
        return True
    # A terminal stop added by dblp can coexist with *identical* initials
    # elsewhere in the byline. Never expand an initial or compare only surnames.
    return (dblp and len(full) >= 2 and len(set(names)) == len(names)
            and all(name in full or re.fullmatch(r"(?:[A-Z]\. ){1,3}[^\W\d_]{2,}", name)
                    for name in names))


def _index_byline_matches(reference: Record, rec: Record, groups: dict) -> bool:
    if rec.authors == reference.authors:
        return True
    if set(groups) != {"doaj", "crossref"} or len(rec.authors) != len(reference.authors):
        return False

    def middle_stops(names):
        return [re.sub(r"(?<= [A-Z])\.(?= )", "", name) for name in names]

    return middle_stops(reference.authors) == middle_stops(rec.authors)


def _index_title_match(candidate: dict, groups: dict) -> bool:
    """Resolve only display punctuation in otherwise identical full citations."""
    # dblp doesn't provide an ISSN here. The other source(s) must supply it.
    reference = next(groups[k][0] for k in ("openaire", "crossref", "doaj") if k in groups)
    if (set(candidate["conflicts"]) != {"title"} or candidate["identifiers"] != ["doi:" + reference.doi]
            or candidate["candidate_id"] != "doi:" + reference.doi or not reference.journal
            or not re.fullmatch(r"(?:\d+(?:-\d+)?|e\d+)", reference.pages)
            or not _index_byline_complete(reference.authors, dblp="dblp" in groups)):
        return False
    observed = []
    for entry in candidate["observations"]:
        value = entry["payload"].get("title")
        if value not in observed:
            observed.append(value)
    if len(observed) < 2 or candidate["conflicts"]["title"] != observed:
        return False
    title = reference.title.removeprefix("\ufeff").removesuffix(".")
    if not title or title.endswith(".") or "\ufeff" in title:
        return False
    for provider, (rec, data) in groups.items():
        raw = data.get("title")
        if provider == "dblp" and data["dblp_type"] != "Journal Articles":
            return False
        if provider == "crossref":
            authors = data.get("author", [])
            if (data.get("source") != "Crossref" or data.get("type") != "journal-article"
                    or any(k in data for k in ("doi", "id", "pmid", "pmcid"))
                    or not isinstance(raw, list) or len(raw) != 1 or len(authors) != len(reference.authors)
                    or any(a.get("name") or a.get("suffix") or not a.get("given") or not a.get("family")
                           for a in authors)):
                return False
            raw = raw[0]
        # Compare the literal text too: general title normalization can hide changes
        # to scientific symbols, markup or case. The observation remains untouched.
        if (not isinstance(raw, str) or " ".join(raw.split()).removeprefix("\ufeff").removesuffix(".") != title
                or rec.title.removeprefix("\ufeff").removesuffix(".") != title
                or not _index_byline_matches(reference, rec, groups)
                or rec.journal.casefold() != reference.journal.casefold()
                or (rec.doi, rec.year, rec.volume, rec.pages) !=
                   (reference.doi, reference.year, reference.volume, reference.pages)
                or (provider != "dblp" and set(rec.standard_numbers) != set(reference.standard_numbers))):
            return False
    return True


def _open_index_display_match(candidate: dict, prepared: list) -> bool:
    """Recognize narrowly specified display differences in corroborated citations."""
    conflicts = candidate["conflicts"]
    if (set(conflicts) - {"source", "title"} or len(prepared) < 2
            or len(prepared) != len(candidate["observations"])):
        return False
    groups = {}
    for rec, _, link in prepared:
        obs = link["observation"]
        route, item = obs["route"], obs["payload"]
        if (route.get("kind") != "query" or route.get("route_class") != "user_keyword"
                or not isinstance(route.get("query"), str) or not route["query"].strip()
                or not obs.get("request_id") or not rec.doi or not rec.authors or rec.source_notices
                or not rec.year or not rec.volume):
            return False
        provider = route.get("provider")
        if provider != "dblp" and not rec.standard_numbers:
            return False
        if provider != "openaire" and not rec.pages:
            return False
        if provider not in ("europepmc", "openalex", "crossref", "openaire", "doaj", "dblp"):
            return False
        if provider == "crossref" and "score" in item:
            # Query relevance changes with the search phrase. Keep the untouched original in the audit.
            score = item["score"]
            if (type(score) not in (int, float) or score < 0
                    or isinstance(score, float) and not math.isfinite(score)):
                return False
            item = {k: v for k, v in item.items() if k != "score"}
        prior = groups.setdefault(provider, (rec, item))
        if item != prior[1]:
            return False
    if "dblp" in groups:
        return (len(groups) >= 2 and set(groups) <= {"dblp", "crossref", "openaire", "doaj"}
                and _index_title_match(candidate, groups))
    if not conflicts:
        # Equal titles can still arrive with incompatible display conventions.
        # This path never clears a reported or computed conflict.
        if set(groups) in ({"openaire", "crossref"}, {"openaire", "doaj"}):
            if not (names := _graph_byline(candidate, groups)):
                return False
            for rec, _, link in prepared:
                if link["observation"]["route"]["provider"] == "openaire":
                    rec.authors = names.copy()
            return True
        if (set(groups) != {"europepmc", "doaj"}
                or groups["europepmc"][0].title != groups["doaj"][0].title
                or groups["europepmc"][0].authors == groups["doaj"][0].authors):
            return False
    if 2 <= len(groups) and set(groups) <= {"openaire", "crossref", "doaj"}:
        return _index_title_match(candidate, groups)
    if set(groups) == {"openalex", "crossref"}:
        return _publisher_entity_match(candidate, groups)
    if set(groups) == {"openalex", "crossref", "openaire"}:
        if not _graph_publisher_match(candidate, groups):
            return False
        for rec, _, link in prepared:
            if link["observation"]["route"]["provider"] == "openaire":
                rec.authors = groups["crossref"][0].authors.copy()
        return True
    primary = next((k for k in ("openalex", "openaire", "doaj") if k in groups), None)
    if "europepmc" not in groups or not primary:
        return False
    med, indexed = groups["europepmc"]
    work, _ = groups[primary]
    if "doaj" in groups and not _doaj_med_match(med, groups["doaj"][0], work):
        return False
    if "openaire" in groups and not _graph_med_match(med, groups["openaire"][0], work):
        return False
    if "crossref" in groups and ("doaj" in groups or "openaire" in groups):
        # Require the independent indexes to agree with the complete publication
        # byline and locator before considering the MED/Crossref display differences.
        publication = groups["crossref"][0]
        if not publication.journal or not med.pages or not _index_byline_complete(publication.authors, dblp=False):
            return False
        for name, (record, _) in groups.items():
            if name != "europepmc" and (
                    record.authors != publication.authors or record.pages != med.pages
                    or record.journal.casefold() != publication.journal.casefold()
                    or set(record.standard_numbers) != set(publication.standard_numbers)):
                return False
    if (indexed.get("source") != "MED" or not med.pmid
            or (primary != "doaj" and (med.pmid != work.pmid or med.pmcid != work.pmcid))
            or set(candidate["identifiers"]) != {"doi:" + med.doi, "epmc:MED:" + med.pmid}
            or candidate["candidate_id"] not in candidate["identifiers"]
            or _provider_title(med.title, indexed=True) != _provider_title(work.title, indexed=False)):
        return False
    # The caller has ruled out year, DOI, author-count and locator conflicts.
    # Missing, partial, reordered, consortium or otherwise different names stay held.
    authors = indexed.get("authorList", {}).get("author", [])
    if len(authors) != len(work.authors):
        return False
    names = []
    for author, name in zip(authors, work.authors, strict=True):
        first, last = author.get("firstName", "").strip(), author.get("lastName", "").strip()
        initials = "".join(w[0] for w in _given_words(first))
        full = author.get("fullName", "").strip().casefold()
        if (sum(ch.isalpha() for ch in first) < 2 or not last or author.get("suffix")
                or author.get("collectiveName") or ((first + " " + last).casefold() != name.casefold()
                    and ("openalex" in groups or _given_words(first + " " + last) != _given_words(name)))
                or ("initials" in author and (not isinstance(author["initials"], str)
                                              or author["initials"].casefold() != initials))
                or (full and full not in {(last + " " + initials).casefold(), name.casefold(),
                                          (last + " " + first).casefold()})):
            return False
        names.append(first + " " + last)
    observed = []
    for obs in candidate["observations"]:
        if (value := obs["payload"].get("title")) not in observed:
            observed.append(value)
    if "title" in conflicts and (len(observed) < 2 or conflicts["title"] != observed):
        return False
    if "crossref" not in groups:
        if conflicts and set(conflicts) != {"title"}:
            return False
        for rec, _, link in prepared:
            if link["observation"]["route"]["provider"] == "europepmc":
                rec.authors = names.copy()
        return True
    if "source" not in conflicts:
        return False
    # Preserve all existing checks on the MED/Crossref pair. Do not let a
    # third, matching work override a disagreement between those two sources.
    pair = [row for row in prepared if row[2]["observation"]["route"]["provider"] in ("europepmc", "crossref")]
    subset = {**candidate, "observations": [row[2]["observation"] for row in pair],
              "conflicts": {"source": conflicts["source"]}}
    if "title" in conflicts:
        subset["conflicts"]["title"] = [t for t in observed if t in (indexed["title"], groups["crossref"][1]["title"])]
    return _provider_display_match(subset, pair)


def _print_alignment(prepared: list) -> dict[str, str] | None:
    """Resolve one specific year split after all other provider checks passed."""
    locations, indexed, published = set(), set(), set()
    for record, _, link in prepared:
        item = link["observation"]["payload"]
        serials = tuple(sorted(s.upper().replace("-", "") for s in record.standard_numbers))
        location = (record.journal.casefold().strip(), record.volume, record.issue, record.pages, serials)
        if not all(location) or record.source_notices:
            return None
        locations.add(location)
        if item["source"] == "Crossref":
            online, printed = (crossref_date(item.get(k)) for k in ("published-online", "published-print"))
            if (len(online) < 7 or len(printed) < 7 or record.year != online[:4]
                    or int(printed[:4]) != int(online[:4]) + 1
                    or any(crossref_date(item[k]) != online for k in ("issued", "published") if k in item)):
                return None
            published.add((online, printed))
        elif item["source"] == "MED" and "Journal Article" in record.publication_types:
            journal = item["journalInfo"]
            printed = indexed_date(journal.get("printPublicationDate"))
            if (len(printed) < 7 or printed[:4] != record.year
                    or indexed_date(journal.get("yearOfPublication")) != record.year):
                return None
            indexed.add(printed)
        else:
            return None
    if len(locations) != 1 or len(published) != 1 or len(indexed) != 1:
        return None
    online, printed = published.pop()
    med_print = indexed.pop()
    if not (med_print.startswith(printed) or printed.startswith(med_print)):
        return None
    for _, _, link in prepared:
        item = link["observation"]["payload"]
        if item["source"] == "MED":
            for field in ("firstPublicationDate", "electronicPublicationDate"):
                if field not in item:
                    continue
                value = indexed_date(item[field])
                allowed = (online,) if field == "electronicPublicationDate" else (online, med_print)
                if len(value) < 7 or not any(value.startswith(d) or d.startswith(value) for d in allowed):
                    return None
    return {"online": online, "print": printed, "selected_year": printed[:4]}


def convert_discovery(path: Path) -> tuple[list[dict], dict]:
    if not path.is_file():
        raise ValueError("Discovery input must be a local JSON file")
    raw = _read_bytes(path, MAX_INPUT_BYTES, too_large="Discovery input exceeds 30 MiB")
    return _convert_result(_decode_json(raw), path.name, hashlib.sha256(raw).hexdigest())


def replay_records(result: dict) -> list[Record]:
    """Apply the same trust stripping and conflict checks to an in-memory comparison."""
    return convert_replay(result)[0]


def convert_replay(result: dict, *, held_ids: set[str] | None = None) -> tuple[list[Record], dict]:
    """Validate in-memory observations with the same size limit and identity checks as files."""
    raw = json.dumps(result, ensure_ascii=False, allow_nan=False, sort_keys=True,
                     separators=(",", ":")).encode()
    if len(raw) > MAX_INPUT_BYTES:
        raise ValueError("检索记录超过 30 MiB，请减少合并批数。")
    rows, info = _convert_result(result, "replayed_pages", hashlib.sha256(raw).hexdigest(), held_ids=held_ids)
    return [Record.from_dict(row) for row in rows], info


def _convert_result(data: dict, source: str, digest: str, *, held_ids: set[str] | None = None) -> tuple[list[dict], dict]:
    _bounded_shape(data)
    if (not isinstance(data, dict) or type(data.get("schema_version")) is not int
            or data["schema_version"] != 2):
        raise ValueError("Expected discovery schema_version 2")
    if not isinstance(data.get("status"), str) or data["status"] not in {"partial", "bounded_retrieval_finished"}:
        raise ValueError("Expected actual retrieval results; offline_plan has no observations to bridge")
    if not isinstance(data.get("topic_fingerprint"), str) or not re.fullmatch(
            r"[0-9a-f]{64}", data["topic_fingerprint"]):
        raise ValueError("Invalid topic fingerprint")
    candidates = data.get("candidates")
    if not isinstance(candidates, list) or len(candidates) > MAX_OBSERVATIONS:
        raise ValueError("Invalid or excessive candidates")
    records, links, metadata, seen = [], [], [], set()
    count = 0
    for candidate in candidates:
        if not isinstance(candidate, dict):
            raise ValueError("Candidate must be an object")
        key = _text(candidate, "candidate_id")
        if not key or len(key) > 2048 or key in seen:
            raise ValueError("Invalid or duplicate candidate_id")
        seen.add(key)
        identifiers = _strings(candidate, "identifiers")
        observations = candidate.get("observations")
        conflicts = candidate.get("conflicts", {})
        if not isinstance(observations, list) or not observations or not isinstance(conflicts, dict):
            raise ValueError("Invalid observations or conflicts")
        candidate_meta = {"candidate_id": key, "identifiers": identifiers, "conflicts": conflicts}
        metadata.append(candidate_meta)
        prepared = []
        candidate_links = []
        unresolved_alert = False
        for index, observation in enumerate(observations):
            count += 1
            if count > MAX_OBSERVATIONS:
                raise ValueError("Too many observations")
            if (not isinstance(observation, dict) or not isinstance(observation.get("payload"), dict)
                    or not isinstance(observation.get("route"), dict)
                    or (observation.get("request_id") is not None and
                        (type(observation["request_id"]) is not int or observation["request_id"] < 0))):
                raise ValueError("Malformed discovery observation")
            pointer = f"discovery:{digest}:{key}:{index}"
            link = {"source_id": pointer, "candidate_id": key, "observation_index": index,
                    "observation": observation, "record_index": None}
            try:
                if observation["route"].get("provider") == "openalex":
                    from .openalex_keyword import record as openalex_record
                    record, ids = openalex_record(observation["payload"])
                elif observation["route"].get("provider") == "openaire":
                    from .openaire_keyword import record as openaire_record
                    record, ids = openaire_record(observation["payload"])
                elif observation["route"].get("provider") == "doaj":
                    from .doaj_keyword import record as doaj_record
                    record, ids = doaj_record(observation["payload"])
                elif observation["route"].get("provider") == "dblp":
                    from .dblp_keyword import record as dblp_record
                    record, ids = dblp_record(observation["payload"])
                elif {"openalex_work", "openaire_product", "doaj_article", "dblp_key"}.intersection(observation["payload"]):
                    raise IdentifierIssue("Index item under the wrong provider")
                else:
                    record, ids = _record(observation["payload"])
                if not set(ids).issubset(set(identifiers)):
                    raise IdentifierIssue("Observation identity disagrees with candidate identifiers", conflict=True)
                record.source_ids.append(pointer)
                prepared.append((record, ids, link))
            except ValueError as exc:
                link["unresolved_reason"] = str(exc)
                payload = observation["payload"]
                # A second, readable copy cannot clear an unresolved identifier
                # or a notice on an unreadable observation of the same work.
                if isinstance(exc, IdentifierIssue) or any(
                    name in payload for name in ("updated-by", "update-to", "commentCorrectionList",
                                                 "commentCorrection", "pubTypeList", "pubType")
                ):
                    unresolved_alert = True
            candidate_links.append(link)
        computed = citation_conflicts([record for record, _, _ in prepared])
        counts = {len(record.authors) for record, _, _ in prepared if record.authors}
        if len(counts) > 1:
            computed["author_count"] = sorted(counts)
        for field in ("title", "year", "doi", "pmid", "pmcid"):
            values = {title_key(record.title) if field == "title" else getattr(record, field)
                      for record, _, _ in prepared}
            values.discard("")
            if len(values) > 1:
                computed[field] = sorted(values)
        # Candidate-level IDs can expose conflict even when one observation is
        # incomplete and could not be normalized to a bibliographic Record.
        for prefix in ("doi:", "epmc:MED:", "epmc:PMC:"):
            values = {value[len(prefix):] for value in identifiers if value.startswith(prefix)}
            if len(values) > 1:
                computed[prefix.rstrip(":")] = sorted(values)
        candidate_meta["computed_conflicts"] = computed
        effective_conflicts = conflicts.copy()
        if not computed and (_open_index_display_match(candidate, prepared)
                             or (not unresolved_alert and set(conflicts) == {"pubYear"}
                                 and _reference_year_match(candidate, prepared, candidate_links))):
            candidate_meta["provider_representation_fields"] = sorted(conflicts) or ["authors"]
            effective_conflicts.clear()
        elif ("source" in conflicts and set(computed) <= {"year"}
                and _provider_display_match(candidate, prepared)):
            if computed and (dates := _print_alignment(prepared)):
                candidate_meta["publication_dates"] = dates
                # Keep both original dates and the original year conflict in provenance.
                for record, _, _ in prepared:
                    record.year = dates["selected_year"]
                computed = {}
            if not computed:
                candidate_meta["provider_representation_fields"] = sorted(conflicts)
                effective_conflicts.clear()
        for field in _equivalent_doi_conflict_fields(observations, candidate_links, identifiers, conflicts, prepared):
            del effective_conflicts[field]
        # Discovery omits the former title declaration for equivalent formats.
        # Preserve its conservative treatment when an observation cannot be checked.
        variants = _title_representation_variants(observations)
        incomplete_variants = bool(variants and any(
            "unresolved_reason" in link and not _is_doi_seed_observation(link["observation"])
            for link in candidate_links
        ))
        if incomplete_variants:
            candidate_meta["withheld_incomplete_title_variants"] = True
        if ("title" in effective_conflicts
                and all("unresolved_reason" not in link or _is_doi_seed_observation(link["observation"])
                        for link in candidate_links)
                and all(record.doi for record, _, _ in prepared)):
            declared = conflicts["title"]
            if variants and isinstance(declared, list) and len(declared) == 2 and all(
                value in declared for value in variants
            ):
                del effective_conflicts["title"]
        if prepared and unresolved_alert:
            candidate_meta["withheld_unresolved_id_or_notice"] = True
        candidate_meta["withheld"] = bool(effective_conflicts or computed or incomplete_variants
                                          or (prepared and unresolved_alert))
        if held_ids and not held_ids.isdisjoint(identifiers):
            candidate_meta.update(withheld=True, previously_withheld=True)
        if candidate_meta["withheld"]:
            for link in candidate_links:
                if "unresolved_reason" in link:
                    link["normalization_error"] = link["unresolved_reason"]
                link["unresolved_reason"] = "withheld_conflicting_candidate"
        else:
            for record, _, link in prepared:
                link["record_index"] = len(records)
                records.append(record.to_dict())
        links.extend(candidate_links)
    unresolved = data.get("unresolved_references", [])
    if not isinstance(unresolved, list):
        raise ValueError("unresolved_references must be an array")
    provenance = {"schema_version": 1, "source_file": source, "source_sha256": digest,
                  "input_status": data["status"], "topic_fingerprint": data["topic_fingerprint"],
                  "policy": "withhold_conflicting_candidates; one_record_per_usable_observation; no_trust_inheritance",
                  "candidates": metadata, "observations": links, "original_unresolved_references": unresolved,
                  "input_metadata": {key: value for key, value in data.items()
                                     if key not in {"candidates", "unresolved_references"}},
                  "counts": {"records": len(records), "observations": count,
                             "withheld_conflicting_candidates": sum(x["withheld"] for x in metadata),
                             "unresolved_observations": sum(x["record_index"] is None for x in links)}}
    return records, provenance


def load_discovery_run(directory: Path) -> tuple[Topic, list[Record], dict]:
    """Load one bounded, untrusted result with its checked discovery plan."""
    try:
        plan = validate_plan(_read_json(directory / "plan.json"))
        topic = _plan_topic(plan["topic"])
    except (KeyError, TypeError, RecursionError) as exc:
        raise ValueError("检索计划无效") from exc
    if not isinstance(topic, Topic):
        raise ValueError("工程审查计划不适用主筛选流程，请使用独立的 discovery_bridge")
    rows, provenance = convert_discovery(directory / "discovery.json")
    if provenance["topic_fingerprint"] != topic.fingerprint:
        raise ValueError("检索结果与课题指纹不一致")
    metadata = provenance["input_metadata"]
    if isinstance(topic, KeywordTopic) and "plan_sha256" not in metadata:
        raise ValueError("独立关键词检索缺少计划指纹，无法确认结果归属")
    if "plan_sha256" in metadata and metadata["plan_sha256"] != plan_digest(plan):
        raise ValueError("检索结果与计划不一致，请检查别名、种子、数据源和预算")
    provenance["plan"] = plan
    # convert_discovery already normalized every observation and stripped trust fields.
    return topic, [Record.from_dict(row) for row in rows], provenance


def bridge(path: Path, out_dir: Path) -> dict:
    out_dir = Path(os.path.abspath(out_dir))
    if out_dir.exists() or any(_redirected(p) for p in (out_dir, *out_dir.parents)):
        raise ValueError("Choose a new, nonredirected output directory")
    records, provenance = convert_discovery(path)
    payloads = {"records.json": records, "provenance.json": provenance}
    encoded = {name: (json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False) + "\n").encode("utf-8")
               for name, value in payloads.items()}
    out_dir.parent.mkdir(parents=True, exist_ok=True)
    stage = Path(tempfile.mkdtemp(prefix=".discovery-bridge-", dir=out_dir.parent))
    try:
        for name, raw in encoded.items():
            (stage / name).write_bytes(raw)
        manifest = {"schema_version": 1, "status": "records_prepared_unverified",
                    "source_sha256": provenance["source_sha256"], "counts": provenance["counts"],
                    "input_status": provenance["input_status"],
                    "files": {name: hashlib.sha256(raw).hexdigest() for name, raw in encoded.items()},
                    "scientific_approval": False}
        (stage / "bridge_report.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
        if out_dir.exists() or out_dir.is_symlink():
            raise ValueError("Output appeared during conversion")
        stage.rename(out_dir)
        return manifest
    finally:
        if stage.exists() and stage.resolve().parent == out_dir.parent.resolve():
            shutil.rmtree(stage)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("discovery", type=Path)
    parser.add_argument("--out-dir", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        print(json.dumps(bridge(args.discovery, args.out_dir), ensure_ascii=True, indent=2))
        return 0
    except (ValueError, OSError) as exc:
        print("Discovery bridge: " + str(exc), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
