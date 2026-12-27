"""Optional, read-only projection of document cells for human inspection."""
from __future__ import annotations

import re
from collections import Counter, defaultdict
from io import BytesIO
from typing import Iterator

from .ocr_layout import WEAK_NUMBER_CONFIDENCE, is_numeric_cell, page_box
from .table_crosscheck import CELL_STATUS, comparison_text, skipped_text

_FLAGS = {
    "check_xml_difference": "PDF 与 XML 同一位置的文字不同，请查原图，注意脚注、空格、小数点和符号",
    "check_xml_notation": "有空白、标注或未读出内容，不能按文字相同处理，请查原表",
    "check_xml_spacing": "两份读数中空格位置有差异，请核对原表的数值、分组和单位",
    "check_jats_superscript": "原表含上标，可能表示脚注、幂或单位，请结合表题和表注核对",
    "check_jats_reference": "原表含交叉引用，请核对所指的脚注或文献，勿当作数值",
    "check_jats_formula": "公式按 XML 的上下标结构标示，^ 表示上标，_ 表示下标，须核对原式和单位",
    "check_jats_tex": "此处仅转写 TeX 中的简单符号，未执行公式。请核对原式、单位和上下标",
    "check_jats_content": "这格含图片、公式或未能展开的内容，须回到原表检查",
    "check_jats_gap": "这行的单元格不齐，请检查缺格和错列",
    "low_confidence": "含低置信度识别词",
    "check_column_confidence": "这格的识别置信度比同列多格低，请逐位核对数字",
    "check_decimal_places": "这格的小数位比同列其他读数少，请核对是否漏了一位",
    "check_decimal_separator": "请对照同列小数，检查小数点",
    "check_sign": "请对照同列带符号的数值，检查正负号",
    "check_unit_case": "同列单位大小写不同",
    "check_unit_shape": "单位所在行出现数字，请放大核对字母、数字和单位",
    "check_unit_noise": "单位行可能混入表格线或其他符号，请核对原图",
    "check_unit_disagreement": "两次 OCR 的表头单位不同或有漏读，请核对原图和大小写",
    "check_empty_unit": "表头里只读到空括号，请回查原图中的单位",
    "check_missing_unit": "同一行的其他列有单位，本列未读到，请回查表头",
    "check_caption_boundary": "已将表头上方的文字单独保留，请核对表题和首行分界",
    "check_row_join": "这行由同一高度的两段读数拼合，请核对行归属",
    "check_numeric_reading": "数值列中的识别片段无法确认为数值，请逐字核对原图",
    "check_row_origin": "表头可能有残缺或另起一行的单位，请核对第一行数据的位置",
    "check_row_boundary": "两行残缺的读数在原图上重叠，请核对从此处开始的行名和读数",
    "check_row_gap": "上方多列有未识别的印迹，可能漏行，请按原图核对行名和数字",
    "check_table_fragment": "只识别出原表的一部分，请回看整表核对表头、行名和读数的对应关系",
    "check_header_brackets": "首行括号不完整，请核对表头和单位",
    "check_unassigned_ink": "两列之间多行有未归入单元格的印迹，请检查漏列、符号和单位",
    "check_reading_tail": "读数右侧还有未识别的印迹，请核对是否漏了误差、单位或其他符号",
    "check_left_edge": "表格左侧多行有未读出的印迹，可能漏了行名或整列。请先对照原图核对列号",
    "check_right_edge": "表格右侧多行有未读出的印迹，请对照原图检查末列和单位是否完整",
    "check_number_format": "请核对数值格式和缺失的数字",
    "check_label_digits": "行编号中的字母或符号容易与数字混淆，请逐字核对原图",
    "check_digit_shape": "有数字的字形与表中其他读数不一致，请放大原图逐位核对",
    "check_triangle": "识别为 A 的字形底部有横线，请放大原图核对 A 和 Δ",
    "check_leading_ink": "小数点前方还有印迹，请对照原图检查整数部分是否漏读",
    "check_unit_marker": "数值末尾读到了等号，请核对原图中的符号或单位",
    "check_sign_shape": "数值开头读到了长横线或等号，请对照原图核对正负号",
    "check_bound_bar": "首个字符下方有短横，请核对原图是否为 ≤ 或 ≥，以及首位数字",
    "check_bound_symbol": "同列多处有比较符号，请对照原图核对这里的货币符号或上下限",
    "check_pair_pattern": "同列多行是成对数字，请核对这里是否漏掉了 ± 或其他分隔符",
    "check_exponent": "请核对 10 后面的数字是否为上标，并检查指数的正负号",
    "check_pdf_superscript": "疑似上标，请对照原图区分脚注和指数。原始字符见 document.json",
    "check_pdf_subscript": "疑似下标，请结合原图核对名称、符号和数字的位置。原始字符见 document.json",
    "check_split_decimal": "数字分成两个识别片段，请对照原图和原始识别词",
    "check_column_divider": "识别到重复竖线，请核对是否分属两列",
    "check_column_split": "按表头单位和多行数字的间距拆分了相邻列，请核对列归属",
    "check_header_alignment": "表头与下方读数没有对齐，请对照原图核对列名和单位",
    "check_note_column": "请核对备注列和每行读数的对应关系，确认没有混入相邻栏的正文",
    "check_adjacent_prose": "已分开相邻正文，请对照原页检查表格两侧是否漏列",
    "check_selected_area": "只解析了框选范围，请确认表题、单位和最外一行一列完整",
    "check_number_pair": "请核对两数之间是 ±、+、其他符号，还是分属两列",
    "check_lower_bar": "加号下方还有一条短横，请放大原图核对是否为 ±",
    "check_mixed_separator": "同列小数点与逗号混用，请核对原图",
    "check_interrupted_rules": "末行边框中断，请核对行列和数值",
    "check_wrapped_label": "行名跨行，请核对括号内容与右侧数值的对应关系",
    "check_wrapped_cell": "多个识别行归入同一格，请核对表头、单位和换行位置",
    "check_header_overlap": "表头片段跨列，未归入单格，请查看原始片段并核对单位",
    "check_pdf_glyph": "有未解码的 PDF 字符，请核对原页的符号和单位",
    "check_pdf_alignment": "三线表根据留白推断列界，请核对表头、单位与读数的对应关系",
    "check_pdf_comparison": "对照表根据横线与文字位置分列，请核对行名、列名、单位和上下标",
    "check_pdf_shaded_columns": "根据有底色的表头和数据位置分列，请核对列名、单位和每行的归属",
    "check_pdf_shared_heading": "表头可能覆盖多列，请同时核对上层表头、列名、单位和换行文字",
    "check_pdf_triangular_pairs": "逐对比较表，请核对行列对象、指标、上下标和 ± 所表示的含义",
    "check_pdf_dash": "保留原表横线，不能按零处理或从对角线另一侧补值",
    "check_ocr_page_number": "附近疑似有目录标题，右侧数字可能是页码，请核对原页，勿直接当作测量值",
    "check_pdf_group": "根据横线与重复行名推断分组，请核对跨行组名和上层表头",
    "check_pdf_section": "按横线之间的组名分组，请核对行名和列名",
    "check_pdf_section_order": "不同区段中有重复的行名，无法确认分组，请对照原页核对组名和行序",
    "check_pdf_header_extension": "首轮提取可能截断了最右列的表头，已按原页字符补全，请核对",
    "check_pdf_header_gap": "列名内有较大间隔，请对照原页确认分开的文字或单位属于哪一列",
    "check_pdf_label_gap": "行名内有较大间隔，请核对行名旁的文字或数字是否属于这一格",
    "check_pdf_overprint": "原页有字符重叠，请核对文字、数字和小数点",
    "check_pdf_frame_coverage": "表框中有文字未进入单元格，请对照原表检查缺字或缺列",
    "check_pdf_open_side": "左右外框未画全，已按多行横线的端点补入边列，请对照原表核对列名和数据",
    "check_pdf_rule_shift": "首读分界线与原图偏离，已按印刷线重新分格，请核对数字和跨行范围",
    "check_pdf_rule_alignment": "分界线与原图不一致，无法安全调整，请核对相邻格里的文字和数字",
    "check_pdf_table_tail": "横线下方还有按列对齐的内容，请回到原页核对是否漏行",
    "check_pdf_below_frame": "这格含有表框下方的文字，请核对是否属于本表",
    "check_pdf_uncertain_heading": "上层表头的范围不明确，请对照原图确认它对应哪些列",
    "check_pdf_unit_brackets": "单位括号不完整，请对照原图核对列名和单位",
    "check_pdf_parenthesis": "两个数之间的括号不完整，已保留原样，请查原文核实",
    "check_pdf_column_groups": "请核对竖排组名和同名列的上层表头。续表没印出的组名保留空白",
    "check_ocr_difference": "两次 OCR 读数不同，请回查原图",
    "check_ocr_alignment": "两次 OCR 未对齐，请核对位置和行列",
    "weak_unpaired_number": f"未能交叉核对，最低词置信度低于 {WEAK_NUMBER_CONFIDENCE}，请逐位核对原图",
}
_HEADERS = ("复核顺序", "页码", "表格编号", "行", "列", "原文或识别值", "核对提示", "人工备注",
            "最低词置信度", "来源", "跨行", "跨列", "位置", "单元格编号", "OCR 原始片段")
