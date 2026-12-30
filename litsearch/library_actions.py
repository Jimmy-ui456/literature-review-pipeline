"""Local-only actions used by the optional desktop assistant."""
from __future__ import annotations

import os
import re
import secrets
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from tempfile import mkdtemp

from . import cli
from .document_parse import IMAGE_SUFFIXES, Options, ParseError, export_document, preview_page
from .document_review import comparison_outcome
from .jats_tables import JATS_SUFFIXES
from .table_area import PagePreview
from .library_check import compare_files
from .library_import import LIBRARY_SUFFIXES
from .topics import validate_aliases


@dataclass(frozen=True)
class Result:
    message: str
    report: Path
    attention: bool
    suggestions: tuple[str, ...] = ()


def _export(value: str) -> Path:
    path = Path(value)
    if path.suffix.lower() not in LIBRARY_SUFFIXES:
        raise ValueError("请选择 PubMed NBIB、RIS、ENW、EndNote XML 或 BibTeX，不能直接选择文献库。")
    if not path.is_file():
        raise ValueError(f"找不到 {path.name}，请重新选择。")
    return path.absolute()


def _output_parent(parent: str) -> Path:
    if not parent or not Path(parent).is_dir():
        raise ValueError("请选择保存结果的文件夹。")
    return Path(parent).absolute()


def _destination(parent: str, task: str) -> Path:
    prefix = datetime.now().strftime(task + "-%Y%m%d-%H%M%S-")
    return Path(mkdtemp(dir=_output_parent(parent).resolve(), prefix=prefix))


def _screen_folder(value: str) -> Path:
    if value:
        folder = Path(value)
        for candidate in (folder, folder / "screen"):
            if (candidate / "run_manifest.json").is_file():
                return candidate.resolve()
    raise ValueError("请选择一次已完成的检索或初筛结果文件夹。")


def synthesize(results: tuple[str, ...], parent: str, *, title: str = "", outline: str = "",
               previous: str = "", draft: str = "", lock: str = "", unlock: str = "") -> Result:
    """Use the same checks as the CLI, including for a blank, planning-only outline."""
    from .synthesis import prepare

    target = _output_parent(parent) / (datetime.now().strftime("synthesis-%Y%m%d-%H%M%S-") + secrets.token_hex(4))
    counts = prepare(target, runs=tuple(_screen_folder(p) for p in results),
                     title="" if outline or previous else title.strip(),
                     outline_file=Path(outline) if outline else None, previous=Path(previous) if previous else None,
                     draft=Path(draft) if draft else None, lock=tuple(lock.split()), unlock=tuple(unlock.split()))
    message = (f'共 {counts["points"]} 个问题，{counts["gaps"]} 个需补证据，'
               f'{counts["exported_points"]} 个已列入核对稿。打开报告可调整大纲和关联。')
    return Result(message, target / "index.html", counts["exported_points"] < counts["points"])


def group_reading(folder: str, text: str, parent: str) -> Result:
    from .reading_groups import prepare, write_groups

    _output_parent(parent)
    data, buckets = prepare(_screen_folder(folder), [word.strip() for word in text.splitlines() if word.strip()])
    page = write_groups(_destination(parent, "reading"), data, buckets)
    counts = data["groups"]
    message = (f'原候选 {data["retained"]:,} 条，两组词都有 {counts["both"]:,} 条。'
               f'另有未保留线索 {counts["extra"]:,} 条，单独核对 {counts["check"]:,} 条。')
    return Result(message, page, bool(counts["check"] or data["run"]["input_status"] == "partial"
                                      or data["run"]["status"] == "completed_with_warnings"))


