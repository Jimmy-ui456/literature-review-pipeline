"""One offline starting page. No paper text, reviewer notes, local paths or external resources."""
from __future__ import annotations

from html import escape
from pathlib import Path
import re

from .outputs import _atomic_write_text
from .review_queue import _CHECKS, _SOURCE_GROUPS, _STEPS, SnapshotRanges


_STYLES = """
*{box-sizing:border-box}
body{margin:0;background:#f3f5f4;color:#18302f;font:16px/1.65 system-ui,"Microsoft YaHei",sans-serif}
main{max-width:1100px;margin:auto;padding:36px 4%}
header,section,aside{background:white;border:1px solid #d9e3df;border-radius:16px;padding:24px;margin:0 0 18px}
header{background:#103d3b;color:white;border:0;padding:28px}
h1,h2,h3,p,ul{margin:0 0 12px}h1{font-size:clamp(24px,4vw,34px);overflow-wrap:anywhere;text-wrap:balance}
h2{font-size:20px}h3{font-size:16px}p:last-child,ul:last-child{margin-bottom:0}
a{color:#006d62;text-underline-offset:4px;text-decoration-thickness:1px}
a:hover,a:focus-visible{background:#e1f6ed}small,footer{font-size:14px;color:#47615e}
header small{color:#b3e3d7}header p{margin-top:18px;color:#e3f8f4}
.metrics{display:grid;grid-template-columns:repeat(4,1fr);margin:20px 0 0;gap:14px}
.metrics div{border-top:1px solid #55847e;padding-top:10px;color:#c6e6de}
.metrics b{display:block;font-size:30px;line-height:1.35;color:#fff}
aside{background:#fffaee;color:#6c4003;border-color:#e3cb93}
.sources{margin:14px 0;display:grid;gap:6px;grid-template-columns:repeat(auto-fit,minmax(min(230px,100%),1fr))}
.sources li{padding:10px 14px;background:#fff;border:1px solid #e3cb93;border-radius:10px;color:#18302f}
.sources small{font-variant-numeric:tabular-nums}
.terms{width:100%;border-collapse:collapse;font-variant-numeric:tabular-nums;margin:10px 0}
.terms th,.terms td{text-align:right;border-bottom:1px solid #d9e3df;padding:8px 6px}
.terms th:first-child{text-align:left;overflow-wrap:anywhere;width:46%}
.terms tbody th{font-weight:500}.terms tbody td:nth-child(3){color:#006d62;font-weight:700}
.terms th small{display:block}.terms small.problem{color:#903505;font-weight:700}
.terms tr:hover{background:#f3f8f7}
.terms th[scope=col] .short{display:none}aside{overflow-wrap:anywhere}
.cols{display:grid;grid-template-columns:1.25fr 1fr;gap:18px}
.cols section{min-width:0}ul{list-style:none;padding:0}
li{padding:12px 0;border-top:1px solid #e6ece9}li b{float:right;font-variant-numeric:tabular-nums}
li small{display:block}nav{display:flex;gap:8px 18px;flex-wrap:wrap;margin-top:12px}
details{border-top:1px solid #d9e3df;padding-top:12px;margin-top:16px}
summary{cursor:pointer;font-weight:600}summary:focus-visible,a:focus-visible{outline:2px solid #147e74}
@media(max-width:720px){.metrics{grid-template-columns:repeat(2,1fr)}.cols{display:block}
.terms{font-size:14px;table-layout:fixed}.terms th,.terms td{padding:7px 2px;overflow-wrap:anywhere}
.terms th:first-child{width:35%}
main{padding:16px 3%}header,section,aside{padding:18px}}
@media(max-width:480px){.terms th:first-child{width:43%}.terms td{font-size:13px}
.terms th[scope=col] .short{display:inline}.terms th[scope=col] .full{display:none}}
@media print{body{background:white}header,header small,header p,.metrics div,.metrics b{color:#10201f}
header{border:1px solid #ccc}section,aside,li{break-inside:avoid}main{padding:0}}
"""


def _source_totals(files: list[dict]) -> str:
    formats = {"endnote_xml": "EndNote XML", "endnote_tagged": "EndNote ENW",
               "ris": "RIS", "bibtex": "BibTeX", "pubmed_nbib": "PubMed NBIB"}
    cards = []
    for part in files[:6]:
        name = formats.get(part["format"], "书目")
        cards.append(f'<li><strong>第 {part["index"]:,} 份 · {name}</strong>'
                     f'<small>独有 {part["exclusive"]:,} 篇 · 重叠 {part["shared"]:,} 篇</small>'
                     f'<small>筛选保留 {part["retained"]:,} 篇 · 未导入 {part["skipped"]:,} 条</small></li>')
    note = '这里只列出前 6 份，全部文件见下方明细。' if len(files) > 6 else ''
    return '<ul class="sources" aria-label="各文件去重结果">' + "".join(cards) + "</ul>" + note


