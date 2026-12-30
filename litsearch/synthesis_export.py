"""Parallel reading copies. Only resolved, audited blocks may cite papers."""
from __future__ import annotations

import re
from collections import Counter
from copy import deepcopy
from pathlib import Path

from .article_ids import valid_pmid
from .citation_numbers import bibliography_heading
from .core import doi_url, norm_doi
from .outputs import _md_text
from .reference_export import _TEX, _Reference
from .synthesis_draft import Block, has_citation

_WORD_DOI = re.compile(r"10\.\d{4,9}/[^\s;,，；\[\]<>]+", re.I)
_SAFE_XML = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ufffe\uffff]")
_HEADING_BRACKETS = str.maketrans("[]［］", "〔〕〔〕")


def _clean(value: str) -> str:
    return " ".join(_SAFE_XML.sub(" ", value).split())


def _tex(value: str) -> str:
    return _clean(value).translate(_TEX)


def _tex_heading(value: str) -> str:
    # Preserve the break opportunity even when the heading font lacks U+200B.
    return _tex(value).replace("\u200b", r"\allowbreak{}")


def _tex_doi(doi: str) -> str:
    """Keep short DOIs intact and let long ones wrap within the bibliography."""
    # With the 11pt layout, 34 full-width characters fit on a line. Aim for
    # 24 per chunk and leave room to move a break past a run of hyphens.
    # PDF readers may drop a line-final hyphen and TeX combines adjacent ones.
    chunks = []
    start = 0
    while len(doi) - start > 34:
        end = start + 24
        while end < start + 34 and doi[end - 1] == "-":
            end += 1
        chunks.append(doi[start:end])
        start = end
    chunks.append(doi[start:])
    return r"\allowbreak{}".join(r"\mbox{" + re.sub("-(?=-)", "-{}", _tex(c)) + "}" for c in chunks)


def _heading(value: str) -> str:
    """Do not let a heading supply a citation or terminate the existing citation scanners."""
    value = _clean(value)
    if has_citation(value):
        value = value.translate(_HEADING_BRACKETS)
    if bibliography_heading(value):
        value = "正文 · " + value
    return value


def _word_doi(paper: dict) -> str:
    doi = norm_doi(paper["doi"])
    return doi if _WORD_DOI.fullmatch(doi) and doi.isascii() else ""


def _cite(papers: list[dict]) -> str:
    # Keep the same explicit DOI syntax as the existing Word citation scanner.
    # Never insert a guessed DOI, a fake field, or a numeric placeholder.
    dois, others = [], []
    for paper in papers:
        if doi := _word_doi(paper):
            dois.append(doi)
        elif valid_pmid(paper["pmid"]):
            others.append("[PMID " + paper["pmid"] + "]")
        elif doi := norm_doi(paper["doi"]):
            # Encode brackets reversibly. Keep the closing punctuation
            # outside the URL when readers extract it from plain text.
            display = doi_url(doi) + " " if any(c in doi for c in "[]［］") else doi
            others.append("（请手动核对 DOI " + display + "）")
        else:
            raise ValueError("核对稿引用缺少有效 DOI 或 PMID")
    return (" [" + "; ".join(dois) + "]" if dois else "") + "".join(" " + s for s in others)


def _word(path: Path, title: str, note: str, body: list[tuple[str, str]]) -> bool:
    try:
        from docx import Document
        from docx.oxml.ns import qn
        from docx.shared import Inches, Pt, RGBColor
    except ImportError:
        return False
    document = Document()
    # Word limits the metadata property to 255 characters. The visible title
    # is the complete user-supplied heading.
    document.core_properties.title = title[:255]
    document.core_properties.author = ""
    page = document.sections[0]
    page.page_width, page.page_height = Inches(8.5), Inches(11)
    page.left_margin = page.right_margin = Inches(1)
    page.top_margin = page.bottom_margin = Inches(.9)
    for name, size in (("Normal", 11), ("Title", 20), ("Heading 1", 15)):
        style = document.styles[name]
        style.font.name = "Calibri"
        style.font.size = Pt(size)
        style.font.color.rgb = RGBColor(0, 0, 0)
        style.font.bold = name != "Normal"
        style.font.underline = False
        fonts = style.element.get_or_add_rPr().rFonts
        for key in ("asciiTheme", "hAnsiTheme", "eastAsiaTheme"):
            fonts.attrib.pop(qn("w:" + key), None)
        fonts.set(qn("w:eastAsia"), "宋体" if name == "Normal" else "微软雅黑")
        style.paragraph_format.space_after = Pt(8)
        style.paragraph_format.line_spacing = 1.4 if name == "Normal" else 1.15
        for border in style.element.findall(".//" + qn("w:pBdr")):
            border.getparent().remove(border)
    document.add_paragraph(title, "Title")
    document.add_paragraph(note)
    # Resolve each paragraph style in this document. Keep blank templates only,
    # so no text or references can carry over from a previous paragraph.
    templates = {}
    element = document.element.body
    section = element.sectPr
    append = section.addprevious if section is not None else element.append
    text_tag = qn("w:t")
    for style, text in body:
        if style not in templates:
            template = document.add_paragraph()
            template.style = style
            blank = template._p
            element.remove(blank)
            with_text = deepcopy(blank)
            with_text.add_r().add_t("")
            templates[style] = blank, with_text
        blank, with_text = templates[style]
        # _clean leaves a single text run with no tabs, breaks or edge spaces.
        if cleaned := _clean(text):
            paragraph = deepcopy(with_text)
            next(paragraph.iter(text_tag)).text = cleaned
        else:
            paragraph = deepcopy(blank)
        append(paragraph)
    document.save(str(path))
    return True