def assess(results: tuple[str, ...], parent: str, *, limit: str = "20", seed: str = "0", labels: str = "") -> Result:
    """Make a local blind assignment or score the same independently labeled sample."""
    from .screening_benchmark import _labels, prepare_sample
    from .screening_report import write_assignment, write_scores

    _output_parent(parent)
    if not results:
        raise ValueError("请先添加检索或初筛结果文件夹，可添加多个课题。")
    runs = [_screen_folder(path) for path in results]
    if len(set(runs)) != len(runs):
        raise ValueError("选中了重复的结果，请只保留一份。")
    if not re.fullmatch(r"[1-9][0-9]{0,8}", limit.strip()):
        raise ValueError("每个课题的抽样数请填写正整数，最多 9 位。")
    if not re.fullmatch(r"[0-9]{1,9}", seed.strip()):
        raise ValueError("抽样组号请填写 0 或正整数，最多 9 位。")
    if labels and (Path(labels).suffix.lower() not in (".xlsx", ".csv") or not Path(labels).is_file()):
        raise ValueError("请选择已填好的盲评 XLSX 或 CSV 表格。")
    cases, context = prepare_sample(runs, int(limit), int(seed))
    if not labels:
        page, filename, attention = write_assignment(_destination(parent, "blind"), cases, context)
        hint = "请用保留原始换行的工具按 UTF-8 编辑。" if filename.endswith(".csv") else ""
        return Result(f"已抽 {len(cases):,} 条。请在 {filename} 第一列填写判断，保存后选为“已填表格”。{hint}",
                      page, attention)
    try:
        answers = _labels(Path(labels), cases)
    except ValueError as exc:
        raise ValueError(f"{exc}。请核对结果目录、抽样数和组号。") from exc
    if not any(answer in ("纳入", "排除") for answer in answers.values()):
        raise ValueError("还没有明确判断。请先在第一列选“纳入”或“排除”，保存后再评测。")
    page, totals, attention = write_scores(_destination(parent, "score"), cases, answers, context)
    return Result(f'已判断 {totals["labeled"]:,} / {len(cases):,} 条。漏收 {totals["fn"]:,} 条，'
                  f'误收 {totals["fp"]:,} 条。只评估已取回的样本。', page, attention)


def coverage(reference: str, first: str, parent: str, *, second: str = "") -> Result:
    """Compare a local, independently chosen DOI list with one or two saved runs."""
    from .known_papers import write_coverage
    from .screening_benchmark import known_coverage

    source = Path(reference)
    if not source.is_file() or source.suffix.lower() not in (*LIBRARY_SUFFIXES, ".csv"):
        raise ValueError("请选择导出的书目文件或仅含 DOI 一列的 CSV。")
    folders = [_screen_folder(first)]
    if second:
        folders.append(_screen_folder(second))
        if folders[0] == folders[1]:
            raise ValueError("两次选了同一份结果，请更换第二次结果或将它清空。")
    report = known_coverage(source, folders, library=source.suffix.lower() != ".csv")
    page, attention = write_coverage(_destination(parent, "coverage"), report)
    summary = "，".join(f"{name}保留 {run['hits']['retained']:,}"
                       for name, run in zip(("第一次", "第二次") if second else ("本次",), report["runs"]))
    message = f"清单含 {report['known_dois']:,} 个不同 DOI，{summary}。"
    if attention:
        message += "请打开报告核对范围和遗漏。"
    return Result(message, page, attention)


def _desktop_tesseract() -> str:
    # A Windows shortcut may start before changes to PATH take effect.
    programs = os.environ.get("ProgramFiles")
    if os.name == "nt" and programs and Path(programs).is_absolute():
        installed = Path(programs) / "Tesseract-OCR" / "tesseract.exe"
        if installed.is_file():
            return str(installed)
    return "tesseract"


