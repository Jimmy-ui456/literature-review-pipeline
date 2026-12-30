"""Optional local reading history for selecting new papers across reading lists.

A history is a suggestion filter only. It never supplies a URL, a record to send, a
permission to use material, or a scientific review decision.
"""
from __future__ import annotations

from dataclasses import dataclass, replace
import hashlib
import re
from pathlib import Path
from typing import TYPE_CHECKING

from .access_checks import MAX_ARTICLE_BYTES
from .core import norm_doi
from .jsonio import _redirected, loads, read_bounded

if TYPE_CHECKING:
    from .access_batch import Catalog, Choice

_MAX_INVENTORY = 2 * 1024 * 1024
_MISMATCH = "请选同一次初筛生成的阅读清单文件夹。没有改动选择，也没有联网。"
_MATCH = "matched_pending_review"
PUBLICATION_ALERTS = ("retracted", "removed", "notice")
_INTERRUPTED = ("timeout", "connection", "dns", "incomplete_response")


@dataclass(frozen=True)
class History:
    published: frozenset[int] = frozenset()
    attempted: frozenset[int] = frozenset()
    unchecked: frozenset[int] = frozenset()
    with_pdf: frozenset[int] = frozenset()
    missing_pdf: frozenset[int] = frozenset()
    archives: frozenset[int] = frozenset()
    manuscripts: frozenset[int] = frozenset()
    interrupted: frozenset[int] = frozenset()
    other_pdf: frozenset[int] = frozenset()
    alerts: frozenset[int] = frozenset()
    not_started: frozenset[int] = frozenset()
    resume_hold: frozenset[int] = frozenset()
    pending_lists: frozenset[tuple[Path, frozenset[int]]] = frozenset()

    def check_pending(self) -> History:
        """Probe for newer results only when the user requests the unfinished view."""
        if not self.pending_lists:
            return self
        pending, hold = set(self.not_started), set(self.resume_hold)
        skip = self.skip | self.unchecked
        for directory, numbers in self.pending_lists:
            remaining = numbers - skip - hold
            if not remaining:
                continue
            try:
                local = _local_directory(directory)
            except OSError:
                local = False
            if not local:
                hold.update(remaining)
                continue
            for number in remaining:
                # A crash may leave a newer paper directory beside the last durable inventory.
                try:
                    (directory / f"paper-{number:04d}").lstat()
                except FileNotFoundError:
                    pending.add(number)
                    continue
                except OSError:
                    pass
                hold.add(number)
        return replace(self, pending_lists=frozenset(), not_started=frozenset(pending - hold) - self.interrupted,
                       resume_hold=frozenset(hold))

    @property
    def unfinished(self) -> frozenset[int]:
        """Only unresolved choices from the selected same-screen lists, never a retry request."""
        return (self.interrupted | self.not_started) - self.other_pdf - self.resume_hold

    @property
    def pdf_attention(self) -> frozenset[int]:
        return self.published - self.with_pdf - self.missing_pdf

    @property
    def skip(self) -> frozenset[int]:
        return self.published | self.attempted | self.archives | self.manuscripts | self.other_pdf | self.alerts

    def note(self) -> str:
        message = f"已取得出版版 {len(self.published)} 篇，已试未取得 {len(self.attempted)} 篇。"
        if self.alerts:
            message += f"有 {len(self.alerts)} 篇含撤稿、移除或出版变动提示，请先核对，暂不推荐或补选。"
        if self.published:
            message += f"其中已有 PDF {len(self.with_pdf)} 篇，待补 PDF {len(self.missing_pdf)} 篇。"
        if self.pdf_attention:
            message += f"另有 {len(self.pdf_attention)} 篇 PDF 需手动核对。"
        if copies := (self.archives | self.manuscripts) - self.published:
            message += f"另有 {len(copies)} 篇只有作者稿或存档，可手选重查出版版。"
        if remaining := self.unfinished:
            message += f"有 {len(remaining)} 篇未查完，仍可选。"
        if self.resume_hold:
            message += f"另有 {len(self.resume_hold)} 篇中断状态待核对。"
        if self.unchecked:
            message += f"另有 {len(self.unchecked)} 篇凭据或文件待核对，仍可选。"
        return message

    def label(self, number: int) -> str:
        if number in self.alerts:
            return "请先核对撤稿、移除或出版变动提示"
        if number in self.with_pdf:
            return "已有出版版 PDF"
        if number in self.other_pdf:
            return "跨批已有出版版 PDF"
        if number in self.missing_pdf:
            return "已有出版版正文，待补 PDF"
        if number in self.published:
            return "已有出版版正文，PDF 待核对"
        if number in self.archives and number in self.manuscripts:
            return "已有作者稿和存档"
        if number in self.archives:
            return "已有存档，未取得出版版"
        if number in self.manuscripts:
            return "已有作者稿，未取得出版版"
        if number in self.resume_hold:
            return "中断状态待核对"
        if number in self.interrupted:
            return "先前查询未完成"
        if number in self.not_started:
            return "先前未开始"
        if number in self.attempted:
            return "已试未取得出版版"
        if number in self.unchecked:
            return "旧文件待核对"
        return ""


