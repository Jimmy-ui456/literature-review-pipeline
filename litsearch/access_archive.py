"""Check identified repository deposits separately from the version of record."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date
import re
from urllib.parse import parse_qs, quote, unquote, urlencode, urlsplit

from .access_checks import (
    MAX_ARTICLE_BYTES, AccessIssue, OpenFile, author_key, published_primary,
)
from .core import doi_url, norm_doi, title_key, title_notice
from .models import Record
from .net import registry_failed

_HAL = "https://api.archives-ouvertes.fr/search/?"
_ZEN = "https://zenodo.org/api/records/"
_FIELDS = ("halId_s,version_i,uri_s,doiId_s,title_s,docType_s,submitType_s,"
           "authFullName_s,licence_s,fileMain_s")
_HAL_NAME = r"hal-[0-9]{8}"
_HAL_VERSION = _HAL_NAME + r"v[1-9][0-9]{0,2}"
_ZEN_ID = r"[1-9][0-9]{0,11}"
_STEM = r"[A-Za-z0-9][A-Za-z0-9_-]{0,119}"
_PDF_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9 _“”-]{0,159}\.pdf")
_RIGHTS = "https://creativecommons.org/licenses/by/4.0/"


def _hal_query(key: str) -> str:
    return _HAL + urlencode({"q": f'halId_s:"{key}"', "fl": _FIELDS, "rows": 2, "wt": "json"})


def endpoint(url: str) -> bool:
    if url.startswith(_HAL):
        params = parse_qs(urlsplit(url).query, strict_parsing=True, max_num_fields=4, errors="strict")
        match = re.fullmatch(r'halId_s:"(' + _HAL_NAME + r')"', params.get("q", [""])[0])
        return bool(match and _hal_query(match[1]) == url)
    match = re.fullmatch(re.escape(_ZEN) + _ZEN_ID + r"(?:/files/([^/]{1,512})/content)?", url)
    if not match or not match[1]:
        return bool(match)
    name = unquote(match[1])
    return quote(name, safe="") == match[1] and bool(_PDF_NAME.fullmatch(name) or re.fullmatch(_STEM + r"\.xml", name))


def landing(repository: str, key: str) -> str:
    """Always construct canonical links, even for a locally reopened report."""
    if isinstance(key, str):
        if repository == "HAL" and re.fullmatch(_HAL_VERSION, key):
            return "https://hal.science/" + key
        if repository == "Zenodo" and re.fullmatch(_ZEN_ID, key):
            return "https://zenodo.org/records/" + key
    return ""


@dataclass(frozen=True)
class Reference:
    repository: str
    identifier: str
    stem: str = ""  # A matching, explicitly licensed PDF in the OpenAlex location.
    from_graph: bool = False

    @property
    def api(self) -> str:
        if not landing(self.repository, self.identifier):
            raise AccessIssue("identifier_conflict", "存档编号格式异常")
        if self.repository == "HAL":
            return _hal_query(self.identifier.rsplit("v", 1)[0])
        return _ZEN + self.identifier


@dataclass(frozen=True)
class Deposit:
    url: str
    license_code: str = ""
    xml: tuple[OpenFile, int] | None = None
    pdf: tuple[OpenFile, int] | None = None


def graph_reference(record: Record) -> Reference | None:
    """Use only a single identifier preserved by the OpenAIRE import, never a record URL."""
    products = [s for s in record.source_ids if s.startswith("OpenAIRE:")]
    hints = [s.removeprefix("OpenAIRE-Zenodo:") for s in record.source_ids if s.startswith("OpenAIRE-Zenodo:")]
    if (len(products) != 1 or not re.fullmatch(r"OpenAIRE:[a-z0-9_]{12}::[a-f0-9]{32}", products[0])
            or len(hints) != 1 or not landing("Zenodo", hints[0]) or norm_doi(record.doi).startswith("10.5281/zenodo.")
            or not record.journal.strip() or not record.authors or not re.fullmatch(r"[1-9][0-9]{3}", record.year)):
        return None
    return Reference("Zenodo", hints[0], from_graph=True)


def zenodo_listed(locations: list[dict]) -> bool:
    """Even an unconfirmed location must prevent a second index from overriding a conflict."""
    for loc in locations:
        source = loc.get("source")
        if (str(loc.get("id", "")).startswith("pmh:oai:zenodo.org:")
                or isinstance(source, dict) and source.get("id") == "https://openalex.org/S4306400562"
                or any("zenodo.org/" in str(loc.get(k, "")).casefold() for k in ("landing_page_url", "pdf_url"))):
            return True
    return False


def reference(locations: list[dict], doi: str) -> Reference | None:
    """Use one unambiguous open deposit, anchored to a distinct journal article."""
    if not published_primary(locations, doi) or doi.startswith("10.5281/zenodo."):
        return None
    for repo, source_id, prefix in (("Zenodo", "S4306400562", "pmh:oai:zenodo.org:"),
                                    ("HAL", "S4306402512", "pmh:oai:HAL:")):
        source_id = "https://openalex.org/" + source_id
        rows = [item for item in locations if str(item.get("id", "")).startswith(prefix)
                or (isinstance(item.get("source"), dict) and item["source"].get("id") == source_id)]
        if len(rows) != 1:
            continue
        row = rows[0]
        source, identifier = row.get("source"), row.get("id")
        if (not isinstance(identifier, str) or not identifier.startswith(prefix)
                or not isinstance(source, dict) or registry_failed(source)
                or source.get("id") != source_id or source.get("type") != "repository"
                or source.get("is_suspected_hijacked", False) is not False
                or row.get("version") != "submittedVersion" or row.get("is_oa") is not True
                or row.get("is_accepted") is not False or row.get("is_published") is not False
                or row.get("doi") not in (None, doi_url(doi))):
            continue
        key = identifier.removeprefix(prefix)
        page = landing(repo, key)
        if not page:
            continue
        href, file = row.get("landing_page_url"), row.get("pdf_url")
        if repo == "HAL":
            base = page.rsplit("v", 1)[0]
            if href in (base, base.replace("//hal.", "//inria.hal.")) and file is None:
                return Reference(repo, key)
        elif href in (page, page.replace("/records/", "/record/")):
            if file is None:
                return Reference(repo, key)
            match = isinstance(file, str) and re.fullmatch(re.escape(page) + rf"/files/({_STEM})\.pdf", file)
            if match and row.get("license") == "cc-by" and row.get("license_id") == "https://openalex.org/licenses/cc-by":
                return Reference(repo, key, match[1])
    return None


def _identity(doi, title, authors, record: Record) -> None:
    if not norm_doi(doi) or norm_doi(doi) != norm_doi(record.doi):
        raise AccessIssue("identifier_conflict", "存档 DOI 和论文不一致")
    if not isinstance(title, str) or title_notice(title) or title_key(title) != title_key(record.title):
        raise AccessIssue("title_conflict", "存档题名与所选论文不一致")
    if (not isinstance(authors, list) or not authors
            or not all(isinstance(a, str) and a.strip() for a in authors)
            or (record.authors and list(map(author_key, authors)) != list(map(author_key, record.authors)))):
        raise AccessIssue("author_conflict", "存档署名与论文不一致")


def _hal(data: dict, ref: Reference, record: Record) -> Deposit:
    results = data.get("response")
    if (registry_failed(data) or not isinstance(results, dict) or registry_failed(results)
            or type(results.get("numFound")) is not int or results["numFound"] != 1
            or results.get("numFoundExact") is not True or type(results.get("start")) is not int
            or results["start"] != 0 or not isinstance(results.get("docs"), list) or len(results["docs"]) != 1):
        raise AccessIssue("invalid_metadata", "HAL 未返回唯一存档")
    row = results["docs"][0]
    key, version = ref.identifier.split("v")
    page = landing("HAL", ref.identifier)
    if (not isinstance(row, dict) or registry_failed(row) or row.get("halId_s") != key
            or type(row.get("version_i")) is not int or str(row["version_i"]) != version
            or row.get("docType_s") != "ART" or row.get("submitType_s") != "file"
            or row.get("uri_s") not in (page, page.replace("//hal.", "//inria.hal."))
            or row.get("fileMain_s") != row["uri_s"].rsplit("v", 1)[0] + "/document"
            or not isinstance(row.get("title_s"), list) or len(row["title_s"]) != 1):
        raise AccessIssue("version_conflict", "无法确认 HAL 中的版本和文件")
    _identity(row.get("doiId_s"), row["title_s"][0], row.get("authFullName_s"), record)
    # fileMain_s may refer to a newer version. Offer only the versioned page.
    return Deposit(page, "CC BY 4.0" if row.get("licence_s") == _RIGHTS else "")


def _zenodo_file(file: dict, ref: Reference, name: str) -> tuple[OpenFile, int] | None:
    url = ref.api + "/files/" + quote(name, safe="") + "/content"
    checksum, size = file.get("checksum"), file.get("size")
    if (file.get("key") != name or file.get("links") != {"self": url} or not endpoint(url)
            or type(size) is not int or not 0 < size <= MAX_ARTICLE_BYTES
            or not isinstance(checksum, str) or not re.fullmatch(r"md5:[a-f0-9]{32}", checksum)):
        return None
    return OpenFile(url, checksum.removeprefix("md5:")), size


def _graph_citation(md: dict, record: Record, version: dict) -> None:
    """A discovery hint without a registered file name requires an unambiguous, dated journal deposit."""
    journal = md.get("journal")
    try:
        published = date.fromisoformat(md.get("publication_date"))
    except (TypeError, ValueError) as exc:
        raise AccessIssue("version_conflict", "存档的出版日期无法核对") from exc
    if (published.isoformat() != md.get("publication_date") or str(published.year) != record.year
            or type(version.get("index")) is not int or version["index"] != 0 or md.get("version")
            or not isinstance(journal, dict) or registry_failed(journal) or journal.get("title") != record.journal
            or any(expected and key in journal and journal[key] != expected
                   for key, expected in (("volume", record.volume), ("issue", record.issue), ("pages", record.pages)))):
        raise AccessIssue("version_conflict", "存档的版本、年份或期刊与所选论文不符")


def _zenodo(data: dict, ref: Reference, record: Record) -> Deposit:
    md, links = data.get("metadata"), data.get("links")
    page = landing("Zenodo", ref.identifier)
    if (data.get("status") != "published" or registry_failed({**data, "status": "ok"})
            or data.get("state") != "done" or data.get("submitted") is not True
            or type(data.get("id")) is not int or str(data["id"]) != ref.identifier
            or data.get("recid") != ref.identifier or not isinstance(md, dict) or registry_failed(md)
            or not isinstance(links, dict) or links.get("self") != ref.api or links.get("self_html") != page
            or links.get("doi") != doi_url(record.doi) or data.get("doi_url") != doi_url(record.doi)
            or data.get("doi") != md.get("doi") or data.get("title") != md.get("title")):
        raise AccessIssue("identifier_conflict", "未确认 Zenodo 的条目、编号和出版状态")
    kind, relations = md.get("resource_type"), md.get("relations")
    versions = relations.get("version") if isinstance(relations, dict) else None
    if (not isinstance(kind, dict) or kind.get("type") != "publication" or kind.get("subtype") != "article"
            or registry_failed(kind) or not isinstance(relations, dict) or registry_failed(relations)
            or not isinstance(versions, list) or len(versions) != 1 or not isinstance(versions[0], dict)
            or registry_failed(versions[0])
            or versions[0].get("is_last") is not True or md.get("related_identifiers")
            or md.get("embargo_date") or md.get("access_right") != "open"
            or not isinstance(data.get("files"), list) or not data["files"]
            or any(not isinstance(x, dict) or registry_failed(x) for x in data["files"])):
        raise AccessIssue("version_conflict", "存档版本或开放条件未确认")
    creators = md.get("creators")
    if (not isinstance(creators, list) or not all(isinstance(x, dict) and not registry_failed(x)
                                              and isinstance(x.get("name"), str) for x in creators)):
        raise AccessIssue("author_conflict", "存档署名格式异常")
    if any(obj.get(name, False) is not False for obj in (data, md)
           for name in ("is_retracted", "isRetracted", "retracted", "withdrawn", "is_deleted")):
        raise AccessIssue("notice", "存档状态需要人工核实")
    if ref.from_graph:
        _graph_citation(md, record, versions[0])
    names = [x["name"] for x in creators]
    authors = names if names == record.authors else [" ".join(reversed(name.split(", ", 1))) for name in names]
    _identity(md.get("doi"), md.get("title"), authors, record)
    if md.get("license") != {"id": "cc-by-4.0"}:
        return Deposit(page)
    files = data["files"]
    if ref.from_graph and len(files) == 1:
        name = files[0].get("key")
        if isinstance(name, str) and _PDF_NAME.fullmatch(name):
            return Deposit(page, "CC BY 4.0", pdf=_zenodo_file(files[0], ref, name))
    if ref.stem and len(files) == 2:
        indexed = {f.get("key"): f for f in files if isinstance(f.get("key"), str)}
        xml_name, pdf_name = ref.stem + ".xml", ref.stem + ".pdf"
        if set(indexed) == {xml_name, pdf_name}:
            xml = _zenodo_file(indexed[xml_name], ref, xml_name)
            pdf = _zenodo_file(indexed[pdf_name], ref, pdf_name)
            if xml and pdf:
                return Deposit(page, "CC BY 4.0", xml, pdf)
    return Deposit(page, "CC BY 4.0")


def verify(data: dict, ref: Reference, record: Record) -> Deposit:
    if not isinstance(data, dict) or not landing(ref.repository, ref.identifier):
        raise AccessIssue("invalid_metadata", "无法识别存档响应")
    if ref.repository == "HAL":
        return _hal(data, ref, record)
    return _zenodo(data, ref, record)