def _table_message(report: dict, summary: dict, page: str) -> tuple[str, bool]:
    if "jats" in report:
        count = summary["tables_with_cells"]
        total = len(report["tables"])
        flagged = sum(bool(c.get("review_flags")) for t in report["tables"] for c in t["cells"])
        if not count:
            return f"全文 XML 的 {total} 张表均未提供可读取的行列。请查看原文或改用 PDF。", True
        prefix = f"全文 XML 共 {total} 张表，已拆格 {count} 张。"
        if summary["status"] == "partial":
            return prefix + "部分内容未读出，请先查原表目录。", True
        return prefix + (f"{flagged} 格带提示。" if flagged else "") + "请结合表题、表注核对。", bool(flagged)
    prefix = f"第 {page} 页" + ("框选范围内" if report.get("selection") else "")
    if missing := summary.get("missing_ocr_languages"):
        return f"{prefix}未能加载 {', '.join(missing)}。请检查语言包目录或安装所需语言包。", True
    issues = [issue for entry in report["errors"] for issue in entry.get("errors", [entry])]
    if any("Tesseract executable missing" in issue.get("error", "") for issue in issues):
        return f"{prefix}需要 OCR，但未找到 Tesseract。请安装后重试。", True
    check = report["pages"][0].get("ocr_check") or {}
    if report.get("selection", {}).get("possible_cuts"):
        warning = f"第 {page} 页选框边缘有印迹，请检查内容是否截断。"
        if extra := check.get("unmatched_check_cells"):
            warning += f"报告中另有 {extra} 格在“复查未对齐”。"
        return warning, True
    if any(issue.get("layer") == "ocr_check_split" for issue in issues):
        return f"{prefix}的表格可能跨过中线，请换用整页复查。", True
    if any(issue.get("layer") == "ocr_check_parallel" for issue in issues):
        return f"{prefix}仅在复查时找到候选，请看整页区分跨栏表和并排的表。", True
    count = summary["tables_with_cells"]
    if not count:
        if check.get("unmatched_check_cells"):
            return f"{prefix}仅在复查时找到候选，请在“复查未对齐”中对照原图。", True
        if any(issue.get("layer") in {"ocr", "ocr_check"} for issue in issues):
            return f"{prefix}的 OCR 未完成，请打开报告查看原因。", True
        if summary.get("located_only_regions"):
            return f"{prefix}只定位到表格区域，请对照原图确认。", True
        if summary.get("without_cells") and all(issue.get("layer") == "table_detection" for issue in issues):
            return f"{prefix}未找到可靠的表格。若原页有表格，请框选后复查。", True
        if issues:
            return f"{prefix}未能提取表格，请打开报告查看原因。", True
        return f"{prefix}没有找到表格，请确认页码或换一种复查方式。", True
    if any(issue["layer"] in {"ocr", "ocr_check"} for issue in issues):
        return f"{prefix}有 {count} 个候选，OCR 未完成。请打开报告查看原因。", True
    undecoded = sum("check_pdf_glyph" in cell.get("review_flags", ())
                    for table in report["tables"] for cell in table.get("cells", ()))
    if undecoded:
        return f"{prefix}有 {undecoded} 格含未解码字符，请对照原图。", True
    if check and any(check.get(key) for key in ("different_cells", "unmatched_cells", "unmatched_check_cells")):
        return f"{prefix}有 {count} 个候选。{comparison_outcome(report)}。请对照原图。", True
    if summary["status"] == "partial" or check.get("unmatched_check_cells"):
        return f"{prefix}有 {count} 个候选，部分内容待核对。请查看报告中的提示。", True
    flagged = sum(bool(cell.get("review_flags") or cell.get("check_reading", {}).get("review_flags"))
                  for table in report["tables"] for cell in table.get("cells", ()))
    if flagged:
        return f"{prefix}有 {count} 个表格候选，其中 {flagged} 格带提示。请对照原图。", True
    return f"{prefix}有 {count} 个表格候选。请打开报告，逐格核对原图。", False


@dataclass(frozen=True)
class TableSelection:
    page: int
    sha256: str
    area: str
    repeat: bool = False
    deskew: bool = False


def _table_source(document: str, page: str) -> tuple[Path, str]:
    source = Path(document)
    if not (source.suffix.lower() == ".pdf" or source.suffix.lower() in IMAGE_SUFFIXES) or not source.is_file():
        raise ValueError("请选择一份本地 PDF 或图片。")
    if not re.fullmatch(r"[0-9]{1,6}", page.strip()) or not int(page):
        raise ValueError("请输入一个从 1 开始的页码，例如 3。")
    return source, str(int(page))