_WIDTHS = (14, 9, 25, 8, 8, 38, 38, 30, 15, 14, 8, 8, 34, 34, 36)
_GROUPED = frozenset({"caption_and_repeated_rule_groups", "caption_and_repeated_column_groups",
                      "caption_and_triangular_pairs"})
_SHARED = "caption_and_shared_heading"
_SECTION = "caption_and_repeated_section_rows"
_CONTEXT = _GROUPED | {_SHARED, _SECTION}
_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ufffe\uffff]")
_PAGE_WARNINGS = {
    "native": "文字层解析异常",
    "content": "没有提取到文字，请检查原页或尝试 OCR",
    "table_detection": "表格结构不可靠",
    "table_region": "请对照原页确认表头、行名和单位",
    "ocr_fragment": "有一组 OCR 读数只覆盖原表的一部分，请回到原页核对",
    "ocr_check_split": "表格可能跨过页面中线，半页复查可能漏列。已单独列出，请按整页复查",
    "ocr_check_parallel": "另一半页面也有多行数字对齐，请看整页确认是一张跨栏表还是两张并排的表",
    "ocr": "OCR 未完成",
    "ocr_layout": "OCR 在页边返回了零宽空格，原始记录已保留，请检查版面",
    "ocr_check_layout": "复查 OCR 在页边返回了零宽空格，原始记录已保留，请检查版面",
    "ocr_focus": "未能判断图片区域，请回查原页",
    "ocr_table": "表题附近的图片未能识别出表格，请回查原页",
    "ocr_quality": "OCR 为空或含低置信度文字",
    "ocr_selection": "框选边缘有印迹，请核对是否切到了文字或表格线",
    "ocr_check_selection": "复查时发现选框边缘有印迹，请核对边缘行列",
    "ocr_gap": "首读列间或表格两侧有未归入单元格的印迹，请检查漏列和缺字",
    "ocr_reading": "首读有数值格无法辨认，请核对原图",
    "ocr_check_reading": "复查有数值格无法辨认，请核对原图",
    "ocr_header": "首读的表头、单位或起始行可能不完整",
    "ocr_check_header": "复查的表头、单位或起始行可能不完整",
    "ocr_rows": "首读有两行残缺的读数重叠，请核对行归属",
    "ocr_check_rows": "复查有两行残缺的读数重叠，请核对行归属",
    "ocr_tilt": "扫描页倾斜，首读无法确定数字属于哪一行，已保留原始文字，请核对原页",
    "ocr_check_tilt": "扫描页倾斜，复查无法确定数字属于哪一行，请核对原页",
    "ocr_check_gap": "复查列间或表格两侧有未归入单元格的印迹，请检查漏列和缺字",
    "ocr_row_gap": "首读可能漏行，请对照原图检查行间空隙",
    "ocr_check_row_gap": "复查可能漏行，请对照原图检查行间空隙",
    "ocr_check": "第二次 OCR 未完成，请回查原页",
    "ocr_comparison": "两次 OCR 有分歧、未对齐或置信度较低",
}

