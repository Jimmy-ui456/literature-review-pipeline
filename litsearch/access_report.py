"""Small local reading shelf with explicit links and per-source failure explanations."""
from __future__ import annotations

import json
from html import escape
from pathlib import Path

from .access_archive import landing as archive_landing
from .access_arxiv import landing
from .article_ids import valid_pmcid, valid_pmid
from .core import doi_url
from .outputs import _atomic_write_text, _write_csv

_REASONS = {
    "removed": "条目已被移除，未保留失效入口。",
    "access_denied": "平台拒绝访问或要求权限。可通过图书馆或期刊页面人工确认。",
    "rate_limited": "平台正在限流。本次已暂停该来源，请稍后再查。",
    "provider_paused": "有来源因限流、访问验证、拒绝访问或连续失败而暂停。请稍后再查。",
    "redirect_blocked": "文件跳转到了未获准的页面，可能需要登录。请手动查看期刊页面。",
    "not_open": "索引未标为开放获取。可到期刊或图书馆核对。",
    "access_unknown": "索引未提供开放状态。请到期刊页面核对能否公开阅读。",
    "publisher_pdf_available": "找到期刊 PDF 候选。下次可勾选同时获取 PDF。",
    "no_confirmed_link": "索引有开放标记，暂未找到能核实的正式文件。请人工查看原文入口。",
    "license_unconfirmed": "未确认文件的开放许可。请查看期刊页面上的使用条件。",
    "license_conflict": "文件与平台列出的许可不一致，请人工确认。",
    "checksum_mismatch": "文件与官方清单的校验值不一致，未保存该文件。",
    "invalid_pdf": "返回的内容不是完整 PDF，可能是网页。",
    "pdf_identity": "PDF 的题名、DOI 或文献版本未能确认，未保存该文件。",
    "identifier_conflict": "来源之间的文章编号不一致或不唯一，请核对原书目。",
    "identifier_incomplete": "索引缺少核对所需的编号，暂不能确认版本和开放状态。",
    "title_conflict": "题名与所选记录不一致，请核对版本。",
    "author_conflict": "作者列表与所选记录不一致，请核对版本。",
    "version_conflict": "未能确认当前出版版本。",
    "notice": "存在出版变动或通知信息不全。请先核对撤稿和更正。",
    "retracted": "来源标有撤稿，已停止获取。",
    "manuscript": "查到作者稿，尚未确认正式出版版本。",
    "not_article": "当前记录的文章类型不在可获取范围内。",
    "not_applicable": "这篇文章不适用所选来源。可改选自动查找。",
    "body_missing": "文件缺少可确认的正文，可能只有摘要。",
    "missing_file": "此途径没有提供可核对的文件。",
    "no_pmcid": "未找到对应的 PMC 编号。",
    "not_found": "该途径没有返回所需文件或记录。",
    "invalid_json": "平台返回的书目格式异常。",
    "invalid_metadata": "书目或版本信息不完整。",
    "invalid_xml": "未取得可核对的正文 XML。",
    "invalid_text": "平台提供的原始文本未能核实。",
    "invalid_response": "未收到完整文件。",
    "incomplete_response": "文件传输不完整，请稍后再查。",
    "outside_selection": "该文件地址超出确认的范围。",
    "too_large": "文件超过本次读取上限。",
    "cancelled": "已停止，本次未完成。",
    "pending": "尚未开始。",
    "request_limit": "这篇已到请求上限，停止继续尝试。",
    "timeout": "连接或文件读取超时，可稍后再查。",
    "http": "平台暂时未能提供文件。",
    "tls": "无法确认服务连接，请稍后再查。",
    "dns": "无法解析服务地址，请检查网络。",
    "connection": "未能连接到服务，请检查网络。",
    "network_error": "网络请求未完成，可稍后再查。",
}
_TYPES = {"research-article": "研究论文", "review-article": "综述", "case-report": "病例报告",
          "brief-report": "简报", "systematic-review": "系统综述", "data-paper": "数据论文",
          "methods-article": "方法论文",
          "article": "期刊文章", "review": "综述", "conference-paper": "会议论文"}