def _coverage(manifest: dict) -> str:
    lines = []
    info = manifest.get("input", {})
    if affected := manifest.get("batch_notice_records"):
        lines.append(f'<p><strong>同批通知指向 {affected:,} 条记录的编号，请暂停引用。</strong>'
                     '在<a href="review_queue.csv">复核清单</a>的“版本提示”中查找“同批”，'
                     '对照通知和原文。还需核实通知内容及影响范围。</p>')
    if "id_only_separate" in manifest:
        count = manifest["id_only_separate"]
        lines.append('<p><strong>仅按 DOI 或 PMID 合并。</strong>'
                     + (f'编号缺失或格式异常，单独保留 {count:,} 条。重复条目可能使篇数偏高，请核对原始记录。'
                        if count else '同一编号的书目信息有冲突时仍会分开保留。') + '</p>')
    if info.get("format") in {"endnote_xml", "endnote_tagged", "ris", "bibtex", "pubmed_nbib", "library_batch"}:
        files = info.get("files", [])
        label = f"{len(files):,} 份书目中" if files else "文献库文件中"
        lines.append(f'<p>{label}有 {info["entries"]:,} 条，已导入 {info["imported"]:,} 条候选书目。'
                     '书目需重新核验，未读取附件和笔记。</p>')
        if files:
            lines.append(_source_totals(files))
            lines.append('<p><a href="library_records.csv">逐篇查看来源</a>　'
                         '<a href="library_sources.csv">查看各文件统计</a>　'
                         '文件按导入顺序编号。同一篇可能来自多个文件，各文件保留数不能相加。</p>')
            if duplicates := sum("duplicate_of" in part for part in files):
                lines.append(f'<p><strong>有 {duplicates:,} 份书目与之前的文件内容完全相同。</strong>'
                             '请核对是否选错了文件。</p>')
        elif info.get("merge_basis"):
            lines.append('<p><a href="library_records.csv">按原文件序号查看合并依据与去向</a></p>')
        if hints := info.get("keyword_hints"):
            if hints["groups"]:
                lines.append(f'<p><strong><a href="library_keyword_hints.csv">书目关键词补查发现 {hints["groups"]:,} 组线索</a></strong>　'
                             f'已补查 {hints["checked"]:,} 条有关键词的书目，其中 {hints["entries"]:,} 条仅在关键词栏命中。'
                             '这些线索未列入候选。请按文件序号和文件内序号回查原文，确认是否相关。</p>')
            elif hints["checked"]:
                lines.append(f'<p>已补查 {hints["checked"]:,} 条有书目关键词的记录，没有发现额外线索。</p>')
            else:
                lines.append('<p>已启用书目关键词补查，但导入的题录中没有可读取的关键词。请检查导出格式。</p>')
        basis = info.get("merge_basis", {})
        if checks := info.get("title_checks"):
            caution = (f'其中 {checks["different_ids"]:,} 组有不同的 DOI 或 PMID，请逐篇核对。'
                       if checks["different_ids"] else "")
            lines.append(f'<p><strong><a href="library_title_checks.csv">对照 {checks["sets"]:,} 组同题名线索</a></strong>　'
                         f'涉及 {checks["records"]:,} 条分开保留的记录。每行对应一条原始题录。'
                         f'{caution}实际去重结果请看“合并组”。</p>')
        if priority := info.get("priority_merges"):
            lines.append(f'<p><strong><a href="library_merge_checks.csv">优先核对 {priority:,} 组题录</a></strong>　'
                         '这些组有卷期页码等书目差异，或缺少编号且存在文件内重复或作者差异。请按合并组对照原始题录，'
                         '确认能否算作同一篇。表中每行对应一条原始记录。</p>')
        if basis.get("sparse") or basis.get("metadata"):
            lines.append(f'<p>按书目信息合并 {basis["metadata"]:,} 组，信息不足的有 {basis["sparse"]:,} 组。'
                         '请在<a href="review_queue.csv">复核清单</a>的“核验待查项”中筛选“核对合并”，'
                         '按“合并组”到<a href="library_records.csv">原始题录</a>核对作者和编号。'
                         '“缺号题录数”只统计同时缺少 DOI 和 PMID 的题录。</p>')
        if different := info.get("differing_records"):
            lines.append(f'<p><a href="library_field_changes.csv">核对 {different:,} 条合并记录的原始字段</a>　'
                         '有些写法不同，例如作者名顺序或刊名缩写。请对照原始题录后再引用。</p>')
        if checks := info.get("field_checks"):
            lines.append(f'<p><a href="library_field_checks.csv">核对题录内部的 {checks:,} 处字段冲突</a>。'
                         '这些条目仍保留在候选书目中，请按文件序号和文件内序号核对原始记录。</p>')
        if info["skipped"]:
            lines.append(f'<p><a href="library_import_issues.csv">查看跳过的 {info["skipped"]:,} 条及原因</a></p>')
    if separate := manifest.get("separate_publications"):
        lines.append(f'<p><strong>{separate:,} 条同题名记录缺少共同标识符，已分开保留。</strong>'
                     '请核对文献类型、刊名、卷期、页码或文章编号，确认是否为同一篇。</p>')
    if repeated := manifest.get("unnumbered_repetitions"):
        lines.append(f'<p><strong>同一文件中有难以区分的同题名记录，已单独保留 {repeated:,} 条缺少编号的记录。</strong>'
                     '请对照原书目核对 DOI 或 PMID，再决定是否合并。</p>')
    if manifest.get("input", {}).get("status") == "partial":
        lines.append("<p><strong>本次检索不完整。</strong> 先确认是预算用完、来源失败，还是有词尚未查询。</p>")
    if coverage := manifest.get("query_coverage"):
        from .query_coverage import _RECOVERY, _STATES
        states = set(coverage["by_status"])
        if states and states <= {"failed", "unknown", "unattempted"}:
            lines.append("<p><strong>没有可确认的关键词查询结果。</strong> 不能判断是否有相关文献。</p>")
        elif states == {"zero_hit"}:
            lines.append("<p><strong>本次关键词查询均返回零条。</strong> 请复查拼写或尝试其他名称。</p>")
        elif "failed" in states:
            lines.append("<p>部分查询失败。只统计收到并通过检查的记录，失败项没有计作零命中。</p>")
        status = " · ".join(f"{_STATES[key]} {count}" for key, count in coverage["by_status"].items())
        lines.append(f'<p><a href="query_coverage.csv">按关键词和来源查看</a>　{status}。'
                     "一篇论文可能由多条途径找到，各行候选数不能直接相加。</p>")
        if leads := coverage.get("arxiv_leads"):
            numbers = escape("\n".join(leads["preview"]))
            lines.append(f'<details><summary>另有 {leads["count"]} 个 arXiv 作者稿编号</summary>'
                         '<p><a href="arxiv_leads.csv">查看全部编号、平台和题名</a>。这些是待查线索，'
                         '未计入出版版，也未自动访问 arXiv。请先核对题名与作者。</p>'
                         '<p>打开表格，复制前两列的编号和题名（不含表头），粘贴到检索框并点“查 arXiv”。'
                         '每行一篇，最多 10 篇。仅发送编号，在本机对照题名。题名有差异的条目会暂缓。</p>'
                         '<p>若只想查看当前版本，也可只复制下方编号。此时不对照检索平台的题名。</p>'
                         f'<pre>{numbers}</pre></details>')
        if recovery := coverage.get("recovery"):
            actions = " · ".join(f"{name} {recovery[key]}" for key, (name, _) in _RECOVERY.items()
                                 if key in recovery)
            lines.append(f"<p><strong>{actions}</strong>。请按表中每个词和来源的“下一步建议”处理。</p>")
    if (contexts := manifest.get("keyword_contexts")) and contexts["records"]:
        lines.append(f'<p><a href="keyword_contexts.csv">核对 {contexts["records"]} 条候选的完整名称</a>　'
                     "这些候选仅在带前缀的写法中命中，可能涉及衍生物或细分类别。请看命中片段，"
                     "确认研究对象是否符合要求。所有候选均已保留。</p>")
    if (gaps := manifest.get("keyword_gaps")) and gaps["records"]:
        kinds = gaps["by_kind"]
        examples = "、".join(escape(term) for term in gaps["spelling_examples"])
        sample = f"可核对的写法有 {examples}。" if examples else ""
        lines.append(f'<p><a href="keyword_gaps.csv">抽查 {gaps["records"]} 条范围外记录</a>　'
                     f'写法不同 {kinds.get("spelling", 0)} · 缺少限定词 {kinds.get("broader", 0)}。'
                     f"{sample}这些提示没有改变筛选结果，缺少限定词时请查原文。</p>")
    if aligned := manifest.get("publication_dates"):
        lines.append(f'<p><a href="publication_dates.csv">核对 {aligned} 篇跨年发表的论文</a>　'
                     '初筛采用纸刊年份，表内保留在线发表日期。引用前请复核版本。</p>')
    if issues := manifest.get("import_issues"):
        reasons = " · ".join(f"{escape(k)} {v}" for k, v in issues["by_issue"].items())
        lines.append(f'<p><a href="import_issues.csv">查看未导入的 {issues["rows"]} 条记录</a>　{reasons}。'
                     "同一篇论文的不同来源会分别列出。"
                     '<a href="discovery_provenance.json">对照原始条目</a></p>')
    if manifest["status"] == "completed_with_warnings":
        lines.append('<p>运行中有提示。<a href="events.jsonl">查看异常与跳过原因</a></p>')
    return '<aside aria-label="检索范围">' + "".join(lines) + "</aside>" if lines else ""