_LAYOUT_NOTES = {
    "jats_no_grid": "全文 XML 未提供可读取的行列结构",
    "jats_rowspan_overflow": "单元格跨行超出表格末尾，已跳过整张表",
    "isolated_table_band": "仅识别出一行，可能只有表头，无法确认数据行",
    "insufficient_repeated_column_structure": "缺少可重复的分列结构，可能是正文",
    "columns_lack_stable_alignment_anchors": "各行缺少稳定对齐的列，可能是正文",
    "insufficient_ruled_table_evidence": "线框内缺少重复的行列，可能是图例或坐标轴",
    "missing_distinct_header_or_caption_anchor": "文字排齐但缺少可靠的表头或表题，可能是正文",
    "candidate_crosses_two_column_gutter": "候选范围跨过双栏间隔，可能是两栏正文",
    "columns_lack_repeated_text_anchors": "各行文字位置不稳定，无法确认列数",
    "text_grid_boundary_splits_original_words": "列边界切开了原文中的词",
    "ambiguous_text_grid_column_segmentation": "相邻列的数字可能混在一起",
    "candidate_reaches_page_boundary_without_structural_end": "候选范围到达页边，可能缺行",
    "fewer_than_three_repeated_data_rows": "可对齐的数据行不足三行",
}


def _selection_description(report: dict) -> str:
    if not (area := report.get("selection")):
        return ""
    edges = "、".join(f"{v:g}%" for v in area["bbox"])
    sides = {"left": "左", "top": "上", "right": "右", "bottom": "下"}
    cuts = "、".join(v for k, v in sides.items() if k in area.get("possible_cuts", ()))
    warning = f"选框的{cuts}边有印迹，可能截断了内容。请扩大选区核对。" if cuts else ""
    return (f"仅识别第 {area['page']} 页框选区域。左、上、右、下边界距页面左上角分别为 {edges}。"
            + (warning or "请对照原页核对表题、单位和边缘行列。"))


def _check_description(report: dict) -> str:
    options = report.get("options", {})
    dpi, layout = options.get("ocr_check_dpi"), options.get("ocr_check_layout")
    parts = []
    if dpi:
        parts.append(f"首次 {options.get('dpi', '')} DPI，复查 {dpi} DPI。")
    if layout:
        modes = {"auto": "自动分栏", "column": "单栏"}
        parts.append(f"首次按{modes[options.get('ocr_layout', 'auto')]}识别，复查按{modes[layout]}识别。")
    if options.get("ocr_check_deskew"):
        parts.append("仅尝试转正复查副本，显示位置按原图标注。")
    if side := options.get("ocr_check_side"):
        half = "左" if side == "left" else "右"
        parts.append(f"复查只读{half}半页，请核对原表是否跨栏。")
    return "".join(parts)


def comparison_outcome(report: dict) -> str:
    """Describe actual coverage separately from the requested OCR settings."""
    pages = report.get("pages", ())
    checks = [page["ocr_check"] for page in pages if page.get("ocr_check")]
    if not checks:
        return "未完成两次 OCR 对照" if _check_description(report) else ""
    compared, different, first, second = (
        sum(check.get(key, 0) for check in checks)
        for key in ("compared_cells", "different_cells", "unmatched_cells", "unmatched_check_cells")
    )
    if compared:
        label = f"OCR 对照 {compared} 格，其中 {different} 格读数不同"
    elif first and not second:
        label = "复查未能拆出表格，已保留首读"
    elif second and not first:
        label = "仅复查找到 OCR 表格，请核对原图"
    else:
        label = "两次 OCR 没有可对照的格子"
    if first or second:
        label += f"。首读 {first} 格、复查 {second} 格未对齐"
    if len(checks) < len(pages):
        label += f"。共 {len(pages)} 页，仅 {len(checks)} 页返回两次 OCR 结果"
    return label


def _tilted_layout(table: dict) -> bool:
    return ("layout_rotation_degrees_ccw" in table
            or "layout_rotation_degrees_ccw" in table.get("rule_evidence", {}))


def _held_table_note(table: dict, default: str) -> str:
    reason = table.get("failure_reason")
    at = table.get("overflow")
    if (reason == "jats_rowspan_overflow" and isinstance(at, list) and len(at) == 4
            and all(type(value) is int and value > 0 for value in at)):
        row, cell, span, rows = at
        if row <= rows < row + span - 1:
            return f"跨行超出，跳过整表。XML共{rows}行，第{row}行第{cell}格跨{span}行"
    return _LAYOUT_NOTES.get(reason, default) + "，请查看原文"


