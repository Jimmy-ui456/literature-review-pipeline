"""Optional EndNote temporary citations from a reviewed run and its current library export."""
from __future__ import annotations

import hashlib
import re
from pathlib import Path

from .jsonio import MAX_INPUT_JSON_BYTES, loads, read_bounded
from .models import BibliographyRow, Record
from .outputs import _write_csv
from .reference_export import verify_endnote_rows


def verify_review_export(original: Path, metadata: dict) -> None:
    """Check local run consistency. File hashes do not authenticate a reviewer."""
    from .evidence import bound_review_reference

    folder = original.parent
    manifest_file = folder / "run_manifest.json"
    ready = folder / "review_ready.json"
    invalid = "生成临时引文需选择完整运行目录内的 review_references.xml"
    if original.name != "review_references.xml" or not manifest_file.is_file() or not ready.is_file():
        raise ValueError(invalid)
    manifest = loads(read_bounded(manifest_file, 16 * 1024 * 1024, invalid))
    if not isinstance(manifest, dict) or manifest.get("status") not in ("completed", "completed_with_warnings"):
        raise ValueError("运行未正常结束，不能生成临时引文")
    exports = manifest.get("reference_exports")
    counts = manifest.get("counts")
    review = manifest.get("review_input")
    if (not isinstance(exports, dict) or exports.get("source") != ready.name
            or not isinstance(counts, dict) or not isinstance(review, dict)
            or type(counts.get("review_ready")) is not int or type(exports.get("records")) is not int
            or type(review.get("decisions")) is not int or review["decisions"] < metadata["entries"]
            or not (counts["review_ready"] == exports["records"] == metadata["entries"] > 0)
            or metadata["skipped"]):
        raise ValueError("审核记录、书目或数量不完整，不能生成临时引文")
    hashes = exports.get("sha256")
    raw = read_bounded(ready, MAX_INPUT_JSON_BYTES, "审核通过清单超过 200 MiB，请分批审核或在 EndNote 中手动插入")
    if (not isinstance(hashes, dict) or hashes.get(original.name) != metadata["sha256"]
            or hashes.get(ready.name) != hashlib.sha256(raw).hexdigest()):
        raise ValueError("书目或审核通过清单与运行时的校验值不符，不能生成临时引文")
    try:
        rows = loads(raw)
    except ValueError as exc:
        raise ValueError("审核通过清单无法读取，请选用原始运行目录") from exc
    del raw
    if not isinstance(rows, list) or len(rows) != metadata["entries"]:
        raise ValueError("审核通过清单的实际条数与原书目不符，不能生成临时引文")
    topic_hash = manifest.get("topic_hash")
    if not isinstance(topic_hash, str) or not re.fullmatch(r"[0-9a-f]{64}", topic_hash):
        raise ValueError("运行清单缺少有效的课题校验值，不能生成临时引文")
    for pos, item in enumerate(rows, 1):
        if not bound_review_reference(item, topic_hash):
            raise ValueError(f"审核通过清单第 {pos} 条的课题、书目或证据无法对应，请回查原审阅记录")
    verify_endnote_rows(original, rows, metadata["sha256"])


def _temporary_citation(record: Record | BibliographyRow, number: str) -> str:
    # Do not guess the order of names, turn a corporation into a personal
    # surname, or let punctuation introduce another EndNote citation.
    first = record.authors[0] if record.authors else ""
    family, comma, given = first.partition(",")
    family = family.strip()
    if (not comma or not given.strip() or ",," in first or first.endswith(",")
            or not re.fullmatch(r"[12][0-9]{3}", record.year)
            or not re.fullmatch(r"[^\W\d_]+(?:[ .’'‐-][^\W\d_]+)*", family)
            or not re.fullmatch(r"[1-9][0-9]{0,9}", number)):
        return ""
    return "{" + family + ", " + record.year + " #" + number + "}"


_NUMBER_PROBLEMS = {
    "missing": "缺少记录号，请从当前 EndNote 文献库直接导出 XML",
    "invalid": "记录号格式异常，请核对原记录",
    "multiple": "同一条目有多处记录号，请重新导出",
    "duplicate": "不同条目的记录号重复，请核对是否混入了另一份导出文件",
    "producer": "导出软件标记与 EndNote 不符，请直接从 EndNote 导出",
    "key": "记录号与 EndNote 关联编号不一致，请核对原记录",
    "library": "文献库标记与前文不一致，请核对整批记录的来源",
}


def write_citations(out: Path, records: list[BibliographyRow], numbers: list[str], *, matched: bool,
                    problems: dict[str, list[int]] | None = None) -> dict:
    """Only a complete one-to-one round trip can produce a clipboard aid."""
    if problems:
        # Use positions in the entire returned XML, including skipped records.
        # Do not write any library paths, internal keys or invalid identifiers.
        filename = "endnote_citation_issues.csv"
        details = sorted((pos, _NUMBER_PROBLEMS[key]) for key, positions in problems.items() for pos in positions)
        issue_rows = ({"导回序号": pos, "需要核对": reason} for pos, reason in details)
        _write_csv(out / filename, issue_rows, ["导回序号", "需要核对"])
        reason = "请先核对书目差异和记录号。" if not matched else "请核对导回文件中的记录号和来源。"
        return {"status": "blocked", "reason": reason, "written": 0, "issue_file": filename,
                "issues": [{"reason": _NUMBER_PROBLEMS[key], "first": positions[0], "count": len(positions)}
                           for key, positions in problems.items()]}
    if not matched:
        return {"status": "blocked", "reason": "书目核对有差异，请先回查。", "written": 0}
    if (len(numbers) != len(records) or not all(numbers) or len(set(numbers)) != len(numbers)):
        return {"status": "blocked", "reason": "EndNote 记录号缺失、重复或无效，或导出来源不一致。请从同一 EndNote 文献库重新导出。",
                "written": 0}
    count = 0

    def rows():
        nonlocal count
        for record, number in zip(records, numbers, strict=True):
            cite = _temporary_citation(record, number)
            count += int(bool(cite))
            yield {"题名": record.title, "DOI": record.doi, "PMID": record.pmid, "EndNote 记录号": number,
                   "临时引文": cite, "提示": "请核对当前库并用 Word 插件格式化" if cite else "作者姓名或年份需人工确认，请在 EndNote 中插入"}

    filename = "endnote_citations.csv"
    _write_csv(out / filename, rows(), ["题名", "DOI", "PMID", "EndNote 记录号", "临时引文", "提示"])
    return {"status": "ready" if count == len(records) else "manual_check", "file": filename,
            "written": count, "manual": len(records) - count}