def _page_changes(manifest: dict) -> str:
    expanded = "source_changes" in manifest
    data = manifest.get("source_changes") if expanded else manifest.get("page_changes")
    if not data:
        return ""
    counts = data["counts"]
    missing = counts["仅第一轮"]
    hint = ""
    if missing:
        hint = '<p>先在表中筛选“仅第一轮”，按“核对原因”查看书目冲突或本轮筛除理由。</p>'
    if counts["需核对编号"]:
        hint += f'<p>另有 {counts["需核对编号"]:,} 条记录的编号无法一一对应，单独列出。</p>'
    if expanded:
        title, action, detail = "加查来源后有哪些变化", "加查", "本次新查的来源"
        file = "source_changes.csv"
    else:
        title, action, detail = f'续查第 {data["page"]} 页后有哪些变化', "续查", "本次新增页面"
        file = "page_changes.csv"
    return (f'<section><h2>{title}</h2>'
            f'<p>用同一套规则重算，{action}前保留 {data["previous"]:,} 条，本次共保留 {data["current"]:,} 条。</p>'
            f'<p>新进入清单 {counts["仅第二轮"]:,} 条，未继续保留 {missing:,} 条。'
            f'同编号有变化 {counts["同编号有变化"]:,} 条。</p>'
            f'<p><a href="{file}">查看逐篇变化表</a>。第一轮为{action}前，第二轮包含{detail}。</p>'
            f'{hint}</section>')