def _inventory(path: Path, digest: str = "") -> dict:
    return _checked_inventory(path, digest)[0]


def _checked_inventory(path: Path, digest: str = "") -> tuple[dict, str]:
    if _redirected(path) or not path.is_file():
        raise ValueError(_MISMATCH)
    raw = read_bounded(path, _MAX_INVENTORY, _MISMATCH)
    checksum = hashlib.sha256(raw).hexdigest()
    if digest and checksum != digest:
        raise ValueError(_MISMATCH)
    data = loads(raw)
    if (not isinstance(data, dict) or type(data.get("schema_version")) is not int
            or data["schema_version"] != 1 or data.get("ai_status") != "pending"
            or data.get("science_approval") != "none" or data.get("human_review", False) is not None):
        raise ValueError(_MISMATCH)
    return data, checksum


def _complete(path: Path, entry: dict, expected: str) -> bool:
    size = entry.get("bytes")
    if (type(size) is not int or not 0 < size <= MAX_ARTICLE_BYTES or entry.get("sha256") != expected
            or _redirected(path) or not path.is_file() or path.stat().st_size != size):
        return False
    digest = hashlib.sha256()
    with path.open("rb") as f:
        remaining = size
        while remaining:
            block = f.read(min(remaining, 65536))
            if not block:
                return False
            remaining -= len(block)
            digest.update(block)
        return not f.read(1) and digest.hexdigest() == expected


def _pdf_status(paper: Path, data: dict, row: dict, requested: bool) -> str:
    """Offer a new check only for an omitted request or an interrupted transfer."""
    pdf = data.get("pdf")
    path = paper / "article.pdf"
    if not isinstance(pdf, dict) or pdf != row.get("pdf") or _redirected(path):
        return "attention"
    if "article.pdf" in data["files"]:
        entry = data["files"]["article.pdf"]
        if (requested and pdf.get("status") == _MATCH and isinstance(entry, dict)
                and _complete(path, entry, entry.get("sha256"))):
            return "pdf"
        return "attention"
    if path.exists():
        return "attention"
    attempts = data.get("attempts")
    if (not isinstance(attempts, list) or not attempts or attempts != row.get("attempts")
            or not all(isinstance(a, dict) and isinstance(a.get("stage"), str) for a in attempts)):
        return "attention"
    transfers = []
    for attempt in attempts:
        if attempt["stage"] in ("pdf", "publisher_pdf"):
            if attempt.get("status") != "unconfirmed" or attempt.get("reason") not in _INTERRUPTED:
                return "attention"
            transfers.append(attempt)
        elif (attempt.get("status") != "matched" or "reason" in attempt) and not (
                attempt.get("status") == "unconfirmed" and attempt.get("reason") in (*_INTERRUPTED, "not_found")):
            return "attention"
    if not requested:
        return "missing" if not transfers and pdf == {"status": "not_requested"} else "attention"
    if transfers and pdf == {"status": "unavailable", "reason": transfers[-1]["reason"]}:
        return "missing"
    return "attention"


@dataclass(frozen=True)
class Checked:
    """Fixed local filenames rechecked against a receipt, with no imported URLs or paths."""
    number: int
    state: str
    files: tuple[str, ...] = ()
    reason: str = ""
    pdf_reason: str = ""
    digests: tuple[str, ...] = ()
    caveat: str = ""