def _table_error(exc: ParseError):
    error = str(exc)
    if error.startswith("PDF/XML comparison"):
        raise ValueError("未能确认 PDF 和 XML 属于同一篇正文。请核对首页题名、DOI 和文章类型，"
                         "也可取消对照后分别查看。") from exc
    if "Expected a JATS" in error:
        raise ValueError("请选择论文全文 XML（JATS）。EndNote 书目 XML 请在“本地初筛”中打开。") from exc
    if "No JATS table-wrap" in error:
        raise ValueError("全文 XML 中没有找到表格标签，请打开原文或改用 PDF。") from exc
    if "JATS" in error:
        raise ValueError("全文 XML 未能解析。请使用完整的 UTF-8 JATS 论文，核对文件大小和表格结构。") from exc
    if "--tessdata-dir" in error:
        raise ValueError("语言包目录不可用，请重新选择或恢复默认。") from exc
    if "cuts through PDF text" in error:
        raise ValueError("选框切到了文字，请重新框选，在表格四边留一点空白。") from exc
    if "--table-area" in error:
        raise ValueError("选框无效或过小，请重新框选完整表格。") from exc
    if "Source changed" in error:
        raise ValueError("文件内容已变，请重新预览和框选。") from exc
    if "Invalid or excessive page range" in error:
        raise ValueError("页码超出文件范围。请按 PDF 的实际页数填写，单张图片填 1。") from exc
    if error.startswith("Missing ") or "parsing dependencies" in error or "No module named" in error:
        raise ValueError("缺少表格解析组件，请先安装项目的 parsing 扩展。") from exc
    if "max_input_bytes" in error:
        raise ValueError("文件超过 50 MB，请单独保存要核对的页面。") from exc
    if "max_pixels" in error or "max_output_bytes" in error:
        raise ValueError("页面或报告过大，请裁剪表格区域后重试。") from exc
    if "max_seconds" in error:
        raise ValueError("解析超时，请单独保存表格区域后重试。") from exc
    if error.startswith(("Cannot parse PDF", "Failed to load PDF")) or "cannot identify image" in error:
        raise ValueError("无法读取该文件，请检查文件格式、完整性和打开权限。") from exc
    if "nonempty file" in error:
        raise ValueError("文件为空，请重新选择。") from exc
    if "symlink/junction/reparse point" in error:
        raise ValueError("保存路径包含链接，请选择普通本地文件夹。") from exc
    raise


def preview_table(document: str, page: str, parent: str) -> PagePreview:
    source, page = _table_source(document, page)
    _output_parent(parent)
    try:
        return preview_page(source.absolute(), int(page))
    except ParseError as exc:
        _table_error(exc)