_STAGES = {"identifier": "书目和编号", "manifest": "出版清单", "version": "版本", "article": "原文",
           "original_text": "原始文本", "pdf": "配套 PDF", "publisher_pdf": "出版版 PDF",
           "registration": "出版登记", "publication_page": "出版页面",
           "author_metadata": "作者稿版本", "author_license": "作者稿许可", "author_pdf": "作者稿 PDF",
           "publication_check": "备用出版信息与许可", "archive_metadata": "存档版本",
           "archive_xml": "存档正文", "archive_pdf": "存档 PDF"}
_FILES = {"article.pdf": "打开 PDF", "reading.txt": "阅读文本", "article.xml": "原文 XML", "oai.xml": "OAI 记录",
          "author-manuscript.pdf": "打开作者稿 PDF", "archive-reading.txt": "阅读存档正文",
          "archive.xml": "存档 XML", "archive.pdf": "存档 PDF"}
_COLUMNS = ["原序号", "题名", "年份", "DOI", "结果", "全文来源", "文章类型", "许可", "PDF", "说明", "核对记录",
            "作者稿入口", "作者稿说明", "存档入口", "存档说明", "可本地阅读", "出版版 PDF 来源", "出版版 XML 来源"]
_BASE_STYLE = """
*{box-sizing:border-box}body{margin:0;background:#f3f6f6;color:#152e35;font:16px/1.65 system-ui,"Microsoft YaHei",sans-serif}
main{width:min(960px,92%);margin:32px auto 64px}header,nav,.meta,.tools{display:flex;align-items:baseline;
flex-wrap:wrap;gap:6px 18px}header{justify-content:space-between;color:#416065}a{color:#00685e;text-underline-offset:4px}
a:focus-visible,summary:focus-visible{outline:3px solid #178077}nav,.meta,.tools,header,details{font-size:14px}
h1{margin:14px 0 6px;font-size:clamp(24px,4vw,35px)}h2{font-size:20px;margin:30px 0 10px}
h3{font-size:18px;line-height:1.5;margin:8px 0}article{background:white;border:1px solid #d5e1df;
border-radius:14px;margin:12px 0;padding:18px 22px;overflow-wrap:anywhere}bdi{unicode-bidi:isolate}
p{margin:5px 0}small,.meta,details{color:#446067}.meta strong{color:#00685e}.meta .hold,.note{color:#874606}
nav{margin:16px 0}.tools{margin:12px 0}.tools a{padding:4px 0}.primary{display:inline-block;
border-radius:8px;background:#00685e;color:white;padding:6px 14px!important;text-decoration:none}
.sources{margin:18px 0;border-top:1px solid #cededb;border-bottom:1px solid #cededb;padding:12px 0}
.sources summary{color:#00685e;font-weight:600}"""
_TABLE_STYLE = """.scroll{overflow-x:auto}table{width:100%;border-collapse:collapse}
th,td{vertical-align:top;text-align:left;padding:8px 14px 8px 4px;border-bottom:1px solid #dce5e4}
th{min-width:4em}th:first-child{min-width:6em}td a{display:inline-block;margin-right:5px}"""
_OVERRIDES = """article:target{border-color:#168577;box-shadow:0 0 0 2px #16857722}
summary{cursor:pointer}ol{padding-left:24px}li{margin-bottom:5px}
@media(max-width:580px){article{padding:14px}.tools{gap:5px 12px}main{margin-top:16px}}
@media print{body{background:white}article{break-inside:avoid}nav,.tools{display:none}}
"""


def reason(code: str, identity_issue: str | None = None) -> str:
    if code == "pdf_identity" and isinstance(identity_issue, str):
        from .pdf_identity import PDF_ISSUES
        if identity_issue in PDF_ISSUES:
            return PDF_ISSUES[identity_issue] + "。未保存该 PDF。"
    return _REASONS.get(code, "未能确认，请查看核对记录。")