def _alternate_files(paper: Path, data: dict, row: dict, manifest: dict) -> tuple[str, ...]:
    """Validate each named copy. A link, matching identifier or failed transfer never counts."""
    from . import access_archive, access_arxiv

    files = data["files"]
    attempts = data.get("attempts")
    if (not set(files) <= {"archive.xml", "archive-reading.txt", "archive.pdf", "author-manuscript.pdf"}
            or ("archive.xml" in files) != ("archive-reading.txt" in files)
            or not isinstance(attempts, list) or not all(isinstance(a, dict) for a in attempts)
            or attempts != row.get("attempts") or manifest.get("provider") != "auto"):
        return ()

    def obtained(platform: str, stage: str) -> bool:
        return any(a.get("platform") == platform and a.get("stage") == stage
                   and a.get("status") == "matched" and not a.get("reason") for a in attempts)

    if "author-manuscript.pdf" in files:
        info = data.get("author_version")
        if (not manifest.get("with_pdf") or manifest.get("check_arxiv") is not True
                or not isinstance(info, dict) or info != row.get("author_version")
                or info.get("status") != "manuscript_pending_review" or info.get("repository") != "arXiv"
                or info.get("doi_matched") is not True or info.get("license_code") != "CC BY 4.0"
                or not access_arxiv.landing(info.get("identifier"))
                or info.get("url") != access_arxiv.landing(info["identifier"])
                or not access_arxiv.endpoint(info["url"])
                or not obtained("arXiv", "author_pdf")):
            return ()
    if "archive.xml" in files or "archive.pdf" in files:
        info = data.get("archive")
        if (manifest.get("check_archives") is not True or not isinstance(info, dict) or info != row.get("archive")
                or info.get("status") != "archive_pending_review" or info.get("repository") != "Zenodo"
                or info.get("license_code") != "CC BY 4.0" or not access_archive.landing("Zenodo", info.get("identifier"))
                or info.get("url") != access_archive.landing("Zenodo", info["identifier"])
                or ("archive.xml" in files and not obtained("Zenodo", "archive_xml"))
                or ("archive.pdf" in files and (not manifest.get("with_pdf") or not obtained("Zenodo", "archive_pdf")))):
            return ()
    if not all(isinstance(v, dict) and _complete(paper / name, v, v.get("sha256")) for name, v in files.items()):
        return ()
    return tuple(files)


def _status(directory: Path, row: dict, choice: Choice, manifest: dict, *, include_text: bool = True) -> Checked:
    """Use only fixed filenames derived from the current screen. Never follow report links."""
    number = choice.number
    failed = Checked(number, "unchecked")
    paper = directory / f"paper-{number:04d}"
    digest = row.get("receipt_sha256")
    if (not isinstance(digest, str) or len(digest) != 64 or row.get("receipt") != paper.name + "/access.json"
            or _redirected(paper) or not paper.is_dir()):
        return failed
    data = _inventory(paper / "access.json", digest)
    files = data.get("files")
    if (data.get("doi") != choice.doi or data.get("title") != choice.title or not isinstance(files, dict)
            or choice.pmcid and data.get("pmcid") not in ("", choice.pmcid)
            or any(data.get(key) and (data[key] != row.get(key) or current and data[key] != current)
                   for key, current in (("pmid", choice.pmid), ("pmcid", choice.pmcid)))
            or row.get("status") != data.get("status") or list(files) != row.get("files")
            or row.get("reason") != data.get("reason", "")):
        return failed
    def verified(state: str, names: tuple[str, ...], reason: str = "", pdf_reason: str = "",
                 caveat: str = "") -> Checked:
        hashes = tuple(files[name]["sha256"] for name in names)
        return Checked(number, state, names, reason, pdf_reason, hashes, caveat)

    if data["status"] == _MATCH:
        # A success flag cannot clear a contradictory publication warning, even
        # in a PDF-only receipt. Do not offer the file under either status.
        pdf = data.get("pdf")
        for reason in (data.get("reason"), pdf.get("reason") if isinstance(pdf, dict) else None):
            if reason in PUBLICATION_ALERTS:
                return Checked(number, "attempted", reason=reason)
        if data.get("reason") or (isinstance(pdf, dict) and pdf.get("status") == _MATCH and pdf.get("reason")):
            return failed
        requested = manifest["with_pdf"]
        if "article.xml" in files:
            xml = files["article.xml"]
            if isinstance(xml, dict) and _complete(paper / "article.xml", xml, data.get("sha256")):
                try:
                    state = _pdf_status(paper, data, row, requested)
                except OSError:
                    state = "attention"
                confirmed = ["article.xml"]
                text = files.get("reading.txt")
                if include_text and isinstance(text, dict):
                    try:
                        if _complete(paper / "reading.txt", text, data.get("text_sha256")):
                            confirmed.append("reading.txt")
                    except OSError:
                        pass  # A missing derivative does not invalidate the original XML.
                if state == "pdf":
                    confirmed.append("article.pdf")
                reason = pdf.get("reason") if isinstance(pdf, dict) else None
                return verified(state, tuple(confirmed), pdf_reason=reason if isinstance(reason, str) else "")
        else:
            entry = files.get("article.pdf")
            if (isinstance(entry, dict) and entry.get("sha256") == data.get("sha256")
                    and _pdf_status(paper, data, row, requested) == "pdf"):
                return verified("pdf", ("article.pdf",))
    elif data["status"] == "unavailable":
        count = data.get("request_count", row.get("requests"))
        reason = data.get("reason")
        if type(count) is not int or count < 0 or row.get("requests") != count or not isinstance(reason, str):
            return failed
        from .access_report import publication_caveat

        if files:
            if count and (copies := _alternate_files(paper, data, row, manifest)):
                # _alternate_files also requires matching attempt histories.
                return verified("alternate", copies, reason, caveat=publication_caveat(data))
            return failed

        caveat = publication_caveat(data) if data.get("attempts") == row.get("attempts") else ""
        if reason in {"cancelled", "provider_paused", "outside_selection"}:
            attempts = data.get("attempts")
            pdf = data.get("pdf")
            if (not isinstance(pdf, dict) or pdf != row.get("pdf") or pdf.get("reason") in PUBLICATION_ALERTS
                    or type(row.get("requests")) is not int or not isinstance(attempts, list)
                    or attempts != row.get("attempts")
                    or any(not isinstance(a, dict) or a.get("reason") in PUBLICATION_ALERTS for a in attempts)):
                caveat = "请先核对中断前的查询记录。"
            return Checked(number, "interrupted", reason=reason, caveat=caveat)
        if count:
            return Checked(number, "attempted", reason=reason, caveat=caveat)
    return failed