def write_manuscript(folder: Path, title: str, blocks: list[Block]) -> dict:
    title = _heading(title)
    usable = sum(b.exportable for b in blocks)
    result = {"exported_points": usable, "cited_papers": 0, "manual_citations": 0, "word": False}
    if not usable:
        return result
    note = f"核对稿共 {len(blocks)} 个问题，本版列出其中 {usable} 个。引用和论证仍需对照原文核实。"
    manual = {r.key for b in blocks if b.exportable for r in b.item.linked if not _word_doi(r.paper)}
    result["manual_citations"] = len(manual)
    if manual:
        note += f"另有 {len(manual)} 篇需手动核对标识符，无法直接按 DOI 转换为动态引文。"
    md = ["# " + _md_text(title), "", "> " + note, ""]
    body = []
    tex = [r"\documentclass[UTF8,11pt]{ctexart}", r"\usepackage[margin=25mm]{geometry}",
           # Some XeTeX builds omit the default Fandol fonts' Unicode maps.
           # Use the mapped pair when available, leaving ctex in charge elsewhere.
           r"\ifdefined\XeTeXversion",
           r"  \IfFontExistsTF{SimSun}{%",
           r"    \IfFontExistsTF{SimHei}{\setCJKmainfont[BoldFont=SimHei]{SimSun}}{}%",
           r"  }{}",
           r"\fi",
           r"\setlength{\emergencystretch}{3em}", r"\pagestyle{plain}", r"\begin{document}",
           r"\section*{" + _tex_heading(title) + "}", note, ""]
    references: dict[str, _Reference] = {}
    seen = Counter()
    last = None
    for block in blocks:
        name = block.item.spec["section"]
        if name != last:
            last = name
            section = _heading(name)
            md.extend(["## " + _md_text(section), ""])
            body.append(("Heading 1", section))
            tex.extend([r"\subsection*{" + _tex_heading(section) + "}", ""])
        if not block.exportable:
            pending = "〔待补证据或核对表述 · " + block.item.uid + "〕"
            md.extend([_md_text(pending), ""])
            body.append(("Normal", pending))
            tex.extend([_tex(pending), ""])
            continue
        for sentence in block.sentences:
            papers = {ref.key: ref.paper for ref in sentence.refs}
            for key, paper in papers.items():
                if key not in references:
                    references[key] = _Reference.from_approved(paper, seen)
            citation = _cite(list(papers.values()))
            text = _clean(sentence.text)
            md.extend([_md_text(text + citation), ""])
            body.append(("Normal", text + citation))
            keys = ",".join(references[key].key for key in papers)
            tex.extend([_tex(text) + r"\cite{" + keys + "}", ""])
    tex.append(r"\begin{thebibliography}{" + str(len(references)) + "}")
    tex.append(r"\raggedright")
    for entry in references.values():
        parts = [v for v in (", ".join(a for a, _ in entry.names), entry.title, entry.container,
                             entry.year, entry.doi or "PMID " + entry.pmid) if v]
        description = " ".join(v if v.endswith((".", "。", "?", "？", "!", "！")) else v + "."
                               for v in parts[:-1])
        identifier = _tex_doi(entry.doi) if entry.doi else _tex(parts[-1])
        tex.append(r"\bibitem{" + entry.key + "} " + _tex(description) + " " + identifier)
    tex.extend([r"\end{thebibliography}", r"\end{document}", ""])
    (folder / "manuscript.md").write_text("\n".join(md), encoding="utf-8")
    (folder / "manuscript.tex").write_text("\n".join(tex), encoding="utf-8")
    (folder / "cited.bib").write_text("".join(entry.bibtex() for entry in references.values()), encoding="utf-8")
    result["cited_papers"] = len(references)
    result["word"] = _word(folder / "manuscript.docx", title, note, body)
    return result