def _page_overview(report: dict) -> Iterator[tuple[str, str, bool]]:
    """Summarize only attempted pages. Don't copy raw exception details or local paths."""
    if "jats" in report:
        for table in report["tables"]:
            label = table.get("source_label") or "未标表号"
            name = f"{label} · {table['id']}"
            if not table["cells"]:
                yield name, _held_table_note(table, _LAYOUT_NOTES["jats_no_grid"]) + "。", True
                continue
            grid = table["grid"]
            missing = sum(row.count(None) for row in grid)
            unknown = sum("check_jats_content" in c.get("review_flags", ()) for c in table["cells"])
            note = f"{len(grid)} 行 × {len(grid[0])} 列，合并后 {len(table['cells'])} 格。"
            if missing or unknown:
                note += f"缺少 {missing} 格，{unknown} 格含未展开内容。"
            yield name, note, bool(missing or unknown)
        return
    counts = Counter(t["page"] for t in report["tables"] if t.get("cells"))
    withheld = Counter(t["page"] for t in report["tables"] if not t.get("cells"))
    warnings: dict[int, list[str]] = defaultdict(list)
    possible_contents, tilted = set(), set()
    for table in report["tables"]:
        if _tilted_layout(table):
            tilted.add(table["page"])
        if any("check_ocr_page_number" in cell.get("review_flags", ()) for cell in table.get("cells", ())):
            possible_contents.add(table["page"])
        if table.get("status") == "untrusted":
            note = _LAYOUT_NOTES.get(table.get("failure_reason"), _PAGE_WARNINGS["table_detection"])
            if note not in warnings[table["page"]]:
                warnings[table["page"]].append(note)
    layout_pages = set(warnings)
    for error in report.get("errors", ()):
        for item in error.get("errors", [error]):
            if item.get("layer") == "table_detection" and error["page"] in layout_pages:
                continue
            warning = _PAGE_WARNINGS.get(item.get("layer"), "部分内容未能解析")
            if item.get("missing_languages"):
                warning += "，请检查语言包 " + "、".join(item["missing_languages"])
            if warning not in warnings[error["page"]]:
                warnings[error["page"]].append(warning)
    for page in report.get("pages", ()):
        number = page["page"]
        outcome = f"有单元格可复核的表格候选 {counts[number]} 个" if counts[number] else ""
        if regions := page.get("table_regions"):
            names = "、".join(r["label"] for r in regions)
            outcome = (outcome + "。" if outcome else "") + f"已定位但未拆格的原表区域 {names}"
        check = page.get("ocr_check")
        if check and check["unmatched_check_cells"] and not check["compared_cells"] and not check["unmatched_cells"]:
            outcome = (outcome + "。第二次 OCR 另有" if outcome else "仅第二次 OCR 找到") + "表格候选，请查看“复查未对齐”"
        if withheld[number]:
            outcome = (outcome or "未找到可靠的表格") + f"。有 {withheld[number]} 处版面未提取单元格"
        if not outcome:
            outcome = "未定位到表格，请回查原页"
        issues = warnings[number]
        if (page.get("native") or {}).get("form_exclusions"):
            issues.append("已排除嵌入图形裁切范围外的内容，请按原图核对数字和边界")
        if number in tilted:
            issues.append("OCR 已按倾斜角度分行，请沿原图核对行列对应关系")
        extra = (check or {}).get("unmatched_positions", ())
        if number in possible_contents or any("check_ocr_page_number" in x.get("review_flags", ()) for x in extra):
            issues.append("疑似目录，请先核对右侧数字是否为页码")
        if not issues and page.get("status") == "partial":
            issues.append("部分内容未能解析")
        if page.get("ocr_focus"):
            outcome += "。首次自动 OCR 范围仅限表题和附近的图片"
        if check:
            if report.get("options", {}).get("ocr_check_layout") or report.get("options", {}).get("ocr_check_side"):
                outcome += "。" + _check_description(report).rstrip("。")
            if turn := check.get("deskew"):
                if turn["status"] == "applied":
                    direction = "逆时针" if turn["degrees_ccw"] > 0 else "顺时针"
                    outcome += f"。复查副本已{direction}转正 {abs(turn['degrees_ccw']):g}°，请核对原图"
                else:
                    reason = {"pixel_limit": "转正后可能超出像素上限",
                              "mixed_layout": "表题与扫描区域方向可能不同"}.get(turn["status"], "未检测到稳定倾角")
                    outcome += f"。{reason}，复查副本未旋转"
            if (check.get("region") and not page.get("ocr_focus") and not check["region"].get("side")
                    and not report.get("selection")):
                outcome += "。第二次只识别了表框附近的区域"
            if check["unmatched_cells"] and not check["compared_cells"] and not check["unmatched_check_cells"]:
                outcome += "。复查未能拆出表格，首读内容请对照整张原表核对"
            outcome += (f"。已对照 {check['compared_cells']} 格，其中 {check['different_cells']} 格读数不同。"
                        f"首次有 {check['unmatched_cells']} 格、第二次有 {check['unmatched_check_cells']} 格未对齐")
        elif _check_description(report) and not page.get("ocr"):
            outcome += "。本页没有首次 OCR 结果，未进行对照"
        yield f"第 {number} 页", "。".join([outcome, *issues]), bool(issues)