def _local_directory(directory: Path) -> bool:
    return (not directory.drive.startswith("\\\\") and not str(directory).startswith("//")
            and not any(_redirected(p) for p in (*reversed(directory.parents), directory))
            and directory.is_dir())


def checked_items(catalog: Catalog, folder: Path, *, include_text: bool = True) -> tuple[Checked, ...]:
    """Only verify and return the optional reading text when a caller can link to it."""
    from .access_batch import MAX_SELECTED

    directory = Path(folder).absolute()
    known = {c.number: c for c in catalog.choices}
    checked = {}
    try:
        if not _local_directory(directory):
            raise ValueError(_MISMATCH)
        manifest = _inventory(directory / "summary.json")
        rows = manifest.get("items")
        requested = manifest.get("with_pdf")
        if (manifest.get("source_sha256") != catalog.source_sha256 or type(requested) is not bool
                or not isinstance(rows, list)
                or not 1 <= len(rows) <= MAX_SELECTED):
            raise ValueError(_MISMATCH)
        for row in rows:
            number = row.get("number") if isinstance(row, dict) else None
            if type(number) is not int or number not in known or number in checked:
                raise ValueError(_MISMATCH)
            choice = known[number]
            if (row.get("doi"), row.get("title"), row.get("year")) != (choice.doi, choice.title, choice.year):
                raise ValueError(_MISMATCH)
            if row.get("status") == "not_started":
                stopped = manifest.get("stopped")
                valid = (type(stopped) is bool and row.get("files") == []
                         and row.get("reason") == ("cancelled" if stopped else "pending")
                         and set(row) == {"number", "doi", "title", "year", "files", "status", "reason"})
                checked[number] = Checked(number, "pending", caveat="" if valid else "请先核对清单中的未开始记录。")
                continue
            try:
                checked[number] = _status(directory, row, choice, manifest, include_text=include_text)
            except (OSError, ValueError, TypeError, KeyError, RecursionError):
                checked[number] = Checked(number, "unchecked")
    except (OSError, ValueError, TypeError, KeyError, RecursionError) as exc:
        raise ValueError(_MISMATCH) from exc
    return tuple(checked.values())


@dataclass(frozen=True)
class ReadingList:
    """One checked inventory, scoped to this operation. No file has been verified yet."""
    directory: Path
    manifest: dict
    dois: frozenset[str]
    sha256: str


def reading_list(folder: Path) -> ReadingList:
    """Validate the complete cross-batch index before opening any article."""
    from .access_batch import MAX_SELECTED

    directory = Path(folder).absolute()
    seen = set()
    numbers = set()
    try:
        if not _local_directory(directory):
            raise ValueError
        manifest, checksum = _checked_inventory(directory / "summary.json")
        rows = manifest.get("items")
        source = manifest.get("source_sha256")
        if (not isinstance(source, str) or not re.fullmatch("[a-f0-9]{64}", source)
                or type(manifest.get("with_pdf")) is not bool
                or not isinstance(rows, list) or not 1 <= len(rows) <= MAX_SELECTED):
            raise ValueError
        for row in rows:
            number, doi = row["number"], row["doi"]
            # The writer always stores a normalized DOI. A rewritten key
            # must not silently omit a warning or evade duplicate detection.
            if (type(number) is not int or number < 1 or number in numbers
                    or not isinstance(doi, str) or not doi or norm_doi(doi) != doi or doi in seen):
                raise ValueError
            numbers.add(number)
            seen.add(doi)
    except (OSError, ValueError, TypeError, KeyError, RecursionError) as exc:
        raise ValueError("无法核对跨批阅读清单，请选择含 summary.json 的原阅读目录。") from exc
    return ReadingList(directory, manifest, frozenset(seen), checksum)


