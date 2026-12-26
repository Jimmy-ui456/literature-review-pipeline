"""Create a local practice set. All titles, authors and identifiers are fictional."""
from __future__ import annotations

import argparse
import tempfile
from html import escape
from pathlib import Path

from .library_check import compare_files
from .outputs import _atomic_write_text
from .reference_export import REFERENCE_FILES, write_references

_SAMPLES = (
    {"title": "【示例 01】光纤传感器的温度读数", "authors": ["林, 晨", "周, 宁"],
     "journal": "光学测量示例", "year": "2025", "volume": "12", "issue": "3", "pages": "101-109",
     "publication_types": ["journal-article"], "doi": "10.0000/litsearch-demo-01"},
    {"title": "[Demo 02] Optical signals & noise at 10² Hz", "authors": ["de la Cruz, Elena", "Müller, Léa"],
     "journal": "Example Optical Letters", "year": "2024", "volume": "7", "issue": "2", "article_number": "e2048",
     "publication_types": ["journal-article"], "doi": "10.0000/litsearch-demo+02"},
    {"title": "【示例 03】光谱测量手册", "authors": ["Optics and Light Group,"],
     "publication_types": ["book"], "publisher": "光学示例出版社", "year": "2023", "doi": "10.0000/litsearch-demo-03"},
)


def _practice_ris(*, returned: bool) -> str:
    """Make a separate, fictional pair without changing the public export format."""
    fields = (
        ("" if returned else "本例记录光纤在不同温度下的读数。", ("光纤温度计", "信号采集")),
        ("This example compares noise readings at 10² Hz.",
         ("signal analysis",) if returned else ("signal analysis", "noise spectrum")),
        ("本例介绍光谱测量的步骤。", ("波长校准", "仪器设置") if returned else ("仪器设置", "波长校准")),
    )
    lines = []
    for row, (abstract, keywords) in zip(_SAMPLES, fields, strict=True):
        lines.append("TY  - " + ("BOOK" if "book" in row["publication_types"] else "JOUR"))
        lines.append("TI  - " + row["title"])
        lines.extend("AU  - " + author for author in row["authors"])
        lines.extend(("PY  - " + row["year"], "DO  - " + row["doi"]))
        if abstract:
            lines.append("AB  - " + abstract)
        lines.extend("KW  - " + term for term in keywords)
        lines.extend(("ER  - ", ""))
    return "\n".join(lines) + "\n"


def _search_practice(folder: Path) -> None:
    folder.mkdir()
    original, returned = folder / "before.ris", folder / "after.ris"
    _atomic_write_text(original, _practice_ris(returned=False))
    _atomic_write_text(returned, _practice_ris(returned=True))
    basic = compare_files(original, returned, folder / "basic")
    detailed = compare_files(original, returned, folder / "comparison", check_search_fields=True)
    fields = detailed["search_fields"]
    if (basic["counts"]["exact"], fields["compared_pairs"], fields["changed_pairs"],
            fields["abstract"]["only_original"], fields["keywords"]["changed"]) != (3, 3, 2, 1, 1):
        raise RuntimeError("练习中的摘要和关键词差异未按预期检出")