def _batch_changes(manifest: dict) -> str:
    d = manifest.get("batch_changes")
    if not d:
        return ""
    items = []
    for batch in manifest["input"]["batches"]:
        words = "、".join(batch["terms"] + batch["local_terms"])
        note = f" · {batch['errors']} 项需核对" if batch["errors"] else ""
        items.append(f'<li>{escape(batch["folder"])} · {escape(words)} · {batch["doi"]} 个 DOI{note}</li>')
    checks = ""
    if d.get("removed") and "withheld" in d:
        checks = (f'其中 {d["withheld"]} 个在导入时被暂缓。对照表中筛选“合并后未入选”，按“核对原因”和'
                  '“核对文件”查明细。未入选行显示首次入选批次的题名和年份，仅供定位。')
    return (f'<section><h2>合并后新增了哪些文献</h2><p>第一批有 {d["first"]} 个不同 DOI。'
            f'加入 {d["added"]} 个，移出 {d["lost_first"]} 个，合并后共有 <strong>{d["distinct"]}</strong> 个。'
            f'各批单算有 {d["overlap"]} 个重复计数。<a href="batch_changes.csv">查看逐篇对照</a></p>'
            f'<ol>{"".join(items)}</ol><p>仅在本机重新筛选。各批检索词共同参与匹配，'
            f'合并后有 {d["new_after_screening"]} 个 DOI 首次入选，{d["removed"]} 个原入选 DOI 未保留。{checks}'
            '同一词和来源反复查询时，请回原目录查看各次覆盖和补查失败项。'
            '获取全文可选合并目录，选篇核验请回原检索目录。审核决定未沿用。</p></section>')