def matching_items(choices: dict[str, Choice], folder: Path | ReadingList, *,
                   pdf_only: bool = False) -> dict[str, Checked]:
    """Check selected originals. Returned numbers belong to the old list only."""
    batch = folder if isinstance(folder, ReadingList) else reading_list(folder)
    if isinstance(folder, ReadingList) and not _local_directory(batch.directory):
        raise ValueError("原阅读目录已变更，请重新核对。")
    manifest, matches = batch.manifest, {}
    for row in manifest["items"]:
        number, doi = row["number"], row["doi"]
        choice = choices.get(doi)
        if not choice:
            continue
        if pdf_only and (not manifest["with_pdf"] or row.get("status") != _MATCH
                         or not isinstance(row.get("files"), list) or "article.pdf" not in row["files"]):
            continue
        if (choice.doi != doi or (row.get("title"), row.get("year")) != (choice.title, choice.year)
                or any(old and new and old != new for old, new in
                       ((row.get("pmid"), choice.pmid), (row.get("pmcid"), choice.pmcid)))):
            matches[doi] = Checked(number, "unchecked")
            continue
        if row.get("status") == "not_started":
            matches[doi] = Checked(number, "pending")
            continue
        # Only the original number may name a file. Never trust a path in a report.
        try:
            matches[doi] = _status(batch.directory, row, replace(choice, number=number), manifest, include_text=False)
        except (OSError, ValueError, TypeError, KeyError, RecursionError):
            matches[doi] = Checked(number, "unchecked")
    return matches


def skip_existing_pdfs(catalog: Catalog, folder: Path, previous: History = History()) -> History:
    """Exclude exact matches for suggestions only. Never import another run's numbers or outcomes."""
    choices = {c.doi: c for c in catalog.choices
               if c.number not in previous.other_pdf and c.number not in previous.alerts}
    found = matching_items(choices, folder, pdf_only=True)
    matches = frozenset(choices[doi].number for doi, item in found.items() if item.state == "pdf")
    return replace(previous, other_pdf=previous.other_pdf | matches)


def inspect(catalog: Catalog, folder: Path, previous: History = History()) -> History:
    items = checked_items(catalog, folder, include_text=False)

    def numbers(state: str) -> frozenset[int]:
        return frozenset(item.number for item in items if item.state == state)

    # Publication warnings take precedence over a saved copy in either import order.
    alerts = previous.alerts | frozenset(item.number for item in items
                                         if item.reason in PUBLICATION_ALERTS or item.pdf_reason in PUBLICATION_ALERTS)
    complete = (previous.with_pdf | numbers("pdf")) - alerts
    held = (previous.pdf_attention | numbers("attention")) - alerts
    missing = (previous.missing_pdf | numbers("missing")) - alerts
    published = complete | held | missing
    archives = previous.archives | frozenset(item.number for item in items
                                             if "archive.xml" in item.files or "archive.pdf" in item.files)
    manuscripts = previous.manuscripts | frozenset(item.number for item in items if "author-manuscript.pdf" in item.files)
    accounted = published | archives | manuscripts | alerts
    uncertain = (previous.unchecked | numbers("unchecked")) - accounted
    tried = (previous.attempted | numbers("attempted")) - accounted - uncertain
    resolved = accounted | uncertain | tried
    interrupted = (previous.interrupted | numbers("interrupted")) - resolved
    hold = previous.resume_hold | frozenset(item.number for item in items
                                             if item.state in ("interrupted", "pending") and item.caveat)
    pending_lists = previous.pending_lists
    if pending := numbers("pending") - resolved - hold:
        pending_lists |= {(Path(folder).absolute(), pending)}
    return History(published=published, attempted=tried, unchecked=uncertain, with_pdf=complete,
                   missing_pdf=missing - held - complete, archives=archives - alerts,
                   manuscripts=manuscripts - alerts, interrupted=interrupted,
                   other_pdf=previous.other_pdf - alerts, alerts=alerts,
                   not_started=previous.not_started - resolved - interrupted,
                   resume_hold=hold - resolved, pending_lists=pending_lists)