def _guide() -> str:
    items = "".join(f'<tr><td>{escape(row["title"])}</td>'
                    f'<td>{escape(" · ".join(row["authors"]))}</td>'
                    f'<td>{row["year"]}</td><td><code>{row["doi"]}</code></td></tr>' for row in _SAMPLES)
    return f"""<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'">
<title>文献管理软件 · 导入练习</title>
<style>
*{{box-sizing:border-box}}body{{margin:0;background:#f3f5f2;color:#173931;font:16px/1.6 system-ui,"Microsoft YaHei",sans-serif}}
main{{max-width:1130px;margin:auto;padding:42px 30px}}header,article,section{{border-radius:18px;padding:24px}}
header{{background:#143d36;color:#fff;padding:28px 32px}}small{{font-size:14px;color:#c5ead6}}
h1,h2,p{{margin:0 0 10px}}h1{{font-size:clamp(26px,3vw,34px)}}h2{{font-size:20px}}
header p{{color:#d5ebe5}}p:last-child{{margin:0}}.grid{{display:grid;grid-template-columns:1.2fr 1fr 1fr;gap:16px;margin:18px 0}}
article,section{{background:#fff;border:1px solid #d8e2dd}}article{{display:flex;flex-direction:column}}
article p{{flex:1;color:#365651;font-size:15px;margin-bottom:18px}}
article a{{display:block;text-align:center;border-radius:9px;background:#e6f4ee;padding:11px 14px;text-decoration:none}}
article:first-child{{border-color:#74a398}}article:first-child a{{background:#006859;color:white}}
a{{color:#006859;font-weight:650;text-underline-offset:4px}}a:hover{{text-decoration:underline}}a:focus-visible{{outline:3px solid #c56915}}
section{{margin:18px 0}}.table{{overflow:auto}}table{{border-collapse:collapse;width:100%;text-align:left;font-size:14px}}
th,td{{padding:11px 8px;border-bottom:1px solid #e1ebe5}}th{{color:#487069;font-weight:550}}
code{{font-size:13px;white-space:nowrap}}footer{{font-size:14px;color:#445f59}}
.alert{{border-left:5px solid #b77a28;background:#fffbef;color:#614116;padding:12px 16px;border-radius:8px;margin-top:16px}}
.pair{{display:grid;grid-template-columns:1fr 1fr;gap:12px;margin:15px 0}}
.pair a{{background:#edf6f2;padding:14px 18px;border-radius:10px;text-decoration:none}}.pair a:hover{{background:#dbede5}}
.pair span{{display:block;color:#365651;font-size:14px;font-weight:400;margin-top:4px}}
@media(max-width:790px){{.grid,.pair{{grid-template-columns:1fr}}main{{padding:18px 12px}}article,header,section{{padding:18px}}}}
</style></head><body><main>
<header><small>文献检索　/　离线练习</small><h1>用 3 条示例练习导入和核对</h1>
<p>可以直接看两份核对报告，也可以用自己的软件试导。所有书目和编号均为虚构，请勿引用。</p></header>
<section><h2>先试一试　摘要和关键词还在吗？</h2>
<p>两份报告用的是同一组文件。第 1 条丢了摘要，第 2 条少了一个关键词，第 3 条只调换了关键词顺序。</p>
<div class="pair">
<a href="search-fields/basic/library_check.html">只核对基本书目 →<span>3 条一致，尚未检查摘要和关键词。</span></a>
<a href="search-fields/comparison/library_check.html">同时核对摘要和书目关键词 →<span>2 条需要复核，关键词调换顺序不算丢失。</span></a></div>
<p>在“导回核对”中依次选 search-fields 里的 <a href="search-fields/before.ris" download>before.ris</a> 和 <a href="search-fields/after.ris" download>after.ris</a>，勾选“同时核对摘要和书目关键词”，点“核对书目”。</p>
</section>
<h2>在自己的软件里试导入</h2>
<p>先建一个空白测试库。以下三份文件包含相同的基本书目信息，按软件选一份即可。</p>
<div class="grid"><article><h2>EndNote</h2>
<p>打开 File → Import → File，选 sample.xml。Import Option 选 <b>EndNote Generated XML</b>。也可以改用 sample.ris，选 Reference Manager (RIS)。</p>
<a href="sample.xml" download>下载 EndNote XML</a></article>
<article><h2>Mendeley / Zotero / NoteExpress</h2><p>Mendeley 选 + Add new → Import library。Zotero 选“文件 → 导入”。NoteExpress 选“导入题录”，过滤器选 RIS。打开 sample.ris，编码选 UTF-8。</p>
<a href="sample.ris" download>下载通用 RIS</a></article>
<article><h2>JabRef</h2><p>在 JabRef 中直接打开 sample.bib。请核对第二条的重音字母和 DOI 中的加号。</p>
<a href="sample.bib" download>下载 BibTeX</a></article></div>
<section><h2>导入后，逐条对照</h2>
<div class="table"><table><thead><tr><th>题名</th><th>作者原始写法</th><th>年份</th><th>示例 DOI</th></tr></thead>
<tbody>{items}</tbody></table></div>
<p class="alert">第 1 条是期刊论文，卷 12、期 3、页码 101–109。第 2 条的 e2048 是文章编号。第 3 条是图书，机构作者应显示为一个整体。</p>
</section><section><h2>批量核对怎么办</h2>
<p>选中刚导入的 3 条，从文献管理软件重新导出为另一份书目。打开文献库助手的“导回核对”，第一栏选本页用过的 sample 文件，第二栏选重新导出的文件。请选择保存位置，点击“核对书目”。练习无需勾选 Word 临时引文。</p>
<a href="comparison/library_check.html">查看故意改了两处的练习报告 →</a></section>
<footer>练习只涉及书目。无需上传 PDF、登录个人账号或打开真实文献库。请保留整个示例目录。</footer>
</main></body></html>
"""


def run(out: Path) -> None:
    if out.exists() and (not out.is_dir() or any(out.iterdir())):
        raise ValueError("请为示例选择新的空目录")
    out.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=out) as scratch:
        temp = Path(scratch)
        write_references(temp, list(_SAMPLES))
        for name in REFERENCE_FILES:
            (temp / name).rename(out / ("sample" + Path(name).suffix))
        changed = [dict(_SAMPLES[0], authors=_SAMPLES[0]["authors"][::-1]),
                   dict(_SAMPLES[1], doi=_SAMPLES[1]["doi"].replace("+", "")), _SAMPLES[2]]
        write_references(temp, changed)
        comparison = compare_files(out / "sample.xml", temp / "review_references.ris", out / "comparison")
        counts = comparison["counts"]
        if (counts["exact"], counts["changed"], counts["unresolved"]) != (1, 1, 1):
            raise RuntimeError("练习中的两处改动没有全部检测到")
    _search_practice(out / "search-fields")
    _atomic_write_text(out / "index.html", _guide())


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="用三条虚构书目练习跨软件导入和核对。")
    parser.add_argument("--out-dir", type=Path, required=True)
    args = parser.parse_args(argv)
    run(args.out_dir)
    print((args.out_dir / "index.html").resolve())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