def author_note(info: dict) -> str:
    if not info:
        return ""
    if info["status"] == "manuscript_pending_review":
        return "已另存 arXiv 作者稿（CC BY 4.0）。请复核与出版版的差异。"
    if info.get("reason"):
        return "作者稿核对未完成。" + reason(info["reason"], info.get("identity_issue"))
    if info["status"] == "indexed":
        return "OpenAlex 提供了作者稿线索，尚未联网核对该版本。"
    if not info.get("doi_matched"):
        return "作者稿题名、署名相符，缺少期刊 DOI，请人工核对。"
    return "作者稿题名和期刊 DOI 相符。请到 arXiv 核对具体版本及许可。"


def archive_note(info: dict) -> str:
    if not info:
        return ""
    if info["status"] == "archive_pending_review":
        note = "已另存 Zenodo 正文（CC BY 4.0），使用前请对照正式出版版。"
        if info.get("reason"):
            note += "存档 PDF 未取得。" + reason(info["reason"], info.get("identity_issue"))
        return note
    if info.get("reason"):
        return "存档未能核对。" + reason(info["reason"], info.get("identity_issue"))
    return "已核对存档的 DOI、题名及版本。请到存档页查看原文及许可。"


def _archive_link(info: dict) -> str:
    if info.get("status") not in ("linked", "archive_pending_review"):
        return ""
    return archive_landing(info.get("repository"), info.get("identifier"))


def _alternate(row: dict) -> bool:
    return bool(row.get("author_version", {}).get("url") or _archive_link(row.get("archive", {})))


def publication_caveat(row: dict) -> str:
    """A temporary resolver failure must not hide an earlier check of the publication."""
    if row.get("status") != "unavailable" or row.get("reason") not in (
            "connection", "dns", "timeout", "network_error", "http", "not_found", "no_pmcid",
            "incomplete_response", "provider_paused", "rate_limited", "request_limit", "no_confirmed_link"):
        return ""
    attempts = row.get("attempts")
    if not isinstance(attempts, list):
        return ""
    for event in attempts:
        if (isinstance(event, dict) and event.get("status") == "unconfirmed"
                and event.get("stage") in ("article", "registration", "publication_page", "publication_check",
                                           "manifest", "version")
                and event.get("reason") == "license_unconfirmed"):
            return "先前的途径未确认出版版的开放许可，请核对期刊使用条件。"
    return ""


def _file_sources(row: dict) -> tuple[str, str]:
    """Only report a source for a publication file retained in this batch."""
    if row["status"] != "matched_pending_review":
        return "", ""
    files = row.get("files", ())
    pdf = row.get("pdf", {})
    pdf_host = pdf.get("platform", "") if ("article.pdf" in files
                                          and pdf.get("status") == "matched_pending_review") else ""
    xml_host = row.get("platform", "") if "article.xml" in files else ""
    return pdf_host, xml_host


def _outcome(row: dict) -> tuple[str, str]:
    if row["status"] == "not_started":
        return "未开始", reason(row["reason"])
    if row["status"] != "matched_pending_review":
        message = reason(row["reason"], row.get("pdf", {}).get("identity_issue"))
        return "出版版未取得" if _alternate(row) else "尚未取得", publication_caveat(row) + message
    pdf = row["pdf"]
    note = "期刊登记另有预印本，本次取得的是出版版。" if row.get("publisher_version", {}).get("has_preprint") else ""
    pdf_host, xml_host = _file_sources(row)
    if pdf_host and xml_host and pdf_host != xml_host:
        note += f"XML 来自 {xml_host}，PDF 来自 {pdf_host}。"
    publication = row.get("publisher_version", {})
    if publication.get("epub_date") and publication.get("collection_year"):
        note += f"在线发表日期为 {publication['epub_date']}，卷期年份为 {publication['collection_year']}。"
    if row.get("identifier_evidence") == "openaire_manifest_xml":
        note += "由 OpenAIRE Graph（CC BY）补查的书目编号已与 PMC 清单和原文核对。"
        if row.get("serial_confirmation"):
            note += "dblp 未列刊号，已另用 Crossref 比对期刊号及正式版许可。"
    if row.get("identifier_evidence") == "europe_line_break_manifest_xml":
        note += "题名断词位置已与开放清单及原文逐字核对。"
    if row.get("license_evidence") == "plos_one_statement_without_version":
        note += "PLOS ONE 原文明确声明 CC BY，未列许可版本。"
    if row.get("license_evidence") == "plos_one_cc0_statement_without_version":
        note += "PLOS ONE 原文明确声明 CC0，未列版本。仅核对 XML 正文。"
    if row.get("license_url") == "https://creativecommons.org/licenses/by/2.0/uk/":
        note += "原文许可为 CC BY 2.0 UK（英格兰及威尔士）。"
    if pdf["status"] == "unavailable":
        return "已取得正文", note + "未取得配套 PDF。" + reason(pdf.get("reason", ""), pdf.get("identity_issue"))
    return "已取得全文", note + " ".join(pdf.get("notes", ()))