def _query_totals(manifest: dict) -> str:
    """Show where candidates came from separately from terms found in their text."""
    coverage = manifest.get("query_coverage", {})
    routes = coverage.get("routes")
    if not routes:
        return ""
    from .query_coverage import _PROVIDERS, _RECOVERY, _STATES, route_label

    group = coverage.get("contributions")
    body = ""
    if group and group["comparable"]:
        rows = "".join(
            f'<tr><th scope="row">{escape(item["term"])}</th><td>{item["retained"]:,}</td>'
            f'<td>{item["exclusive"]:,}</td><td>{item["exclusive_journals"]:,}</td></tr>'
            for item in group["by_term"])
        body = ('<p>仅统计本批导入并保留的候选。同一个词在多个来源找到同一篇，去重后只计一次。'
                '“仅靠此词”表示其他检索词和引文途径都没带回这篇。“其中期刊”只计算这一列里的期刊文章。</p>'
                '<table class="terms" aria-label="检索词带回的候选"><thead><tr><th scope="col">检索词</th>'
                '<th scope="col">带回<span class="full">候选</span></th>'
                '<th scope="col">仅靠此词</th><th scope="col">其中期刊</th></tr></thead>'
                f'<tbody>{rows}</tbody></table>')
        if len(group["by_term"]) > 6:
            body = f'<details><summary>比较全部 {len(group["by_term"])} 个词</summary>{body}</details>'
        if group.get("exclusive_file"):
            body += '<p><a href="query_unique.csv">逐篇核对仅靠一个词检得的候选</a>。'
            missing = sum(item["exclusive"] - item["exclusive_matching"] for item in group["by_term"])
            if missing:
                body += (f'其中 {missing:,} 条的题名和摘要未见带回它的词。'
                         '请检查命中的其他词、合并后的书目或人工补入记录。')
            body += '</p>'
    elif group:
        body = ('<p><strong>暂不比较各词独有的候选。</strong>有些查询失败、尚未发出、只处理了部分返回记录，'
                '或覆盖信息待核。请先查看各来源的状态。</p>')

    rows = []
    incomplete = False
    for route in routes:
        state = route["status"]
        problem = state in {"failed", "unattempted", "partial", "unknown"}
        incomplete |= problem
        style = ' class="problem"' if problem else ""
        action = " · " + _RECOVERY[route["recovery"]][0] if route["recovery"] else ""
        source = route_label(route["provider"], batch=route.get("batch", 0),
                             open_extra=route.get("open_extra"), publisher_extra=route.get("publisher_extra"))
        if not problem and "exclusive" in route:
            action += f'<br>仅此途径新增 {route["exclusive"]:,} 篇待核候选'
        if route.get("page_note"):
            action += "<br>" + escape(route["page_note"])
        matched = f'{route["matched"]:,} / {route["checked"]:,}' if route["checked"] else "—"
        missing = f'{route["missing_abstract"]:,}' if route["checked"] else "—"
        rows.append(f'<tr><th scope="row">{escape(route["term"])}<small{style}>'
                    f'{source} · {_STATES[state]}{action}</small></th>'
                    f'<td>{matched}</td><td>{missing}</td><td>{route["retained"]:,}</td></tr>')
    table = ('<table class="terms" aria-label="各词在各来源的检索表现"><thead><tr>'
             '<th scope="col">检索词与来源</th><th scope="col">含词 / 已查</th>'
             '<th scope="col">缺摘要</th><th scope="col">保留<span class="full">候选</span></th>'
             f'</tr></thead><tbody>{"".join(rows)}</tbody></table>'
             '<small>前两列数字按来源返回的原始记录计算，含词指题名或摘要里出现该词。'
             '最后一列按去重后保留的候选计算，可能命中其他词。各行不能相加。'
             '“—”表示没有可检查的记录。</small>')
    if group:
        opened = " open" if incomplete and len(routes) <= 12 else ""
        table = f'<details{opened}><summary>按来源查看每个词的检索表现</summary>{table}</details>'
    if paused := (manifest.get("input") or {}).get("paused_sources"):
        platforms = "、".join(f"{escape(_PROVIDERS[key])}（第 {num} 页）" for key, num in paused.items())
        body += (f"<p>本次暂停翻页的平台为 {platforms}。只保留已通过校验的页面。"
                 "若传输失败，请回原目录补查后再续查。遇到总数变化、重页或旧记录变动，请单独重新检索该平台。</p>")
    if any(r["provider"] == "dblp" for r in routes):
        body += ('<p>dblp 提供计算机科学题录（CC0），按词前缀检索。只用题名筛选期刊和会议论文，'
                 '不含摘要。能否获取全文须另查。</p>')
    if any(r["provider"] == "doaj" for r in routes):
        body += ('<p>DOAJ 提供开放期刊题录（CC0）。缺少 DOI 或刊号待核对的记录另列。'
                 '仅查题名与摘要，本步骤不访问文章链接。</p>')
    if any(r["provider"] == "openaire" for r in routes):
        body += ('<p>部分题录来自 OpenAIRE Graph（CC BY），已整理字段并参与合并去重。'
                 '同一记录有多个 DOI，或无法确认对应开放期刊论文的，暂不导入。开放标记不代表已经取得全文。</p>')
    return f'<section><h2>哪些查询带回了候选</h2>{body}{table}</section>'


def _keyword_totals(manifest: dict) -> str:
    data = manifest.get("keyword_counts")
    if not data:
        return ""
    terms = data["by_term"]
    if len(terms) == 1:
        item = terms[0]
        body = (f'题名命中 {item["title"]:,} 条，摘要命中 {item["abstract"]:,} 条，'
                f'同一条只计一次，共 {item["matched"]:,} 条候选命中。')
    else:
        body = f'有 {data["single"]:,} 条候选只命中一个词，{data["multiple"]:,} 条同时命中多个词。'
    if data["unmatched"]:
        body += (f'另有 {data["unmatched"]:,} 条候选按当前题名和摘要未命中，请查核验后的摘要或人工补入记录。')
    if data["without_abstract"]:
        body += f'有 {data["without_abstract"]:,} 条候选缺少可供匹配的摘要。'
    links = '<a href="keyword_counts.csv">查看各词统计</a>'
    if data.get("unique_file"):
        links += '<a href="keyword_unique.csv">查看只命中一个词的候选</a>'
    if data.get("broader_only"):
        body += (f'有 {data["broader_only"]:,} 条候选只命中宽泛词，未命中本次填写的限定名称。'
                 '请回查原文确认研究对象。')
        links += '<a href="keyword_scope.csv">核对只命中宽泛词的候选</a>'
    table = ""
    if len(terms) > 1:
        rows = "".join(
            f'<tr><th scope="row">{escape(row["term"])}</th><td>{row["matched"]:,}</td>'
            f'<td>{row["only"]:,}</td><td>{row["shared"]:,}</td></tr>' for row in terms)
        table = ('<table class="terms" aria-label="检索词与保留候选"><thead><tr>'
                 '<th scope="col">检索词</th><th scope="col">命中<span class="full">候选</span></th>'
                 '<th scope="col"><span class="full">只命中此词</span><span class="short">独有</span></th>'
                 '<th scope="col"><span class="full">也命中其他词</span><span class="short">重叠</span></th>'
                 f'</tr></thead><tbody>{rows}</tbody></table>'
                 '<small>独有指只命中这个词。各词的命中数有重叠。只统计候选的题名和摘要，书目关键词线索另列。</small>')
        if len(terms) > 6:
            table = f'<details><summary>展开全部 {len(terms)} 个检索词</summary>{table}</details>'
    missing = ""
    if info := manifest.get("keyword_gaps", {}).get("title_only"):
        missing = (f'<p><a href="keyword_title_only.csv">查看 {info["records"]:,} 条只查了题名的未入选记录</a>。'
                   '它们缺少可用摘要，可先检查导出选项或对照原文。与写法线索可能重叠。</p>')
        if manifest.get("query_coverage"):
            missing += '<p>从公开检索窗口生成的结果，可在“选篇核验”中勾选“补查缺摘要”，按编号挑选记录。</p>'
    heading = "题名和摘要里出现了哪些词" if manifest.get("query_coverage") else "哪些词找到了候选"
    return f'<section><h2>{heading}</h2><p>{body}</p>{missing}{table}<nav>{links}</nav></section>'