def review_table(document: str, page: str, parent: str, *, mode: str = "auto", language: str = "eng",
                 selection: TableSelection | None = None, tessdata_dir: str | None = None,
                 compare_jats: str | None = None) -> Result:
    """Review one physical page or a structured article. Never access the active library."""
    article = Path(document)
    if compare_jats is not None:
        companion = Path(compare_jats)
        if (article.suffix.lower() != ".pdf" or mode != "auto" or companion.suffix.lower() not in JATS_SUFFIXES
                or not companion.is_file()):
            raise ValueError("请用 PDF 的“按需识别”并选择同一篇论文的本地全文 XML。")
        compare_jats = str(companion.absolute())
    if article.suffix.lower() in JATS_SUFFIXES:
        if not article.is_file():
            raise ValueError("请选择一份本地论文全文 XML。")
        if mode != "auto" or selection is not None or page.strip() not in {"", "1"} or tessdata_dir:
            raise ValueError("全文 XML 按表格顺序读取，无需页码、框选或 OCR。")
        return _export_review(article, Options(max_pages=1, ocr="off"), parent, "")
    source, page = _table_source(document, page)
    pdf = source.suffix.lower() == ".pdf"
    if mode not in ("auto", "page", "deskew", "left", "right", "area") or language not in ("eng", "chi_sim+eng"):
        raise ValueError("请选择复查方式和识别语言。")
    if (mode == "area") != (selection is not None) or (selection and (
            selection.page != int(page) or not selection.sha256 or not selection.area)):
        raise ValueError("请在当前页重新框选表格。")
    if selection and selection.deskew and not selection.repeat:
        raise ValueError("转正仅用于第二次识别，请在选区窗口选择“转正复查”。")
    side = mode if mode in ("left", "right") else None
    if side and not pdf:
        raise ValueError("半页复查仅适用于 PDF。图片请选择整页复查。")
    check_dpi = check_layout = None
    if selection and selection.repeat:
        check_layout = "auto"
        if pdf:
            check_dpi = 210
    elif pdf and (side or mode in ("page", "deskew")):
        check_dpi = 290
    elif mode in ("page", "deskew"):
        check_layout = "column"
    opts = Options(pages=page, max_pages=1, ocr="auto" if mode in ("auto", "area") else "always",
                   language=language, tesseract=_desktop_tesseract(), dpi=290 if selection else 210,
                   tessdata_dir=tessdata_dir, compare_jats=compare_jats,
                   table_area=selection.area if selection else None,
                   source_sha256=selection.sha256 if selection else None,
                   ocr_layout="column" if selection else "auto",
                   ocr_check_dpi=check_dpi, ocr_check_side=side, ocr_check_layout=check_layout,
                   ocr_check_deskew=selection.deskew if selection else mode == "deskew")
    return _export_review(source, opts, parent, page)


def _export_review(source: Path, opts: Options, parent: str, page: str) -> Result:
    # export_document must check the original parents and create the directory itself.
    out = _output_parent(parent) / (datetime.now().strftime("table-%Y%m%d-%H%M%S-") + secrets.token_hex(4))
    try:
        report, summary = export_document(source.absolute(), opts, out, review_html=True, review_xlsx=True)
    except ParseError as exc:
        _table_error(exc)
    message, attention = _table_message(report, summary, page)
    if check := report.get("xml_comparison"):
        from .table_crosscheck import comparison_text, reference_text

        if not check["native_tables"]:
            message += reference_text(check) or "没有可对照 XML 的文字表。"
        elif report["errors"] or any("check_pdf_glyph" in cell.get("review_flags", ())
                                     for table in report["tables"] for cell in table["cells"]):
            message += f"另有 {check['matched_tables']}/{check['native_tables']} 张文字表已对照 XML。" + reference_text(check)
        else:
            message = comparison_text(check) + ("请查看未对照原因。" if check["skipped"] else "请对照原图。")
        attention = attention or not check["matched_tables"] or bool(check["skipped"])
    return Result(message, Path(summary["review_html"]), attention)


def practice(parent: str) -> Result:
    """Create fictional records only. Never use files selected in another tab."""
    from .reference_demo import run

    out = _destination(parent, "practice")
    run(out)
    return Result("已生成 3 条虚构书目。打开指南可试查摘要和关键词，也可选择一种格式导入。",
                  out / "index.html", False)