def _service(label: str) -> str:
    """Keep the exact journal name in the receipt, but group routes to one service."""
    return "PLOS" if label == "PLOS ONE" else label


def _publication_formats(row: dict, platform: str, stages: set[str]) -> list[str]:
    """Attribute only saved files to the final provider, even after multiple attempts."""
    if row["status"] != "matched_pending_review":
        return []
    formats = []
    if ("article" in stages and "article.xml" in row["files"]
            and _service(row.get("platform", platform)) == platform):
        formats.append("xml")
    pdf = row.get("pdf", {})
    if (stages.intersection({"pdf", "publisher_pdf"}) and "article.pdf" in row["files"]
            and pdf.get("status", "matched_pending_review") == "matched_pending_review"
            and _service(pdf.get("platform", platform)) == platform):
        formats.append("pdf")
    return formats


def platform_results(rows: list[dict]) -> list[dict]:
    """Each candidate has exactly one outcome per service, based on saved files and the receipt."""
    grouped = {}
    alternates = {"author_pdf": "author-manuscript.pdf", "archive_xml": "archive.xml", "archive_pdf": "archive.pdf"}
    for row in rows:
        steps = {}
        for event in row.get("attempts", ()):
            steps.setdefault(_service(event["platform"]), []).append(event)
        for platform, events in steps.items():
            part = grouped.setdefault(platform, {
                "platform": platform, "published": [], "pdf": [], "xml": [], "alternate": [],
                "information": [], "unconfirmed": [], "issues": [],
            })
            stages = {e["stage"] for e in events if e["status"] == "matched"}
            if formats := _publication_formats(row, platform, stages):
                for kind in formats:
                    part[kind].append(row["number"])
                key = "published"
            elif any(stage in stages and file in row["files"] for stage, file in alternates.items()):
                key = "alternate"
            elif stages.intersection({"manifest", "identifier", "version", "author_metadata", "author_license",
                                      "archive_metadata", "publication_check", "registration", "publication_page"}):
                key = "information"
            else:
                key = "unconfirmed"
            part[key].append(row["number"])
            if any(e["status"] != "matched" for e in events):
                part["issues"].append(row["number"])
    return list(grouped.values())


def _platform_table(parts: list[dict]) -> str:
    if not parts:
        return ""
    def cell(numbers):
        if not numbers:
            return "<td>—</td>"
        links = " ".join(f'<a href="#n{n}">{n}</a>' for n in numbers)
        return f'<td><b>{len(numbers)} 篇</b><div>{links}</div></td>'

    columns = {"published": "出版版（去重）"}
    if all("pdf" in part and "xml" in part for part in parts):
        columns.update(pdf="PDF", xml="XML")
    columns.update(alternate="作者稿或存档", information="仅信息", unconfirmed="未核实")
    headers = "".join(f"<th>{label}</th>" for label in columns.values())
    note = "PLOS 包含 PLOS ONE。" if any(p["platform"] == "PLOS" for p in parts) else ""
    lines = []
    for part in parts:
        cells = "".join(cell(part[k]) for k in columns)
        lines.append(f'<tr><th scope="row">{escape(part["platform"])}</th>{cells}</tr>')
    return (f'<details class="sources"><summary>查看 {len(parts)} 个平台的核对结果</summary>'
            '<p>出版版按篇去重，PDF 与 XML 可能来自不同平台，同一篇可有两种文件。各行各列不能直接相加。'
            f'{note}点击序号查看原候选。仅核对到题录、许可或入口的列为“仅信息”。</p>'
            f'<div class="scroll"><table><thead><tr><th>平台</th>{headers}</tr></thead>'
            f'<tbody>{"".join(lines)}</tbody></table></div></details>')