def _template_links(templates: list[dict]) -> str:
    links = []
    for index, part in enumerate(templates, 1):
        name = part["file"]
        if not re.fullmatch(r"review_decisions\.(?:part-\d{6}\.)?template\.json", name):
            raise ValueError("审核模板文件名无效")
        label = "审核模板" if len(templates) == 1 else f"模板 {index}"
        links.append(f'<a href="{name}" download>{label}（{part["decisions"]} 条）</a>')
    return "".join(links)


def _candidate_groups(summary: dict) -> str:
    counts = summary.get("retained_by_group", {})
    if not counts:
        return ""
    labels = " · ".join(f"{label} {counts[key]:,}" for key, label in _SOURCE_GROUPS.items() if counts.get(key))
    return (f'<p><strong>保留候选按资料分组</strong><br>{labels}</p>'
            '<p><small>可在清单中筛选“资料分组”。分组只看来源标记，不能证明经过同行评审。</small></p>')


def _selected_checks(manifest: dict) -> str:
    scope = manifest.get("selected_checks")
    if not scope:
        return ""
    rows = []
    for record in scope["records"]:
        ids = " · ".join(f"{key.upper()} {record[key]}" for key in ("doi", "pmid") if record[key])
        issues = f'<small>{escape(record["issues"])}</small>' if record["issues"] else ""
        notes = "".join(f'<small><bdi>{escape(item)}</bdi></small>' for item in record["comparison"])
        if record.get("abstract_check"):
            notes = f'<small>{escape(record["abstract_check"])}</small>' + notes
        rows.append(f'<li><strong>{escape(record["label"])}</strong>　{escape(record["action"])}'
                    f'<small><bdi>{escape(ids)}</bdi></small>{issues}{notes}</li>')
    compare = ('　<a href="selected_comparison.csv">逐项对照书目差异</a>'
               if scope["comparison_rows"] else "")
    detail = ('<p><a href="selected_review.html"><strong>打开选篇核验对照单</strong></a>'
              '　查看题名、各来源的书目信息和更新通知。</p>' if scope.get("detail") == "selected_review.html" else "")
    changes = ""
    if "initial_retained" in scope:
        extra = (f'，补查摘要后补回 {scope["recovered"]:,} 条待审候选'
                 if any(r.get("abstract_check") for r in scope["records"]) else "")
        changes = (f'<p>本次重放初筛保留 {scope["initial_retained"]:,} 条{extra}。'
                   '旧版规则和上次手动核验可能影响数量。请按 DOI 或 PMID 对照，序号仅限本次。</p>')
    return (f'<section style="overflow-wrap:anywhere"><h2>本次选篇核验</h2>'
            f'<p>选了 {len(rows)} 条，发起 {scope["requests"]} 次请求。其余记录没有联网核验。'
            '核对书目后仍须检查原文和通知。'
            f'</p>{changes}{detail}<p><a href="selected_checks.csv">下载选篇清单</a>{compare}</p>'
            f'<ul>{"".join(rows)}</ul></section>')


