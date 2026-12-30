"""Match a SciELO Brazil file to the publisher's deposited version and active licence."""
from __future__ import annotations

from dataclasses import dataclass
import re

from .access_checks import AccessIssue
from .access_registry import WORKS, registered_version
from .core import norm_doi
from .models import Record
from .net import registry_failed

_DOI = re.compile(r"10\.1590/[a-z0-9][a-z0-9._-]{1,160}")
_FILE = re.compile(r"https://www\.scielo\.br/scielo\.php\?script=sci_pdf&pid="
                   r"(S([0-9]{4}-[0-9]{3}[0-9X])[0-9]{13})&tlng=(en|pt|es)")
_CURRENT = re.compile(r"https://www\.scielo\.br/j/[a-z0-9-]{1,36}/a/[a-zA-Z0-9]{20,28}/\?"
                      r"(?:format=pdf&lang=(en|pt|es)|lang=(en|pt|es)&format=pdf)")


@dataclass(frozen=True)
class Version:
    doi: str
    pid: str
    file: str
    registry: str
    effective: str


def registry_url(doi: str) -> str:
    return WORKS + doi if _DOI.fullmatch(doi) else ""


def endpoint(url: str) -> bool:
    return bool(url.startswith(WORKS) and url == registry_url(url[len(WORKS):]) or _FILE.fullmatch(url))


def redirect(source: str, target: str) -> bool:
    old, new = _FILE.fullmatch(source), _CURRENT.fullmatch(target)
    return bool(old and new and old[3] == (new[1] or new[2]))


def publication(data: dict, record: Record) -> Version:
    doi = norm_doi(record.doi)
    registry = registry_url(doi)
    if not registry:
        raise AccessIssue("invalid_response", "SciELO 出版登记无效")
    work, active = registered_version(data, record, platform="SciELO", prefix="10.1590", member="530")
    links = work.get("link")
    if not isinstance(links, list) or not all(isinstance(link, dict) and not registry_failed(link) for link in links):
        raise AccessIssue("invalid_response", "登记中的全文链接格式不符")
    files = [link.get("URL") for link in links if link.get("content-version") == "vor"
             and link.get("content-type") == "application/pdf" and link.get("intended-application") == "text-mining"]
    if len(files) != 1 or not isinstance(files[0], str):
        raise AccessIssue("no_confirmed_link", "没有唯一的正式版公开 PDF")
    # Older deposits use http. Never send an unencrypted request or follow untrusted link paths.
    url = re.sub(r"^http://", "https://", files[0])
    hit = _FILE.fullmatch(url)
    issns = work.get("ISSN")
    if not hit:
        raise AccessIssue("no_confirmed_link", "没有可确认的 SciELO 巴西站文件")
    if (work.get("alternative-id") != [hit[1]] or not isinstance(issns, list)
            or not all(isinstance(s, str) for s in issns) or hit[2] not in issns
            or (record.standard_numbers and not set(record.standard_numbers).intersection(issns))):
        raise AccessIssue("identifier_conflict", "SciELO 文章编号或期刊编号与登记不符")
    return Version(doi, hit[1], url, registry, active)