_VALUE_WARNINGS = {"check_xml_difference", "check_xml_notation",
                   "check_jats_superscript", "check_jats_reference", "check_jats_gap", "check_jats_content",
                   "check_jats_formula", "check_jats_tex",
                   "check_pdf_superscript", "check_pdf_subscript", "check_pdf_header_extension", "check_pdf_header_gap",
                   "check_pdf_parenthesis", "check_decimal_separator",
                   "check_pdf_glyph", "check_label_digits", "check_digit_shape", "check_triangle",
                   "check_reading_tail", "check_row_gap",
                   "check_pdf_label_gap", "check_pdf_overprint", "check_pdf_frame_coverage", "check_pdf_table_tail",
                   "check_pdf_below_frame", "check_pdf_open_side", "check_pdf_uncertain_heading", "check_ocr_page_number",
                   "check_pdf_rule_shift", "check_pdf_rule_alignment",
                   "check_sign", "check_unit_case", "check_unit_shape", "check_unit_noise", "check_unit_disagreement",
                   "check_pdf_unit_brackets",
                   "check_empty_unit", "check_column_split",
                   "check_header_brackets", "check_unassigned_ink", "check_left_edge", "check_right_edge",
                   "check_missing_unit", "check_leading_ink", "check_unit_marker", "check_sign_shape",
                   "check_bound_bar", "check_bound_symbol", "check_pair_pattern", "check_exponent",
                   "check_caption_boundary", "check_row_join", "check_numeric_reading", "check_row_origin",
                   "check_number_format", "check_number_pair", "check_mixed_separator", "check_split_decimal",
                    "check_decimal_places", "check_row_boundary", "check_table_fragment", "check_header_alignment",
                    "check_note_column", "check_adjacent_prose", "check_selected_area"}


def _display_flags(cell, *, unpaired_text=None):
    """Keep both passes' unaligned, weak numbers visible without changing the OCR record."""
    flags = cell.get("review_flags", ())
    if unpaired_text is None and "check_ocr_alignment" not in flags:
        return flags
    text = cell.get("raw_text") if unpaired_text is None else unpaired_text
    score = cell.get("minimum_word_confidence")
    if (cell["row"] and cell["column"] and score is not None and 0 <= score < WEAK_NUMBER_CONFIDENCE
            and text and is_numeric_cell(text)):
        return (*flags, "weak_unpaired_number")
    return flags


def _review_order(row, col, flags, second_flags=(), *, paired_table=False) -> int:
    """Order warnings for inspection only. No reading is cleared by its rank."""
    if (_VALUE_WARNINGS.intersection(flags) or _VALUE_WARNINGS.intersection(second_flags)
            or ("check_ocr_difference" in flags and row and col)):
        return 0
    if row and col:
        # An isolated alignment gap and a whole table missing from the
        # second pass need different attention. Keep both in the full list.
        if "weak_unpaired_number" in flags or ("check_ocr_warning" in flags and second_flags):
            return 1
        if "check_ocr_alignment" in flags and (paired_table or "low_confidence" in flags
                                               or "check_column_confidence" in flags):
            return 1
    if flags and set(flags) <= {"check_wrapped_cell", "check_wrapped_label"}:
        return 3
    return 2


def _reading_notes(flags, second_flags=()) -> list[str]:
    def visible(items):
        for item in items:
            if item == "check_ocr_warning" or (item == "check_number_pair" and "check_lower_bar" in items):
                continue
            yield item

    notes = [_FLAGS.get(flag, flag) for flag in visible(flags)]
    notes.extend("复查提示，" + _FLAGS.get(flag, flag) for flag in visible(second_flags) if flag not in flags)
    return notes


_FOCUS_PREFIX = "重点 · "


def _ranked_notes(row, col, flags, second_flags=(), *, paired_table=False) -> tuple[list[str], int]:
    notes = _reading_notes(flags, second_flags)
    order = _review_order(row, col, flags, second_flags, paired_table=paired_table)
    if notes and order < 2:
        notes[0] = _FOCUS_PREFIX + notes[0]
    return notes, order


def _cell_context(table: dict, cell: dict, labels: dict) -> tuple:
    """Resolve merged labels from this grid only, without inferring any missing values."""
    layout = table["layout_evidence"]
    r, c = cell["row"], cell["column"]
    section = cell.get("section_label_cell")
    if (layout == _SECTION and not section) or (layout != _SECTION and r < 2):
        return ()
    grid = table["grid"]
    grouped = layout in _GROUPED
    if c < (2 if grouped else 1):
        return ()

    def join(ids):
        values = []
        for ident in dict.fromkeys(ids):
            text = labels.get(ident)
            if text is None:
                return "请回查原页"
            if len(text) > 32_767 or _CONTROL.search(text):
                return "完整内容见 document.json"
            values.append(" ".join(text.split()) or "（空白）")
        value = " / ".join(values)
        return "完整内容见 document.json" if len(value) > 32_767 else value

    left = [section, grid[r][0]] if section else grid[r][:2 if grouped else 1]
    top = [grid[0][c]] if section else [grid[0][c], grid[1][c]]
    return join(left), join(top)


def _article_context(table):
    return ((table.get("caption") or {}).get("raw_text", ""),
            "\n".join(note["raw_text"] for note in table.get("notes", ())))