def _verification_note(manifest: dict) -> str:
    stats = manifest.get("metadata_cache", {})
    messages = []
    if replay := manifest.get("offline_verification"):
        started = escape(replay["started_at_utc"][:19].replace("T", " "))
        completed = escape(replay["completed_at_utc"][:19].replace("T", " "))
        messages.append(f"<strong>本次未联网核验。</strong>所选核验时间为 {started} 至 {completed} UTC。"
                        f"从本地读取有效快照 {stats['disk_hits']:,} 次。快照可能未收录后续更新，"
                        "引用前请联网复查撤稿和更正。人工审核决定未沿用。")
        outside = stats["outside_selection"]
        missing = stats["offline_misses"] - outside
        messages.append(f"另有 {outside:,} 次查询不在所选批次内，{missing:,} 次在范围内但缺少有效快照。")
    elif stats.get("offline_misses"):
        if manifest.get("arguments", {}).get("from_library") and not stats.get("network"):
            messages.append("本次在本地筛选，未联网核验。缺少缓存的核验项仍需检查。")
        else:
            messages.append(f"离线核验时有 {stats['offline_misses']:,} 次查询缺少可用快照。")
    if stats.get("incomplete_rechecks"):
        messages.append(f"本次已对 {stats['incomplete_rechecks']:,} 个异常空结果发起补查。")
    actions = manifest["review_queue"]["by_action"]
    if actions.get("updates_unknown") or actions.get("verify"):
        messages.append("打开复核清单的“核验待查项”列，查看哪些检查还没完成。")
    if count := manifest["review_queue"].get("source_notice_records"):
        messages.append(f"有 {int(count):,} 条记录的检索来源提供了撤稿、更新或版本线索。"
                        "先看复核清单的“版本提示”，分清原文和通知，再到出版方核实。")
    if count := manifest["review_queue"].get("source_notice_incomplete"):
        messages.append(f"有 {int(count):,} 条记录在检索时未能读全更新信息。请按“核验待查项”回查原始记录。")
    if count := manifest["review_queue"].get("unconfirmed_pdfs"):
        messages.append(f"有 {int(count)} 条记录的 PDF 身份未确认。请在“核验待查项”列核对文件版本。")
    return "<p>" + "".join(messages) + "</p>" if messages else ""


def _references(manifest: dict) -> str:
    if not (exports := manifest.get("reference_exports")):
        return ""
    n = exports["records"]
    if not n:
        return ('<section><h2>导入文献管理软件</h2>'
                '<p>还没有人工审核通过的文献。完成审核后再导入，当前三个文件均无条目。</p></section>')
    return f"""<section><h2>导入文献管理软件</h2>
<p>共 {n:,} 条审核通过的书目。三个文件内容对应，<strong>只选一份</strong>，避免重复导入。
先在空白测试库核对中文、作者顺序、DOI 和卷期页码。文件不含 PDF、摘录或审核意见。</p>
<h3>EndNote</h3>
<p><a download href="review_references.xml">下载 EndNote XML</a>　进入 File → Import → File，
选择 EndNote Generated XML。也可以改用下方 RIS，选择 Reference Manager (RIS)。</p>
<h3>Mendeley、NoteExpress、Zotero 或其他支持 RIS 的软件</h3>
<p><a download href="review_references.ris">下载 RIS</a>　从软件中选择导入，编码选 UTF-8。
NoteExpress 使用“导入题录”，过滤器选 RIS。</p>
<h3>JabRef 或 LaTeX</h3>
<p><a download href="review_references.bib">下载 BibTeX</a>　用 JabRef 打开 .bib 文件。
JabRef 读取 RIS 时可能把文章编号放入期号，或改写带方括号、加号或百分号的 DOI。
若经 XML 或 RIS 转入 JabRef，请核对学位层次、会议论文和论文集的类型。</p>
<details><summary>导入后怎样核对</summary><p>在软件中选中刚导入的这一批，重新导出一份。
在项目里提供导入前和导回的两个文件，就能检查漏条目、编号和作者顺序。
核对完成后用各软件自带的引用工具插入文稿。</p>
<p>可直接告诉助手“请核对这两份书目，列出差异，保留我的文献库和原文件”。</p></details></section>"""


def _local_spelling(manifest: dict) -> str:
    if not (report := manifest.get("local_spelling")):
        return ""
    original = "、".join(map(escape, report["original_terms"]))
    extra = "、".join(map(escape, report["added_terms"]))
    return (f'<section><h2>本机补筛</h2><p>原检索词为 {original}。另用 <strong>{extra}</strong> '
            '筛选同一批题名和摘要。这些写法没有用作本轮联网检索词。</p>'
            f'<p>按原词保留 {report["before"]} 条，补筛后 {report["after"]} 条。'
            f'<a href="spelling_changes.csv">查看新增 {report["gained"]} 条和移出 {report["lost"]} 条</a>。'
            '对照以核验前的初筛为准。请按题名或编号核对，旧清单序号可能不同。</p></section>')


