"""Bind the official eLife Version of Record response to its own JATS and optional PDF."""
from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass

from .access_checks import READING_TYPES, AccessIssue, Publication, Reading, inspect_article, parse_xml
from .core import norm_doi, title_key, title_notice
from .jsonio import loads
from .models import Record
from .net import registry_failed

_API = "https://api.elifesciences.org/articles/"
_CDN = "https://cdn.elifesciences.org/articles/"
_ID = r"[0-9]{5,7}"
_VERSION = r"[1-9][0-9]{0,3}"


def api_url(doi: str) -> str:
    """A version DOI or a review has its own identity. Never strip its suffix."""
    m = re.fullmatch(r"10\.7554/elife\.(" + _ID + r")", norm_doi(doi))
    return _API + m[1] if m else ""


def endpoint(url: str) -> bool:
    return bool(re.fullmatch(re.escape(_API) + _ID, url)
                or re.fullmatch(re.escape(_CDN) + f"({_ID})/" + r"elife-\1-v" + _VERSION + r"\.(?:xml|pdf)", url))


@dataclass(frozen=True)
class Version:
    url: str
    number: int
    version_doi: str
    article_type: str
    xml: str
    pdf: str
    sha256: str


def published(body: bytes, mime: str, record: Record) -> Version:
    """Use the publisher's current VOR. The file revision and the DOI suffix are independent."""
    if (not isinstance(mime, str) or not re.fullmatch(
            r"application/vnd\.elife\.article-vor\+json;\s*version=8(?:;\s*charset=utf-8)?", mime.strip(), re.I)):
        raise AccessIssue("invalid_metadata", "未识别 eLife 出版版接口的响应格式")
    try:
        data = loads(body)
    except (ValueError, RecursionError) as exc:
        raise AccessIssue("invalid_metadata", "eLife 出版信息格式异常") from exc
    if (not isinstance(data, dict) or data.get("status") != "vor" or data.get("stage") != "published"
            or any(data.get(k) for k in ("error", "errors", "errorCode", "errorMessage"))):
        raise AccessIssue("not_article", "未能确认 eLife 正式出版版本")
    if any(data.get(k) for k in ("retracted", "isRetracted", "corrections", "retraction", "notices",
                                 "replaces", "replacedBy", "correction", "expressionOfConcern")):
        raise AccessIssue("notice", "eLife 出版通知待核对")
    doi, url = norm_doi(record.doi), api_url(record.doi)
    if not url or url.removeprefix(_API) != data.get("id") or norm_doi(data.get("doi")) != doi:
        raise AccessIssue("identifier_conflict", "eLife 出版编号与所选论文不符")
    title = data.get("title")
    if (not isinstance(title, str) or not title_key(title) or title_notice(title)
            or title_key(title) != title_key(record.title)):
        raise AccessIssue("title_conflict", "eLife 出版版题名未确认")
    kind = data.get("type")
    if not isinstance(kind, str) or kind not in READING_TYPES:
        raise AccessIssue("not_article", "eLife 出版类型待核对")
    rights = data.get("copyright")
    if (not isinstance(rights, dict) or registry_failed(rights) or rights.get("license") != "CC-BY-4.0"):
        raise AccessIssue("license_unconfirmed", "eLife 未明确标注支持的开放许可")
    revision = data.get("version")
    alias = norm_doi(data.get("doiVersion"))
    if (type(revision) is not int or not 1 <= revision <= 9999
            or ("doiVersion" in data and not re.fullmatch(re.escape(doi) + r"\." + _VERSION, alias))):
        raise AccessIssue("version_conflict", "eLife 版本号或版本 DOI 不符")
    identifier = data["id"]
    prefix = f"{_CDN}{identifier}/elife-{identifier}-v{revision}."
    if data.get("xml") != prefix + "xml" or data.get("pdf") not in (None, prefix + "pdf"):
        raise AccessIssue("version_conflict", "eLife 文件与出版记录不符")
    return Version(url, revision, alias, kind, data["xml"], data.get("pdf") or "", hashlib.sha256(body).hexdigest())


def article(raw: bytes, version: Version, record: Record, pub: Publication | None) -> Reading:
    """Require exactly one primary DOI, and bind a separately marked version DOI before comparison."""
    root = parse_xml(raw)
    meta = root.find("front/article-meta")
    if meta is None or root.get("article-type") != version.article_type:
        raise AccessIssue("not_article", "eLife 正文与登记类型不符")
    ids = meta.findall("article-id[@pub-id-type='publisher-id']")
    if len(ids) != 1 or len(ids[0]) or ids[0].text != version.url.removeprefix(_API):
        raise AccessIssue("identifier_conflict", "eLife 出版编号缺失或不一致")
    states = meta.findall("article-version[@article-version-type='publication-state']")
    if len(states) != 1 or len(states[0]) or (states[0].text or "").strip().casefold() != "version of record":
        raise AccessIssue("version_conflict", "eLife 原文未标明正式出版版本")
    dois = meta.findall("article-id[@pub-id-type='doi']")
    if (len(dois) != 1 + bool(version.version_doi) or len(dois[0]) or "specific-use" in dois[0].attrib
            or norm_doi(dois[0].text) != norm_doi(record.doi)):
        raise AccessIssue("identifier_conflict", "eLife 主 DOI 缺失、重复或不一致")
    if version.version_doi:
        extra = dois[1]
        if len(extra) or extra.get("specific-use") != "version" or norm_doi(extra.text) != version.version_doi:
            raise AccessIssue("version_conflict", "eLife 版本 DOI 与出版记录不一致")
        # Only the local comparison tree changes. Keep the original byte stream unchanged.
        meta.remove(extra)
    reading = inspect_article(root, record, pub.pmcid if pub else record.pmcid)
    if reading.license_code != "CC BY" or (pub and pub.license_code != reading.license_code):
        raise AccessIssue("license_conflict", "eLife 原文和开放许可不一致")
    return reading