def _review_rows(report: dict) -> Iterator[tuple]:
    readings = {p["page"]: p.get("ocr") or {} for p in report.get("pages", ())}
    comparison = _check_description(report)
    for table in report["tables"]:
        method = table["method"]
        layer = "OCR" if method.startswith("ocr_") else "HTML" if method.startswith("html_") else "PDF 文字层"
        key = (table["page"], table["id"])
        xml = "jats" in report
        if xml:
            layer = "JATS XML"
            key = (table.get("source_label") or "未标表号", table["id"])
        if table["status"] == "untrusted":
            note = _held_table_note(table, "表格结构不可靠")
            location = ", ".join(f"{v:.2f}" for v in table.get("bbox") or ())
            yield ("回查版面", *key, None, None, None, note, None, None, layer,
                   None, None, location)
            continue
        contextual = table.get("layout_evidence") in _CONTEXT
        labels = {c["id"]: c.get("review_text", c["raw_text"]) for c in table["cells"]} if contextual else {}
        paired = layer == "OCR" and any(c.get("check_reading") for c in table["cells"])
        for cell in table["cells"]:
            text = cell.get("review_text", cell["raw_text"])
            flags = _display_flags(cell)
            second = cell.get("check_reading", {}).get("review_flags", ())
            warnings, _ = _ranked_notes(cell["row"], cell["column"], flags, second, paired_table=paired)
            if cell is table["cells"][0] and _tilted_layout(table):
                warnings.append("已按倾斜角度分行，原图坐标不变。请核对行列对应关系")
            if section := labels.get(cell.get("section_label_cell")):
                warnings.append(f"所在组「{section}」")
            if not text.strip():
                warnings.append("原表空白格，不能按零处理" if xml else "空白格，请核对原页")
            if len(text) > 32_767 or _CONTROL.search(text):
                text = "完整内容见 document.json"
                warnings.append("原始文本超出 Excel 的显示限制")
            bbox = cell.get("bbox")
            if layer == "OCR":
                bbox = page_box(bbox, readings.get(table["page"], {}))
            location = ", ".join(f"{n:.2f}" for n in bbox) if bbox else ""
            if xml:
                location = cell.get("section", "")
            tokens = " | ".join(w["raw_text"] for w in cell.get("word_records", ()))
            if "check_caption_boundary" in cell.get("review_flags", ()):
                tokens += " | [表头上方] " + " ".join(w["raw_text"] for w in table["preceding_words"])
            if "check_header_overlap" in cell.get("review_flags", ()):
                for item in table["rule_evidence"]["unassigned_header"]:
                    if cell["column"] in item["columns"]:
                        tokens += " | [跨列未分配] " + item["word"]["raw_text"]
            if len(tokens) > 32_767 or _CONTROL.search(tokens):
                tokens = "完整片段见 document.json"
                warnings.append("识别片段超出 Excel 的显示限制")
            extra = ()
            if xml:
                tokens = cell["raw_text"]
            if comparison:
                check = cell.get("check_reading", {}).get("raw_text", "")
                if len(check) > 32_767 or _CONTROL.search(check):
                    check = "完整内容见 document.json"
                    warnings.append("第二次识别值超出 Excel 的显示限制")
                extra = (check,)
            if contextual:
                extra += _cell_context(table, cell, labels)
            yield ("优先核对" if warnings else "逐格复核", *key, cell["row"] + 1, cell["column"] + 1,
                   text, "、".join(warnings), None, cell.get("kind" if xml else "minimum_word_confidence"), layer,
                   cell.get("rowspan"), cell.get("colspan"), location, cell["id"], tokens, *extra)
        for r, row in enumerate(table["grid"], 1):
            for c, value in enumerate(row, 1):
                if value is None:
                    yield ("优先核对", *key, r, c, None, "未定位到单元格，不能按零处理", None, None, layer)


def _check_context(matrix: list[list[str | None]], row: int, col: int) -> tuple[str | None, str | None]:
    """Position references only. A partial match must never borrow primary labels."""
    if not row or not col:
        return None, None

    def label(value):
        if value is None:
            return "请回查原页"
        # A long first cell could otherwise be repeated in every exported row.
        if len(value) > 256 or _CONTROL.search(value):
            return "完整内容见 document.json"
        return value if value.strip() else "（空白）"

    return label(matrix[row][0]), label(matrix[0][col] if col < len(matrix[0]) else None)


def _unmatched_rows(report: dict) -> Iterator[tuple]:
    """Second-pass coordinates stay separate from primary table identifiers."""
    for page in report.get("pages", ()):
        check = page.get("ocr_check") or {}
        for item in check.get("unmatched_positions", ()):
            index, row, col = item["matrix"], item["row"], item["column"]
            matrix = check["raw_matrices"][index]
            text = matrix[row][col]
            flags = _display_flags(item, unpaired_text=text)
            notes = _reading_notes(flags)
            if len(text) > 32_767 or _CONTROL.search(text):
                text = "完整内容见 document.json"
                notes.append("原始文本超出 Excel 的显示限制")
            location = ", ".join(f"{v:.2f}" for v in page_box(item["bbox"], check))
            prefix = _FOCUS_PREFIX if _review_order(row, col, flags) < 2 else ""
            yield (page["page"], index + 1, row + 1, col + 1, text, location, item["minimum_word_confidence"],
                   prefix + "。".join(["与首次 OCR 未对齐，请回查原图", *notes]), None,
                   *_check_context(matrix, row, col))