def _manual_links(row: dict) -> list[tuple[str, str]]:
    # Generate canonical, user-initiated links. Never embed a URL supplied by a search result.
    links = []
    if row.get("reason") in {"identifier_conflict", "title_conflict", "author_conflict", "version_conflict", "notice",
                             "retracted", "removed", "not_article", "pdf_identity", "checksum_mismatch"}:
        return links
    pmid, pmcid = row.get("pmid"), row.get("pmcid")
    if isinstance(pmcid, str) and valid_pmcid(pmcid):
        links.append(("PMC", f"https://pmc.ncbi.nlm.nih.gov/articles/{pmcid}/"))
    if isinstance(pmid, str) and valid_pmid(pmid):
        links.extend((("PubMed", f"https://pubmed.ncbi.nlm.nih.gov/{pmid}/"),
                      ("Europe PMC", f"https://europepmc.org/article/MED/{pmid}")))
    return links


def _attempts(row: dict) -> str:
    log = []
    for event in row.get("attempts", ()):
        outcome = "已核对" if event["status"] == "matched" else reason(event.get("reason", ""), event.get("identity_issue"))
        http = f'（HTTP {event["http"]}）' if event.get("http") else ""
        label = f'{event["platform"]} · {_STAGES.get(event["stage"], "核对")}　{outcome}{http}'
        log.append(f"<li>{escape(label)}</li>")
    if not log:
        return ""
    return (f'<details><summary>查看经过的 {len(log)} 个步骤</summary><ol>{"".join(log)}</ol>'
            f'<a href="{escape(row["receipt"])}">查看核对记录</a></details>')


def _card(row: dict) -> str:
    result, message = _outcome(row)
    links = []
    for name, label in _FILES.items():
        if name in row["files"]:
            css = ' class="primary"' if not links else ""
            links.append(f'<a{css} href="paper-{row["number"]:04d}/{name}">{label}</a>')
    url = doi_url(row["doi"])
    if url:
        links.append(f'<a href="{escape(url)}" rel="noreferrer noopener" target="_blank">期刊入口（联网）</a>')
    if row["status"] == "unavailable" or row.get("pdf", {}).get("status") == "unavailable":
        for name, href in _manual_links(row):
            links.append(f'<a href="{href}" rel="noreferrer noopener" target="_blank">{name} 查原编号（联网）</a>')
    author_id = row.get("author_version", {}).get("identifier")
    if url := landing(author_id):
        links.append(f'<a href="{escape(url)}" rel="noreferrer noopener" target="_blank">arXiv {escape(author_id)} 作者稿（联网）</a>')
    archive = row.get("archive", {})
    if url := _archive_link(archive):
        links.append(f'<a href="{escape(url)}" rel="noreferrer noopener" target="_blank">'
                     f'{escape(archive["repository"])} 存档（联网）</a>')
    caption = " · ".join(str(x) for x in (row["year"], row.get("platform"), _TYPES.get(row.get("article_type")),
                                           row.get("license_code")) if x)
    badge = ' class="hold"' if row["status"] != "matched_pending_review" else ""
    messages = [message, author_note(row.get("author_version", {})), archive_note(archive)]
    note = "".join(f'<p class="note">{escape(message)}</p>' for message in messages if message)
    return (f'<article id="n{row["number"]}"><div class="meta"><strong{badge}>{result}</strong>'
            f'<span>原序号 {row["number"]}</span><bdi>{escape(caption)}</bdi></div>'
            f'<h3><bdi>{escape(row["title"])}</bdi></h3><small>DOI <bdi>{escape(row["doi"])}</bdi></small>'
            f'<div class="tools">{"".join(links)}</div>{note}{_attempts(row)}</article>')