def _snapshot_ranges(ranges: SnapshotRanges | None) -> str:
    if not ranges or not ranges.shown:
        return ""
    items = []
    for span in ranges.shown:
        sources = "、".join(label for key, label in _CHECKS.items() if key in span.sources)
        items.append(f"<li><strong>顺序 {span.first}–{span.last}</strong><small>{escape(sources)}</small></li>")
    limit = (f"仅展示前 {len(items)} 段，其余请在清单中筛选“核验待查项”。"
             if ranges.total > len(items) else "")
    return (f"<details><summary>缺快照的连续记录（共 {ranges.total:,} 段）</summary>"
            "<p>按本次复核清单的“顺序”定位。每段至少 3 条，缺少快照的来源相同。"
            f"一条记录可能涉及多次查询，仍需逐条核验。{limit}</p><ul>{''.join(items)}</ul></details>")


def write_overview(out: Path, topic_name: str, manifest: dict, *,
                   snapshot_ranges: SnapshotRanges | None = None) -> str:
    counts = manifest["counts"]
    metrics = "".join(f"<div><b>{counts[key]:,}</b>{label}</div>" for key, label in (
        ("raw", "输入记录"), ("deduplicated", "去重后"), ("retained", "保留候选"), ("review_ready", "人工审核通过"),
    ))
    items = []
    for key, number in manifest["review_queue"]["by_action"].items():
        label, advice = _STEPS[key]
        if key == "verify":
            advice = "按复核清单的“下一步”逐条处理。"
        items.append(f"<li><b>{number:,}</b><strong>{escape(label)}</strong><small>{escape(advice)}</small></li>")
    actions = "".join(items) or "<li>没有进入筛选的记录。请先检查输入文件、来源与导入提示。</li>"
    ready = ("目前没有通过人工审核的记录。候选和摘录都需要复核。"
             if not counts["review_ready"] else "只使用已核对的结论，引用前再次检查原文与更新通知。")
    check = manifest.get("claim_checks", {})
    details = (f'<p><a href="review_claim_checks.csv">逐条核对结论与证据</a>。'
               f'共 {check["claims"]:,} 条结论，其中 {check["flagged_claims"]:,} 条需重核，'
               f'暂缓导出 {check["withheld_records"]:,} 篇。每行对应一条结论和一张卡。</p>'
               if check.get("claims") else "")
    html = f"""<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'">
<title>文献复核 · {escape(topic_name)}</title><style>{_STYLES}</style></head>
<body><main>
<header><small>文献复核　/　{escape(manifest["started_at_utc"][:10])} UTC</small>
<h1>{escape(topic_name)}</h1><div class="metrics">{metrics}</div>
<p>候选中有 {counts["identity_verified"]:,} 条通过书目核验。{ready}</p></header>{_selected_checks(manifest)}
{_batch_changes(manifest)}
{_local_spelling(manifest)}
{_coverage(manifest)}
{_page_changes(manifest)}
{_query_totals(manifest)}
{_keyword_totals(manifest)}
<div class="cols"><section><h2>先处理这些记录</h2>
<p><a href="review_queue.csv">复核清单</a>含未保留记录。按“建议操作”筛选。“顺序”只表示处理先后。</p>
{_verification_note(manifest)}
{_candidate_groups(manifest["review_queue"])}
<ul>{actions}</ul>{_snapshot_ranges(snapshot_ranges)}</section>
<section><h2>从候选到证据</h2>
<h3>1　检查筛选</h3>
<p><a href="literature_candidates.xlsx">打开候选表</a>，对照<a href="screening_decisions.csv">筛选理由</a>，
抽查特殊拼写、缺失摘要和疑似重复项。</p>
<h3>2　核对原文</h3>
<p>查看<a href="identity_audit.csv">核验明细</a>和<a href="download_coverage.csv">全文获取情况</a>。
在同批<a href="evidence_cards.json">证据卡</a>和模板中按 Ctrl+F 查完整 record_hash，再核对 record_key。
有多项匹配或 review_warning 时先消除歧义。按页码核对摘录，仅有摘要时注明来源。</p>
<h3>3　记录审核决定</h3>
{details}
<p>在模板副本中逐条填写理由和证据编号，另选新目录运行审核。改表不会改变审核状态。</p>
<details><summary>如何复核旧决定？</summary>
<p>将 old 和 new 换成两次结果目录，在 CSV 中对照原句、页码、书目和数值提示。</p>
<p><code>python -m litsearch.screening_benchmark --run old --run new --compare-evidence changes.csv</code></p>
<p>两份筛选总表均需校验值。本地比较保留原结果和审核决定。</p></details>
<nav>{_template_links(manifest["review_templates"])}</nav>
<details><summary>查看审核输出</summary>
<nav><a href="review_ready.json">通过清单</a><a href="review_claims.csv">结论与证据</a>
<a href="review_materials.md">审核材料</a></nav></details></section></div>
{_references(manifest)}
<footer>本次数据无法推算总召回率。请保留完整输出目录以便回查。
<nav><a href="run_manifest.json">运行记录</a><a href="topic_snapshot.json">课题配置</a>
<a href="all_screened_records.json">筛选总表</a></nav></footer></main></body></html>"""
    path = out / "review_overview.html"
    _atomic_write_text(path, html + "\n")
    return path.name