def review_workbook(report: dict) -> BytesIO:
    """Keep signed values, leading zeroes and imported formula-like text literal."""
    from openpyxl import Workbook
    from openpyxl.cell import WriteOnlyCell
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter

    book = Workbook(write_only=True)
    sheet = book.create_sheet("逐格复核")
    sheet.freeze_panes = "F2"
    sheet.sheet_view.showGridLines = False
    comparison = _check_description(report)
    headers = _HEADERS + ("第二次 OCR（仅供对照）",) if comparison else _HEADERS
    widths = _WIDTHS + (30,) if comparison else _WIDTHS
    xml = "jats" in report
    if xml:
        headers = ("复核顺序", "原表编号", "表格编号", "行", "列", "原文与标注", "核对提示", "人工备注",
                   "单元格类型", "来源", "跨行", "跨列", "XML 分区", "单元格编号", "平面文字（勿作读数）")
        widths = (14, 20, 18, 8, 8, 38, 38, 30, 15, 14, 8, 8, 17, 29, 36)
    context = any(t.get("layout_evidence") in _CONTEXT and t.get("cells") for t in report["tables"])
    if context:
        headers += ("组名与行名（位置参照）", "上层表头与列名（位置参照）")
        widths += (32, 36)
    printed = {} if xml else {(t["page"], t["id"]): t["source_label"] for t in report["tables"]
                              if t.get("source_label") and t.get("label_bbox")}
    if printed:
        headers += ("原表号线索",)
        widths += (22,)
    paired_source = report.get("xml_comparison")
    checks = {}
    if paired_source:
        checks = {c["id"]: c["xml_check"] for t in report["tables"] for c in t["cells"] if "xml_check" in c}
        headers += ("PDF 与 XML", "同格 XML 原文与标注")
        widths += (20, 36)
    for i, width in enumerate(widths, 1):
        sheet.column_dimensions[get_column_letter(i)].width = width
    head = PatternFill("solid", fgColor="153D55")
    ink = Font(bold=True, color="FFFFFF")
    amber = PatternFill("solid", fgColor="FFE5AA")
    light = PatternFill("solid", fgColor="EDF5F9")
    align = Alignment(wrap_text=True, vertical="center")

    def append(target, values, *, heading=False, priority=False, stripe=False):
        cells = []
        for i, value in enumerate(values):
            if isinstance(value, str) and (len(value) > 32_767 or _CONTROL.search(value)):
                value = "完整内容见 document.json"
            cell = WriteOnlyCell(target, value=value)
            if isinstance(value, str):
                cell.data_type = "s"
            cell.alignment = align
            if heading:
                cell.font, cell.fill = ink, head
            elif priority and (target is not sheet or i in {0, 5, 6} or (comparison and i == 15)):
                cell.fill = amber
            elif stripe:
                cell.fill = light
            cells.append(cell)
        target.append(cells)

    append(sheet, headers, heading=True)
    last, flagged, focused, layout = 1, 0, 0, 0
    for last, row in enumerate(_review_rows(report), 2):
        priority = row[0] == "优先核对"
        flagged += priority
        focused += priority and row[6].startswith(_FOCUS_PREFIX)
        layout += row[0] == "回查版面"
        if printed:
            size = len(headers) - (2 if paired_source else 0)
            row += (None,) * (size - len(row) - 1) + (printed.get(row[1:3]),)
        if paired_source:
            item = checks.get(row[13]) if len(row) > 13 else None
            row += (None,) * (len(headers) - len(row) - 2)
            row += (CELL_STATUS[item["status"]], item["text"]) if item else ("未对照", None)
        append(sheet, row, priority=priority or row[0] == "回查版面", stripe=last % 2 == 0)
    sheet.auto_filter.ref = f"A1:{get_column_letter(len(headers))}{last}"
    references = (paired_source or {}).get("region_references", ())
    if references:
        reference = book.create_sheet("同号 XML 参考")
        reference.freeze_panes = "D2"
        for i, width in enumerate((20, 14, 18, 18, 19, 12, 12, 10, 10, 40, 50, 26), 1):
            reference.column_dimensions[get_column_letter(i)].width = width
        append(reference, ("来源与状态", "PDF 提示页", "原图表号", "XML 表号", "XML 表格标识",
                           "XML 行", "XML 列", "跨行", "跨列", "XML 文字与标注", "核对提示", "XML 单元格编号"),
               heading=True)
        count = 0
        for ref in references:
            for item in ref["cells"]:
                count += 1
                append(reference, ("仅 XML · 未配对", ref["page"], ref["label"], ref["source_label"], ref["source_id"],
                                   item["row"] + 1, item["column"] + 1, item["rowspan"], item["colspan"],
                                   item["text"], "。".join(_reading_notes(item["flags"])), item["id"]),
                       stripe=count % 2 == 0)
        reference.auto_filter.ref = f"A1:L{count + 1}"
    if xml:
        catalog = book.create_sheet("原表目录")
        catalog.freeze_panes = "C2"
        for i, width in enumerate((18, 20, 24, 55, 68, 24), 1):
            catalog.column_dimensions[get_column_letter(i)].width = width
        append(catalog, ("表格编号", "原表编号", "原文标识", "表题", "表注", "核对方式"), heading=True)
        for i, table in enumerate(report["tables"]):
            append(catalog, (table["id"], table.get("source_label"), table.get("source_id"),
                             *_article_context(table), "逐格复核" if table["cells"] else "请回查原文"),
                   priority=not table["cells"], stripe=i % 2 == 0)
        catalog.auto_filter.ref = f"A1:F{len(report['tables']) + 1}"
    info = book.create_sheet("来源与说明")
    info.freeze_panes = "A2"
    info.column_dimensions["A"].width = 21
    info.column_dimensions["B"].width = 86
    append(info, ("项目", "说明"), heading=True)
    attention = []
    if selected := _selection_description(report):
        attention.append(selected)
    with_cells = sum(bool(t.get("cells")) for t in report["tables"])
    areas = sum(len(p.get("table_regions", ())) for p in report.get("pages", ()))
    unaligned = sum(len((page.get("ocr_check") or {}).get("unmatched_positions", ()))
                    for page in report.get("pages", ()))
    if unaligned:
        attention.append(f"第二次 OCR 有 {unaligned} 格与首次未对齐，请查看“复查未对齐”工作表。")
    if areas:
        attention.append(f"已定位 {areas} 处未拆格原表。请按下方页码和表号查看原图。")
    elif not with_cells and not unaligned:
        attention.append("未定位到表格或可列出的单元格，不代表原文没有表格。")
    if report["status"] == "partial":
        attention.append("部分表格解析不完整，请按“原表目录”回查原文。" if xml
                         else "部分页面解析不完整，请按下方页码回查原文。")
    if attention:
        book.active = info
        append(info, ("请先检查", "".join(attention)), priority=True)
    if paired_source:
        append(info, ("本地全文 XML", comparison_text(paired_source)))
        append(info, ("XML 文件 SHA-256", paired_source["sha256"]))
        append(info, ("本地对照 DOI", paired_source["doi"]))
        append(info, ("对照范围", "仅核对 PDF 首页题名和 DOI。按选定页内唯一表号、相同行列与合并格对应。"
                      "不对照 OCR。连续空白合为一格，文字相同仍须核对含义和单位。"))
        for note in paired_source["opening_notes"]:
            append(info, ("首页核对", note), priority=True)
        if references:
            append(info, ("同号 XML 参考", "仅列 XML 读数。PDF 只提供表号和所在页，未逐格配对。请核对表题和单位。"),
                   priority=True)
            for ref in references:
                append(info, (f"第 {ref['page']} 页 · {ref['label']}", ref["caption"]))
                if ref["footnotes"]:
                    append(info, ("同号 XML 表注", ref["footnotes"]))
        for item in paired_source["skipped"]:
            append(info, ("未对照原因", skipped_text(item)), priority=True)
    pages = len(report.get("pages", ()))
    for row in (
        ("使用方法", "先筛选 G 列以“重点”开头的提示，再看首列的“优先核对”和“回查版面”。其他格子仍需复核。"),
        ("复核状态", "全部待人工核对。填写备注不会批准证据，也不会改变原始记录。"),
        ("待优先核对的行数", flagged),
        ("其中有重点提示的行数", focused),
        ("待回查版面的行数", layout),
        ("有单元格可复核的表格候选数", with_cells),
        ("未提取单元格的候选数", len(report["tables"]) - with_cells),
        ("本次处理页数", f"{pages} / {report.get('total_pages', pages)}（已处理 / 原文总页数）"),
        ("解析状态", report["status"]),
        ("来源文件 SHA-256", report["source"]["sha256"]),
        ("行列编号", "从 1 开始。合并单元格只列左上角。HTML 的页码 1 代表整个文件。"),
        ("位置", "左、上、右、下。PDF 文字层用点，OCR 用渲染图像的像素，原点均在左上角。"),
        ("数值检查", "提示只说明需要核对。请检查小数点、符号、单位、列归属和漏读，不能直接用作结论。"),
        ("OCR 原始片段", "竖线分隔原始识别词。紧邻的小数片段按位置拼接显示，须回查原图。"),
        ("完整记录", "同一目录的 document.json 保留原始内容、识别位置和异常信息。"),
    ):
        if not xml or row[0] not in {"本次处理页数", "行列编号", "位置", "OCR 原始片段"}:
            append(info, row)
    if xml:
        append(info, ("行列编号", "从 1 开始。合并格只列左上角。请用表格编号到“原表目录”查找表题和表注。"))
        append(info, ("标注", "F 列区分上标、下标和引用。O 列仅供核对字符，可能合并脚注与数字。"))
        append(info, ("来源", "按本地 JATS 全文中的顺序列出，不推算 PDF 页码。下列书目信息尚未核验。"))
        for key, value in report["jats"].items():
            if value:
                append(info, ("题名" if key == "title" else key.upper(), value))
    if comparison:
        append(info, ("两次 OCR", comparison_outcome(report) + "。" + comparison + "P 列仅显示位置对齐的第二次读数。"
                      "没有自动改值，两次一致也须回查原图。"))
    if context:
        append(info, ("位置参照", "两列位置参照仅为分组表和双层表头的数据格列出同一张表中对应的行列标签。"
                      "“（空白）”表示对应格未读到文字。请回看原页确认分组、列名和单位。"))
    if printed:
        append(info, ("原表号线索", "表格编号按本次提取生成。原表号从相邻表题和表框定位，请在 PDF 中确认。"))
    if unaligned:
        append(info, ("复查未对齐", "该表按第二次识别的位置独立编号，不计入首次结果，不用于补值。"
                      "H 列也可筛选“重点”。J、K 列只显示第二次识别中同一行的首格和同一列的首格，请对照原页确认含义。"))
        extra = book.create_sheet("复查未对齐")
        extra.freeze_panes = "E2"
        extra.sheet_view.showGridLines = False
        for i, width in enumerate((10, 14, 8, 8, 36, 40, 16, 46, 28, 24, 24), 1):
            extra.column_dimensions[get_column_letter(i)].width = width
        append(extra, ("页码", "复查表序号", "行", "列", "第二次 OCR（仅供对照）", "复查位置（像素）",
                       "最低词置信度", "核对提示", "人工备注", "复查本行首格", "复查首行同列"), heading=True)
        for row in _unmatched_rows(report):
            append(extra, row, priority=True)
        extra.auto_filter.ref = f"A1:K{unaligned + 1}"
    if xml:
        append(info, ("原表与表格编号", "全文 XML 中的表格结构"), heading=True)
    else:
        append(info, ("处理过的页码", "未列出的页码没有参与本次解析。表格候选可能包括同一张表的文字层和 OCR 结果。"), heading=True)
    for i, (page, outcome, caution) in enumerate(_page_overview(report)):
        append(info, (page, outcome), priority=caution, stripe=i % 2 == 0)
    buffer = BytesIO()
    try:
        book.save(buffer)
    finally:
        book.close()
    buffer.seek(0)
    return buffer