def readable_files(files) -> bool:
    return any(name in files for name in ("article.pdf", "article.xml", "archive.xml", "archive.pdf",
                                          "author-manuscript.pdf"))


def _table(row: dict) -> dict:
    outcome, note = _outcome(row)
    pdf = "已取得" if "article.pdf" in row["files"] else (
        "未请求" if row.get("pdf", {}).get("status") == "not_requested" else "未取得")
    info = row.get("author_version", {})
    archive = row.get("archive", {})
    readable = readable_files(row["files"])
    return dict(zip(_COLUMNS, (row["number"], row["title"], row["year"], row["doi"], outcome,
                               row.get("platform", ""), _TYPES.get(row.get("article_type"), ""),
                               row.get("license_code", ""), pdf, note,
                               row.get("receipt", ""), landing(info.get("identifier")), author_note(info),
                               _archive_link(archive), archive_note(archive), "是" if readable else "否",
                               *_file_sources(row)), strict=True))


def write_report(directory: Path, summary: dict) -> None:
    rows, counts = summary["items"], summary["counts"]
    found = counts["matched"]
    platforms = _platform_table(summary.get("platforms") or platform_results(rows))
    groups = [("available", "出版版全文", [r for r in rows if r["status"] == "matched_pending_review"]),
              ("authors", "作者稿或存档", [r for r in rows if r["status"] == "unavailable" and _alternate(r)]),
              ("unavailable", "尚未取得", [r for r in rows if r["status"] == "unavailable"
                                       and not _alternate(r)]),
              ("pending", "尚未开始", [r for r in rows if r["status"] == "not_started"])]
    separate = (f'<p>另有 {counts["author_links"]} 条作者稿入口，其中 {counts["author_copies"]} 份已单独保存。'
                '作者稿未计入出版版。</p>' if counts.get("author_links") else "")
    if counts.get("archive_links"):
        separate += (f'<p>已核对 {counts["archive_links"]} 条存档入口，其中 {counts["archive_copies"]} 篇有存档正文。'
                     '存档未计入出版版。</p>')
    if counts.get("readable", 0) > found:
        separate += f'<p><strong>包含作者稿和存档，去重后共 {counts["readable"]} 篇能在本地阅读。</strong></p>'
    nav = "".join(f'<a href="#{key}">{title} {len(part)}</a>' for key, title, part in groups if part)
    sections = "".join(f'<h2 id="{key}">{title}</h2>' + "".join(_card(r) for r in part)
                       for key, title, part in groups if part)
    stopped = "已停止后续请求。 " if summary["stopped"] else ""
    page = f"""<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="referrer" content="no-referrer"><meta http-equiv="Content-Security-Policy"
content="default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'">
<title>开放全文 · 阅读清单</title><style>{_BASE_STYLE}{_TABLE_STYLE}{_OVERRIDES}</style></head>
<body><main><header><strong>公开文献检索　/　阅读清单</strong><a href="access.csv">表格清单 CSV</a></header>
<h1>{counts["selected"]} 篇中，{found} 篇有出版版全文</h1>
<p>{stopped}其中 {counts["pdf"]} 篇有 PDF。正文和配套 PDF 按一篇计，只有题录的未计入。</p>
{separate}
<p><small>阅读副本仍需人工核对。使用前请查看出版版本、撤稿和更正信息，并遵循原文许可。</small></p>
{platforms}<nav>{nav}</nav>{sections}
<footer><a href="summary.json">查看本次汇总</a></footer></main></body></html>"""
    _atomic_write_text(directory / "summary.json", json.dumps(summary, ensure_ascii=False, indent=2) + "\n")
    _write_csv(directory / "access.csv", (_table(row) for row in rows), _COLUMNS)
    _atomic_write_text(directory / "index.html", page)