def screen(files: tuple[str, ...], text: str, parent: str, *, identifiers_only: bool = False,
           keyword_hints: bool = False) -> Result:
    if not files:
        raise ValueError("请添加至少一份导出的书目文件。")
    inputs = [_export(value) for value in files]
    if len(set(inputs)) != len(inputs):
        raise ValueError("同一份文件只需添加一次。")
    terms = [line.strip() for line in text.splitlines() if line.strip()]
    if not terms or len(terms) > 100:
        raise ValueError("请填写 1 至 100 个关键词或短语，每行一个。")
    try:
        existing = set(validate_aliases(terms))
    except ValueError as exc:
        raise ValueError("每行限 120 个字符。请去掉检索语法、引号和通配符。") from exc
    out = _destination(parent, "screen")
    # Use the CLI's validation and offline path, with a fresh cache and no PDF library.
    parser = cli.build_parser()
    args = parser.parse_args([
        *(f"--from-library={p}" for p in inputs), *(f"--keyword={term}" for term in terms),
        *(["--merge-by-id-only"] if identifiers_only else []),
        *(["--library-keyword-hints"] if keyword_hints else []),
        f"--out-dir={out}", f"--cache-dir={out / 'cache'}", f"--pdf-dir={out / 'pdfs'}",
        "--skip-download", "--skip-pdf-extraction",
        "--email", "", "--openalex-api-key", "", "--ncbi-api-key", "",
    ])
    cli._validate_args(parser, args)
    data = cli.run(args)
    attention = data["status"] != "completed"
    message = f"读入 {data['raw']:,} 条，去重后 {data['deduplicated']:,} 条，初筛保留 {data['retained']:,} 条。"
    groups = data.get("library_keyword_groups")
    notices = data.get("source_notice_records")
    if groups:
        message += f"关键词补查另有 {groups:,} 组线索。"
        attention = True
    if notices:
        message += f"有 {notices:,} 条来源通知线索，请查版本提示。"
        attention = True
    gaps = data.get("keyword_gaps", {})
    title_only = gaps.get("title_only", {}).get("records", 0)
    if title_only:
        message += f"未入选中有 {title_only:,} 条只查了题名，请核对摘要。"
        attention = True
    additions = []
    count = gaps.get("by_kind", {}).get("spelling")
    if count:
        # Only generated spelling alternatives that occur in discarded
        # records. A broader phrase must never be offered as an alias.
        for word in gaps.get("spelling_examples", ()):
            if len(terms) + len(additions) >= 100:
                break
            try:
                term, = validate_aliases([word])
            except ValueError:
                continue
            if term not in existing:
                additions.append(term)
                existing.add(term)
        message += f"另有 {count:,} 条写法线索。"
        if len(additions) == 1 and len(additions[0]) <= 32:
            message += f"可试“{additions[0]}”。"
    if data["library_skipped"]:
        message += f"另有 {data['library_skipped']:,} 条未读入，请回查。"
    elif not any((count, notices, groups, title_only)):
        if not data["retained"]:
            message += "请核对关键词和书目是否包含摘要。"
        else:
            message += "请打开报告查看提醒。" if attention else "候选仍需复核。"
    return Result(message, out / data["overview_file"], attention, tuple(additions))


def check(original: str, returned: str, parent: str, citations: bool = False, *,
          check_search_fields: bool = False) -> Result:
    if not original or not returned:
        raise ValueError("请分别选择导入前的文件和从文献软件重新导出的文件。")
    left, right = _export(original), _export(returned)
    if left.samefile(right):
        raise ValueError("两次选择了同一份文件。请从文献软件重新导出一份用于核对。")
    if citations and (left.name != "review_references.xml" or right.suffix.lower() != ".xml"):
        raise ValueError("生成临时引文需要原运行目录内的 review_references.xml 和从 EndNote 重新导出的 XML。")
    out = _destination(parent, "check")
    data = compare_files(left, right, out, endnote_citations=citations, check_search_fields=check_search_fields)
    attention = data["status"] != "matched"
    message = (f"原文件 {data['original']['entries']:,} 条，导回 {data['returned']['entries']:,} 条，"
               f"所查字段一致 {data['counts']['exact']:,} 条。")
    if versions := data.get("version_checks"):
        message += f"先核对 {versions['records']:,} 条记录的通知或版本标记。"
    if search := data.get("search_fields"):
        if search["compared_pairs"]:
            message += f"摘要或关键词待查 {search['changed_pairs']:,} 条。"
        else:
            message += "没有可配对条目，未比较摘要和关键词。"
    if citations:
        result = data["endnote_citations"]
        attention |= result["status"] != "ready"
        if result["status"] == "blocked":
            message += "未生成临时引文，请查报告。"
        else:
            message += f"临时引文 {result['written']:,} 条，需手动插入 {result['manual']:,} 条。"
    elif attention:
        message += "请查看差异。"
    return Result(message, out / "library_check.html", attention)
