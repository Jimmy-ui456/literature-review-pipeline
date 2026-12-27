"""Offline article tables, with no EndNote parsing or XML network access."""
import base64
import hashlib
import importlib.util
import io
import json
import re
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from litsearch.document_parse import DocumentBytes, Options, ParseError, parse_document


def article(tables, *, dtype="", extra=""):
    meta = ('<front><article-meta><article-id pub-id-type="doi">10.5555/sample.002</article-id>'
            '<article-id pub-id-type="pmcid">PMC1234567</article-id>'
            '<title-group><article-title>Panel &amp; film</article-title></title-group></article-meta></front>')
    return (dtype + '<article>' + meta + extra + tables + '</article>').encode("utf-8")


def wrap(rows, *, name="t1", label="表 1", title="Labelled readings"):
    return (f'<table-wrap id="{name}"><label>{label}</label><caption><title>{title}</title></caption>'
            f'<table>{rows}</table><table-wrap-foot><fn><p><sup>3</sup> See note.</p></fn></table-wrap-foot>'
            '</table-wrap>')


ROWS = ('<thead><tr><th rowspan="2">Panel</th><th colspan="2">Signal</th></tr>'
        '<tr><th>Count</th><th>Offset</th></tr></thead>'
        '<tbody><tr><td>H<sub>2</sub>O</td><td>3 <sup>3</sup></td><td>-0.040</td></tr>'
        '<tr><td>Two<break/>lines</td><td>33</td><td></td></tr></tbody>')
DOC = article("<body><sec>" + wrap(ROWS) + "</sec></body>",
              dtype='<!DOCTYPE article PUBLIC "-//NLM//DTD JATS//EN" "https://example.invalid/archive.dtd">')


class ArticleTableTests(unittest.TestCase):
    @staticmethod
    def parse(data=DOC, **opts):
        return parse_document(DocumentBytes(data, ".nxml"), Options(**opts))

    def test_cell_footnotes_follow_explicit_ids_not_marker_text_or_equal_values(self):
        rows = ('<thead><tr><th>Model</th><th>Score<xref ref-type="table-fn" rid="unit">a</xref></th>'
                '</tr></thead><tbody><tr><td>A<sup><xref ref-type="table-fn" rid="split">a</xref></sup>'
                '</td><td>91.2%</td></tr><tr><td>B</td><td>91.2%<xref ref-type="fn" rid="split"/>'
                '<xref ref-type="bibr" rid="unit">3</xref></td></tr></tbody>')
        foot = ('<fn id="split"><label>a</label><p>Validation split only.</p><p>Run 2.</p></fn>'
                '<fn id="unit"><label>a</label><p>Percent.</p></fn>')
        raw = article(wrap(rows).replace('<fn><p><sup>3</sup> See note.</p></fn>', foot))
        out = io.BytesIO()
        report = parse_document(DocumentBytes(raw, ".xml"), Options(), html_review=out)
        table, = report["tables"]
        cells = table["cells"]
        self.assertEqual(cells[1]["footnote_refs"], [{"rid": "unit", "lines": [4, 5]}])
        self.assertEqual(cells[2]["footnote_refs"], [{"rid": "split", "lines": [1, 3]}])
        self.assertEqual(cells[5]["footnote_refs"], cells[2]["footnote_refs"])
        self.assertNotIn("footnote_refs", cells[3])
        self.assertNotIn("footnote_refs", cells[4])
        self.assertEqual(cells[3]["raw_text"], "91.2%")
        self.assertEqual(cells[2]["status"], "unresolved")
        self.assertIn("check_jats_superscript", cells[2]["review_flags"])
        group, = json.loads(re.search(rb'<script type="application/json" id="data">(.*?)</script>',
                                     out.getvalue(), re.S)[1])["groups"]
        self.assertEqual(group["footnotes"].splitlines(), ["a", "Validation split only.", "Run 2.", "a", "Percent."])
        self.assertEqual(group["cells"][2]["footnote_refs"], cells[2]["footnote_refs"])
        self.assertNotIn("footnote_refs", group["cells"][3])
        self.assertEqual(out.getvalue().count(b"Validation split only."), 1)

    def test_merge_across_distinct_headings_retains_each_heading_and_the_full_span(self):
        rows = ('<thead><tr><th rowspan="2">Site</th><th colspan="2">Score</th></tr>'
                '<tr><th>Left</th><th>Right</th></tr></thead>'
                '<tbody><tr><td>North</td><td colspan="2" rowspan="2">0.74</td></tr>'
                '<tr><td>South</td></tr></tbody>')
        out = io.BytesIO()
        parse_document(DocumentBytes(article(wrap(rows)), ".xml"), Options(), html_review=out)
        html = out.getvalue()
        group, = json.loads(re.search(rb'<script type="application/json" id="data">(.*?)</script>',
                                     html, re.S)[1])["groups"]
        self.assertEqual(group["headers"], [1, 2])
        cells = {(c["r"], c["c"]): c for c in group["cells"]}
        self.assertEqual([cells[p]["value"] for p in ((2, 2), (2, 3), (3, 1), (4, 1))],
                         ["Left", "Right", "North", "South"])
        merged = cells[3, 2]
        self.assertEqual((merged["value"], merged["rows"], merged["cols"]), ("0.74", 2, 2))
        self.assertEqual(len(cells), 7)
        script = re.search(rb"<script>(.*?)</script>", html, re.S)[1]
        self.assertIn(b"sha256-" + base64.b64encode(hashlib.sha256(script).digest()), html)
        self.assertIn("起始列表头".encode(), script)
        self.assertIn("起始行首格".encode(), script)
        self.assertIn("多行共用首格".encode(), script)
        self.assertNotIn(b"drawImage(", script)

    def test_cross_table_lookup_uses_the_existing_display_cells_without_a_second_index(self):
        first = wrap('<tr><td>−0.50</td><td>0.50</td><td>0.50<sup>a</sup></td></tr>')
        second = wrap('<tr><td>0.50</td><td colspan="2">0.50%</td></tr>'
                      '<tr><td>Blank</td><td></td></tr>', name="t2", label="表 2")
        out = io.BytesIO()
        parse_document(DocumentBytes(article(first + second), ".xml"), Options(), html_review=out)
        html = out.getvalue()
        self.assertEqual(html.count(b'id="lookup"'), 1)
        self.assertIn(b'id="found" role="status"', html)
        self.assertIn("缺格和空白的提示不参与匹配".encode(), html)
        groups = json.loads(re.search(rb'<script type="application/json" id="data">(.*?)</script>',
                                      html, re.S)[1])["groups"]
        self.assertEqual([[c["value"] for c in g["cells"]] for g in groups],
                         [["−0.50", "0.50", "0.50〔上标 a〕"], ["0.50", "0.50%", "Blank", "", None]])
        self.assertEqual(html.count(b"0.50"), 5)
        self.assertNotIn(b"@LOOKUP@", html)

    def test_ambiguous_missing_and_cross_table_footnotes_never_resolve_by_position(self):
        rows = ('<tr><td>One<xref ref-type="table-fn" rid="shared">1</xref>'
                '<xref ref-type="table-fn" rid="away">1</xref>'
                '<xref ref-type="table-fn" rid="missing">1</xref></td>'
                '<td>Two<xref ref-type="bibr" rid="shared">1</xref></td></tr>')
        a = wrap(rows).replace('<fn>', '<fn id="shared">')
        b = wrap('<tr><td>Other</td></tr>', name="t2").replace('<fn>', '<fn id="away">')
        tables = self.parse(article(a + b, extra='<p id="shared">Another use of this ID</p>'))["tables"]
        one, two = tables[0]["cells"]
        self.assertEqual(one["footnote_refs"], [{"rid": "shared"}, {"rid": "away"}, {"rid": "missing"}])
        self.assertNotIn("footnote_refs", two)
        self.assertIn("check_jats_reference", one["review_flags"])

    def test_footnotes_do_not_link_unsupported_content_or_treat_long_rids_as_text(self):
        rows = ('<tr><td>5<xref ref-type="table-fn" rid="f1">x</xref></td>'
                '<td>6<xref ref-type="table-fn" rid="a b">a</xref></td>'
                '<td>7<xref ref-type="table-fn" rid="' + 'Z' * 1024 + '">x</xref></td></tr>')
        raw = article(wrap(rows).replace('<fn><p><sup>3</sup> See note.</p></fn>',
                                         '<fn id="f1"><p><unknown>missing</unknown></p></fn>'))
        table, = self.parse(raw)["tables"]
        a, b, c = table["cells"]
        self.assertEqual(a["footnote_refs"], [{"rid": "f1"}])
        self.assertEqual(b["footnote_refs"], [{"rid": ""}])
        self.assertEqual(c["footnote_refs"], [{"rid": ""}])
        self.assertIn("未能展开", table["notes"][0]["raw_text"])

    def test_footnote_line_ranges_count_whole_blocks_without_copying_or_executing_text(self):
        rows = ('<tr><td><xref ref-type="table-fn" rid="f2">2</xref>'
                '<xref ref-type="table-fn" rid="f2">2</xref></td>'
                '<td><xref ref-type="fn" rid="f1">1</xref></td></tr>')
        foot = ('<table-wrap-foot><p>Read with care.<break/>General note.</p></table-wrap-foot>'
                '<table-wrap-foot><fn-group><fn id="f1"><label>1</label></fn><fn id="f2">'
                '<label>2</label><p>Run 🔎<break/>x &lt;/script&gt;&lt;img&gt;</p></fn></fn-group></table-wrap-foot>')
        raw = article('<table-wrap><table>' + rows + '</table>' + foot + '</table-wrap>')
        out = io.BytesIO()
        result = parse_document(DocumentBytes(raw, ".xml"), Options(), html_review=out)
        table, = result["tables"]
        first, second = table["cells"]
        self.assertEqual(first["footnote_refs"], [{"rid": "f2", "lines": [4, 6]}])
        self.assertEqual(second["footnote_refs"], [{"rid": "f1"}])
        notes = "\n".join(item["raw_text"] for item in table["notes"])
        self.assertEqual(notes.splitlines()[3:], ["2", "Run 🔎", "x </script><img>"])
        self.assertNotIn(b"</script><img>", out.getvalue())
        self.assertNotIn(b"@XML_NOTES@", out.getvalue())

    def test_duplicate_ids_inside_other_tables_and_mixed_footers_stay_unresolved(self):
        rows = ('<tr><td><xref ref-type="table-fn" rid="f1">1</xref></td>'
                '<td><xref ref-type="table-fn" rid="f2">2</xref></td></tr>')
        foot = ('<table-wrap-foot><fn id="f1"><p>First</p></fn></table-wrap-foot>'
                '<table-wrap-foot>Other<fn id="f2"><p>Second</p></fn></table-wrap-foot>')
        raw = article('<table-wrap><table>' + rows + '</table>' + foot + '</table-wrap>'
                      + wrap('<tr><td>More</td></tr>').replace('<fn>', '<fn id="f1">'))
        first, second = self.parse(raw)["tables"][0]["cells"]
        self.assertEqual(first["footnote_refs"], [{"rid": "f1"}])
        self.assertEqual(second["footnote_refs"], [{"rid": "f2"}])

    def test_viewer_keeps_only_unambiguous_explicit_row_headings_for_neighboring_clues(self):
        row_label = '<th scope="row">A<xref ref-type="table-fn" rid="split">1</xref></th>'
        data = ('<tr><td>Group</td>' + row_label + '<td>91.2%</td></tr>'
                '<tr>' + row_label + '<th scope="row">B</th><td>91.2%</td></tr>'
                '<tr><td>Group</td>' + row_label.replace('<th ', '<th rowspan="2" ') + '<td>91.2%</td></tr>'
                '<tr><td>Other</td><td>91.2%</td></tr>')
        raw = article(wrap(data).replace('<fn>', '<fn id="split">'))
        out = io.BytesIO()
        parse_document(DocumentBytes(raw, ".xml"), Options(), html_review=out)
        group, = json.loads(re.search(rb'<script type="application/json" id="data">(.*?)</script>',
                                     out.getvalue(), re.S)[1])["groups"]
        self.assertEqual(group["rowHeads"], {"1": 2, "2": 0, "3": 0, "4": 0})
        self.assertFalse(any(c.get("footnote_refs") for c in group["cells"] if c["value"] == "91.2%"))

    def test_plain_and_inline_cells_keep_identical_line_and_display_boundaries(self):
        from xml.etree import ElementTree as ET
        from litsearch.jats_tables import _content

        for text in ("", "   \n  ", "\u00a0 A   B \n \n C\t  D", "9  〔上标 2〕", "A \u2028 0.25%"):
            with self.subTest(text=text):
                plain = ET.fromstring(f"<td>{text}</td>")
                marked = ET.fromstring(f"<th><bold>{text}</bold></th>")
                self.assertEqual(_content(plain), _content(marked))

    def test_reads_publisher_grid_without_flattening_superscripts_or_loading_dtd(self):
        with patch("socket.socket", side_effect=AssertionError("offline")):
            report = self.parse()
        self.assertEqual(report["source"]["sha256"], hashlib.sha256(DOC).hexdigest())
        self.assertEqual(report["jats"]["doi"], "10.5555/sample.002")
        self.assertEqual(report["jats"]["title"], "Panel & film")
        table, = report["tables"]
        self.assertEqual(table["method"], "jats_explicit_spans")
        self.assertEqual((table["source_id"], table["source_label"]), ("t1", "表 1"))
        self.assertIn("Labelled readings", table["caption"]["raw_text"])
        self.assertIn("See note", table["notes"][0]["raw_text"])
        self.assertEqual(table["header_rows"], [0, 1])
        self.assertEqual(table["raw_matrix"][:2], [["Panel", "Signal", None], [None, "Count", "Offset"]])
        self.assertEqual(table["grid"][0][0], table["grid"][1][0])
        self.assertEqual(table["grid"][0][1], table["grid"][0][2])
        self.assertEqual(table["raw_matrix"][3], ["Two\nlines", "33", ""])
        counts = {c["row"]: c for c in table["cells"] if c["column"] == 1}
        self.assertEqual(counts[2]["review_text"], "3〔上标 3〕")
        self.assertIn("check_jats_superscript", counts[2]["review_flags"])
        self.assertNotIn("review_text", counts[3])
        self.assertEqual(report["ai_status"], "pending")
        self.assertEqual(report["science_approval"], "none")
        self.assertIsNone(report["human_review"])

    def test_floats_missing_images_and_incomplete_rows_remain_visible(self):
        xml = article('<body><table-wrap id="image"><label>图表 A</label><graphic/></table-wrap></body>'
                      '<floats-group>' + wrap('<tr><th>P</th><th>Q</th></tr><tr><td>5</td></tr>') + '</floats-group>')
        report = self.parse(xml)
        self.assertEqual(report["status"], "partial")
        rejected, result = report["tables"]
        self.assertEqual(rejected["cells"], [])
        self.assertEqual(rejected["failure_reason"], "jats_no_grid")
        self.assertEqual(result["raw_matrix"][-1], ["5", None])
        self.assertEqual(result["grid"][-1][1], None)
        self.assertEqual(len(result["cells"]), 3)

    @unittest.skipUnless(importlib.util.find_spec("openpyxl"), "Excel extra")
    def test_desktop_reviews_xml_without_ocr_or_page_and_rejects_library_xml(self):
        from litsearch.library_actions import preview_table, review_table
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "全文.NXML"
            path.write_bytes(DOC)
            with patch("litsearch.library_actions._desktop_tesseract", side_effect=AssertionError("no OCR")):
                result = review_table(str(path), "", tmp)
            self.assertIn("1 张表", result.message)
            self.assertNotIn("页", result.message)
            self.assertTrue(result.attention)
            self.assertTrue(result.report.is_file())
            data = json.loads(result.report.with_name("document.json").read_bytes())
            self.assertEqual(data["options"]["ocr"], "off")
            self.assertEqual(data["tables"][0]["source_label"], "表 1")
            for option in ({"mode": "area"}, {"mode": "deskew"}, {"tessdata_dir": "ignored"}):
                with self.assertRaisesRegex(ValueError, "全文 XML"):
                    review_table(str(path), "1", tmp, **option)
            with self.assertRaisesRegex(ValueError, "全文 XML"):
                review_table(str(path), "2", tmp)
            with self.assertRaises(ValueError):
                preview_table(str(path), "1", tmp)
            path.write_bytes(b"<xml><records/></xml>")
            with self.assertRaisesRegex(ValueError, "EndNote"):
                review_table(str(path), "", tmp)
            self.assertEqual(len(list(Path(tmp).glob("table-*"))), 1)

    def test_unknown_inline_content_does_not_glue_digits_together(self):
        doc = article(wrap('<tr><td>3<inline-graphic/>4</td><td><xref rid="z"/></td>'
                           '<td>21<sup>2</sup></td></tr>'))
        report = self.parse(doc)
        a, b, c = report["tables"][0]["cells"]
        for cell in (a, b):
            self.assertEqual(cell["status"], "unresolved")
            self.assertIn("check_jats_content", cell["review_flags"])
            self.assertNotIn("34", cell.get("review_text", cell["raw_text"]))
        self.assertEqual(c["review_text"], "21〔上标 2〕")

    def test_inline_reference_is_not_appended_to_a_number_or_counted_twice(self):
        doc = article(wrap('<tr><td>3<xref ref-type="table-fn" rid="f">3</xref></td>'
                           '<td>7<xref rid="f"><sup>1</sup></xref></td><td>33</td></tr>'))
        a, b, c = self.parse(doc)["tables"][0]["cells"]
        self.assertEqual(a["raw_text"], c["raw_text"])
        self.assertEqual(a["review_text"], "3〔引用 3〕")
        self.assertIn("check_jats_reference", a["review_flags"])
        self.assertEqual(b["review_text"], "7〔上标 1〕")
        self.assertNotIn("review_text", c)

    def test_empty_typed_xref_preserves_visible_values_and_marks_unverified_identifiers(self):
        doc = article(wrap('<tr><td>0.012<xref ref-type="bibr" rid="ref3"/>; 0.043'
                           '<xref ref-type="bibr" rid="ref5"/></td>'
                           '<td>Yield<xref ref-type="table-fn" rid="f1"/></td>'
                           '<td>3<xref ref-type="bibr" rid="ref2"/>4</td>'
                           '<td>5<xref ref-type="bibr" rid="file:///private"/>7</td></tr>'))
        a, b, c, d = self.parse(doc)["tables"][0]["cells"]
        self.assertEqual(a["raw_text"], "0.012; 0.043")
        self.assertEqual(a["review_text"], "0.012〔文献标识 ref3〕; 0.043〔文献标识 ref5〕")
        self.assertEqual(b["review_text"], "Yield〔脚注标识 f1〕")
        self.assertNotIn("34", c["raw_text"])
        self.assertEqual(c["review_text"], "3〔文献标识 ref2〕4")
        for cell in (a, b, c):
            self.assertIn("check_jats_reference", cell["review_flags"])
            self.assertEqual(cell["status"], "unresolved")
        self.assertIn("check_jats_content", d["review_flags"])
        self.assertNotIn("private", d["review_text"])

    def test_math_scripts_keep_structure_only_when_one_explicit_mathml_version(self):
        def formula(src):
            return ('<inline-formula><alternatives><graphic/>'
                    '<math xmlns="http://www.w3.org/1998/Math/MathML">' + src +
                    '</math></alternatives></inline-formula>')

        x = '<mi>x</mi>'
        nested = '<msup>' + x + '<mrow><msub><mi>A</mi><mi>i</mi></msub><mi>B</mi></mrow></msup>'
        report = self.parse(article(wrap('<tr><th>' + formula(nested) + '</th></tr>')))
        cell, = report["tables"][0]["cells"]
        self.assertEqual(cell["raw_text"], "xAiB")
        self.assertEqual(cell["review_text"], "〔公式 x^{A_{i}B}〕")
        self.assertIn("check_jats_formula", cell["review_flags"])
        self.assertEqual(cell["status"], "unresolved")
        for text in ('<msup>' + x + '</msup>', '<mfrac>' + x + x + '</mfrac>',
                     '<msub>' + x + x + x + '</msub>', x + '<annotation>3</annotation>', '<mn/>'):
            doc = article(wrap('<tr><td>3' + formula(text) + '4</td></tr>'))
            cell, = self.parse(doc)["tables"][0]["cells"]
            self.assertIn("check_jats_content", cell["review_flags"])
            self.assertNotIn("34", cell["raw_text"])

    def test_two_scripts_on_one_math_symbol_survive_as_distinct_levels(self):
        expr = ('<inline-formula><math xmlns="http://www.w3.org/1998/Math/MathML"><msubsup>'
                '<mi>K</mi><mi>i</mi><mrow><mi>est</mi></mrow>'
                '</msubsup></math></inline-formula>')
        cell, = self.parse(article(wrap('<tr><td>' + expr + ' (mM)</td></tr>')))["tables"][0]["cells"]
        self.assertEqual(cell["raw_text"], "Kiest (mM)")
        self.assertEqual(cell["review_text"], "〔公式 K_{i}^{est}〕 (mM)")
        self.assertEqual(cell["status"], "unresolved")
        self.assertEqual(cell["review_flags"], ["check_jats_formula"])

    def test_simple_tex_label_and_surrounding_words_visible_as_inert_text(self):
        def formula(src):
            return ('<inline-formula><tex-math>\\documentclass[12pt]{minimal}\n'
                    '\\usepackage{amsmath} \\setlength{\\oddsidemargin}{-42pt}\n'
                    '\\begin{document}$$' + src + '$$\\end{document}</tex-math></inline-formula>')

        xml = article(wrap('<tr><th>Sample ' + formula(r"\:{t}_{v}\:\left(\mu\:m\right)") +
                           '</th><th>Coefficient (' + formula(r"\gamma") + ')</th></tr>'))
        report = self.parse(xml)
        a, b = report["tables"][0]["cells"]
        self.assertIn(r"\documentclass", a["raw_text"])
        self.assertEqual(a["review_text"], "Sample 〔TeX {t}_{v} (μ m)〕")
        self.assertEqual(b["review_text"], "Coefficient (〔TeX γ〕)")
        for cell in (a, b):
            self.assertIn("check_jats_tex", cell["review_flags"])
            self.assertEqual(cell["status"], "unresolved")
        from litsearch.table_viewer import _groups
        group, = _groups(report)
        self.assertNotIn("documentclass", str(group))
        self.assertIn("Coefficient (〔TeX γ〕)", str(group))
        for bad in (r"\input{unknown}", r"\newcommand{b}{D}", r"\gammaExtra", "A}B{", "x^{",
                    "x^{9}}", "a$$b", r"\left(abc", r"2\frac{a}{b}", "x" * 1025):
            with self.subTest(bad=bad):
                test = article(wrap('<tr><td>3' + formula(bad) + '4</td></tr>'))
                cell, = self.parse(test)["tables"][0]["cells"]
                self.assertEqual(cell["review_flags"], ["check_jats_content"])
                self.assertEqual(cell["raw_text"], "")

    def test_isolated_marks_are_visible_only_as_unresolved_source_notation(self):
        from litsearch.table_crosscheck import _check
        from litsearch.table_viewer import _groups

        def tex(command):
            return (r'<inline-formula><tex-math>\documentclass{minimal}\begin{document}$$'
                    + command + r'$$\end{document}</tex-math></inline-formula>')

        def math(token):
            return ('<math xmlns="http://www.w3.org/1998/Math/MathML" display="inline">'
                    '<mrow>' + token + '</mrow></math>')

        sources = [tex(r"\checkmark"), tex(r"\times"), math("<mi>✓</mi>"), math("<mo>×</mo>")]
        marks = [r"〔TeX \checkmark〕", r"〔TeX \times〕", "〔MathML ✓〕", "〔MathML ×〕"]
        rows = "<tr>" + "".join(f"<td> {source} </td>" for source in sources) + "</tr>"
        report = self.parse(article(wrap(rows)))
        table, = report["tables"]
        self.assertEqual([c["review_text"] for c in table["cells"]], marks)
        self.assertEqual([c["value"] for c in next(_groups(report))["cells"]], marks)
        self.assertIn("jats_content", [issue["layer"] for issue in report["pages"][0]["errors"]])
        for cell in table["cells"]:
            self.assertEqual(cell["raw_text"], "")
            self.assertEqual(cell["review_flags"], ["check_jats_content"])
            self.assertEqual(cell["status"], "unresolved")
            self.assertEqual(_check({"raw_text": cell["review_text"]}, cell), "unresolved")

        expression = self.parse(article(wrap("<tr><td>" + tex(r"\times 3") + "</td></tr>")))
        normal, = expression["tables"][0]["cells"]
        self.assertEqual(normal["review_text"], "〔TeX × 3〕")
        self.assertEqual(normal["review_flags"], ["check_jats_tex"])
        self.assertIn(r"\times 3", normal["raw_text"])

        variants = ["1" + sources[0] + "2", sources[0] + "t", sources[0] + sources[1],
                    "<bold>" + sources[0] + "</bold>", tex(r"\checkmarkExtra"), tex(r"\input{secret}"),
                    tex(r"\times \unknown"), tex(r"\times").replace(r"\begin", r"\def\a{b}\begin"),
                    tex(r"\times").replace("<tex-math>", '<tex-math alttext="other">'),
                    "1" + sources[2], sources[2] + "3", math("<mi>✓</mi><mi>✓</mi>"),
                    math("<mi>✓</mi>text"), math("<mi>4</mi>"), math('<mi style="x">✓</mi>'),
                    sources[3].replace("MathML", "unrelated"), sources[3].replace("<mrow>", "x<mrow>")]
        bad = self.parse(article(wrap("<tr>" + "".join(f"<td>{s}</td>" for s in variants) + "</tr>")))
        for cell in bad["tables"][0]["cells"]:
            self.assertEqual(cell["review_text"], "〔原文含未能展开的内容，请核对原表〕")
            self.assertEqual(cell["raw_text"], "")
            self.assertEqual(cell["review_flags"], ["check_jats_content"])

    def test_cells_keep_word_and_line_boundaries_with_or_without_markup(self):
        row = ("<tr><td> 7 \t mg\n</td><td> A \t B \n\n C\u2028D </td>"
               "<td><italic> A </italic> B <break/> C <break/> D </td><td> \t </td></tr>")
        cells = self.parse(article(wrap(row)))["tables"][0]["cells"]
        self.assertEqual([c["raw_text"] for c in cells], ["7 mg", "A B\nC\nD", "A B\nC\nD", ""])

    def test_hidden_references_cannot_join_numbers_across_nested_inline_tags(self):
        ref = '<xref ref-type="bibr" rid="r3"/>'
        fragments = ['3' + ref + '.4', '3<bold>' + ref + '</bold><italic>4</italic>',
                     '3' + ref + '<bold>4</bold>', '3' + ref + ',4', '3.' + ref + '4']
        report = self.parse(article(wrap('<tr>' + ''.join('<td>' + frag + '</td>' for frag in fragments)
                                         + '<td>3<sup>2' + ref + '4</sup></td></tr>')))
        *cells, ambiguous = report["tables"][0]["cells"]
        for cell in cells:
            self.assertNotRegex(cell["raw_text"], r"3[.,]?4")
            self.assertIn("〔文献标识 r3〕", cell["review_text"])
            self.assertIn("check_jats_reference", cell["review_flags"])
        self.assertIn("check_jats_content", ambiguous["review_flags"])
        self.assertNotIn("24", ambiguous["raw_text"])

    def test_late_section_titles_do_not_become_column_names_for_all_following_rows(self):
        data = ('<thead><tr><th>Level</th><th>Size</th></tr></thead><tbody>'
                '<tr><td>Low</td><td>12</td></tr><tr><th colspan="2">Later section</th></tr>'
                '<tr><td>High</td><td>32</td></tr></tbody>')
        report = self.parse(article(wrap(data)))
        from litsearch.table_viewer import _groups
        group, = _groups(report)
        self.assertEqual(group["headers"], [1])
        self.assertIn("Later section", str(group["cells"]))
        for order in (("thead", "tfoot", "tbody", "tbody"), ("thead", "tbody", "tbody", "tfoot")):
            sections = ''.join(f'<{part}><tr><td>{i}</td></tr></{part}>' for i, part in enumerate(order))
            table, = self.parse(article(wrap(sections)))["tables"]
            self.assertEqual(table["raw_matrix"], [[str(n)] for n in range(len(order))])
        with self.assertRaisesRegex(ParseError, "row groups"):
            self.parse(article(wrap('<tbody><tr><td>A</td></tr></tbody><tfoot><tr><td>F</td></tr></tfoot>'
                                    '<tbody><tr><td>B</td></tr></tbody>')))

    def test_xhtml_table_markup_allowed_but_not_foreign_articles_or_ambiguous_rows(self):
        xml = article(wrap(ROWS))
        table_xml = xml.replace(b"<table>", b'<table xmlns="http://www.w3.org/1999/xhtml">')
        self.assertEqual(self.parse(table_xml)["tables"][0]["raw_matrix"],
                         self.parse(xml)["tables"][0]["raw_matrix"])
        for i, data in enumerate((
            xml.replace(b"<article>", b'<article xmlns="http://www.w3.org/1999/xhtml">'),
            xml.replace(b"<article>", b'<article xmlns:t="urn:other">').replace(b"<td>", b'<td t:rowspan="2">'),
            xml.replace(b"<table>", b"<table>99"), xml.replace(b"<tbody>", b"<tbody>33"),
            xml.replace(b"</tr>", b"</tr>77"), xml.replace(b"</thead>", b"</thead>88"),
            xml.replace(b"</tr>", b"</tr><not-a-row/>"), xml.replace(b"</thead>", b"</thead><thead/>"),
            xml.replace(b"</table>", b"<colgroup><col/></colgroup></table>"),
            article(wrap(ROWS), extra="<table><tr><td>6</td></tr></table>"),
            article(wrap(ROWS), extra='<x:table-wrap xmlns:x="urn:other"/>'),
            article(wrap(ROWS), extra='<article>' + wrap(ROWS, name="other") + '</article>'),
            article(wrap(ROWS, label="x" * 2000)),
            article(wrap(ROWS), dtype='<!DOCTYPE article SYSTEM "test>file" [<!ATTLIST td colspan CDATA "2">]>'),
        )):
            with self.subTest(case=i), self.assertRaises(ParseError):
                self.parse(data)

    def test_malformed_or_excessive_markup_is_not_a_table(self):
        bad = [b"<xml><records/></xml>", b"<article/>", DOC[:-10], DOC.decode().encode("utf-16"),
               article(wrap(ROWS), dtype='<!DOCTYPE article [<!ENTITY x "text">]>'),
               article(wrap(ROWS.replace('rowspan="2"', 'rowspan="0"'))),
               article(wrap(ROWS.replace('rowspan="2"', 'rowspan="3"'))), article(wrap(ROWS) + wrap(ROWS)),
               article(wrap('<tr><td>' + wrap(ROWS) + '</td></tr>')),
               article(wrap('<tr><td>x</td><td rowspan="2">A</td></tr><tr><td colspan="2">z</td></tr>')),
               article(wrap('<tr><td>1</td><tr><td>2</td></tr></tr>')),
               article(wrap(ROWS), extra='<sec>' * 150 + '</sec>' * 150)]
        for i, raw in enumerate(bad):
            with self.subTest(case=i), self.assertRaises(ParseError):
                self.parse(raw)
        for args in (dict(max_cells=11), dict(max_span=1), dict(max_output_bytes=512), dict(pages="2"),
                     dict(ocr_check_layout="column")):
            with self.subTest(args=args), self.assertRaises(ParseError):
                self.parse(**args)

    def test_overrun_rejects_whole_grid_but_keeps_neighbouring_tables_in_source_order(self):
        bad = ('<tbody><tr><td>Before</td></tr><tr><td rowspan="3">BAD-VALUE</td></tr>'
               '<tr><td>Last</td></tr></tbody>')
        xml = article(wrap(ROWS) + wrap(bad, name="t2", label="表 2") + wrap(ROWS, name="t3", label="表 3"))
        buf = io.BytesIO()
        report = parse_document(DocumentBytes(xml, ".xml"), Options(), html_review=buf)
        self.assertEqual((report["status"], report["pages"][0]["status"]), ("partial", "partial"))
        self.assertEqual(report["pages"][0]["errors"][0]["table"], "table-2")
        left, rejected, right = report["tables"]
        self.assertEqual([left["raw_matrix"], right["raw_matrix"]], [self.parse()["tables"][0]["raw_matrix"]] * 2)
        self.assertEqual((right["id"], right["source_id"]), ("table-3", "t3"))
        self.assertEqual((rejected["status"], rejected["failure_reason"]), ("untrusted", "jats_rowspan_overflow"))
        for key in ("cells", "raw_matrix", "grid", "header_rows"):
            self.assertEqual(rejected[key], [])
        view = buf.getvalue()
        self.assertNotIn(b"BAD-VALUE", view)
        data = json.loads(re.search(rb'<script type="application/json" id="data">(.*?)</script>', view, re.S)[1])
        self.assertEqual([g["label"] for g in data["groups"]], ["表 1", "表 3"])
        self.assertIn("跨行", data["pages"][1][1])
        self.assertTrue(data["pages"][1][2])
        self.assertEqual((report["ai_status"], report["science_approval"], report["human_review"]),
                         ("pending", "none", None))

    def test_rowspan_overflow_needs_a_readable_sibling_and_does_not_weaken_other_guards(self):
        bad = wrap('<tr><td rowspan="2">A</td></tr>')
        good = wrap(ROWS, name="good")
        for text in (bad, bad + '<table-wrap id="img"><graphic/></table-wrap>',
                     bad + bad.replace('id="t1"', 'id="t2"')):
            with self.assertRaisesRegex(ParseError, "beyond explicit rows"):
                self.parse(article(text))
        for text in (bad + good, good + bad):
            report = self.parse(article(text))
            self.assertEqual([t["source_id"] for t in report["tables"] if t["cells"]], ["good"])
            with self.assertRaisesRegex(ParseError, "max_cells"):
                self.parse(article(text), max_cells=10)
        for invalid in (bad.replace('rowspan="2"', 'rowspan="0"'),
                        wrap(ROWS.replace('rowspan="2"', 'rowspan="3"')),
                        wrap('<tr><td>x</td><td rowspan="2">A</td></tr><tr><td colspan="2">z</td></tr>')):
            with self.assertRaises(ParseError):
                self.parse(article(invalid + good))
        with self.assertRaisesRegex(ParseError, "beyond explicit rows"):
            html = b'<table><tr><td rowspan="2">A</td></tr></table><table><tr><td>OK</td></tr></table>'
            parse_document(DocumentBytes(html, ".html"), Options())

    def test_overflow_location_counts_source_cells_not_expanded_columns(self):
        from litsearch.document_parse import _report_bytes, _report_json
        from litsearch.document_review import _page_overview, _review_rows

        bad = ('<thead><tr><th colspan="5">Header</th></tr></thead>'
               '<tbody><tr><td rowspan="2">A</td><td colspan="4">B</td></tr>'
               '<tr><td colspan="2">C</td><td rowspan="3">PRIVATE</td><td rowspan="5">Other</td></tr>'
               '<tr><td>Last</td></tr></tbody>')
        doc = article(wrap(ROWS) + wrap(bad, name="outside", label="表 17"))
        buf = io.BytesIO()
        result = parse_document(DocumentBytes(doc, ".xml"), Options(), html_review=buf)
        ok, held = result["tables"]
        self.assertNotIn("overflow", ok)
        self.assertEqual(held["overflow"], [3, 2, 3, 4])
        self.assertEqual((held["status"], held["cells"], held["grid"]), ("untrusted", [], []))
        overview = list(_page_overview(result))[-1]
        row, = [entry for entry in _review_rows(result) if entry[2] == held["id"]]
        self.assertIn("表 17", overview[0])
        self.assertTrue(overview[2])
        self.assertEqual(row[3:6], (None, None, None))
        data = json.loads(re.search(rb'<script type="application/json" id="data">(.*?)</script>', buf.getvalue(), re.S)[1])
        for note in (row[6], overview[1], data["pages"][-1][1]):
            self.assertIn("第3行第2格跨3行", note)
            self.assertIn("共4行", note)
            self.assertIn("跳过整表", note)
        self.assertNotIn("PRIVATE", str(result))
        self.assertNotIn(b"PRIVATE", buf.getvalue())
        expected = json.dumps(result, separators=(",", ":"), ensure_ascii=False) + "\n"
        self.assertEqual("".join(_report_json(result)), expected)
        size = len(expected.encode())
        self.assertEqual(_report_bytes(result, size), size)
        with self.assertRaisesRegex(ParseError, "max_output_bytes"):
            _report_bytes(result, size - 1)
        del held["overflow"]
        generic = list(_page_overview(result))[-1][1]
        self.assertIn("跨行超出", generic)
        for invalid in ([3, 2, 1, 4], [3, "PRIVATE", 3, 4], [1, 2], [True, 2, 3, 2]):
            held["overflow"] = invalid
            self.assertEqual(list(_page_overview(result))[-1][1], generic)

    def test_overflow_location_for_a_stopped_article_never_includes_rejected_text(self):
        image = '<table-wrap id="img"><graphic/></table-wrap>'
        bad = wrap('<tr><td>First</td><td rowspan="2">PRIVATE</td></tr>', name="bad")
        with self.assertRaisesRegex(ParseError, "beyond explicit rows") as exc:
            self.parse(article(image + bad))
        self.assertIn("table-2", str(exc.exception))
        self.assertIn("row 1 of 1, cell 2, rowspan 2", str(exc.exception))
        self.assertNotIn("PRIVATE", str(exc.exception))

    @unittest.skipUnless(importlib.util.find_spec("openpyxl"), "Excel extra")
    def test_skipped_grid_has_a_specific_workbook_warning_without_rejected_cells(self):
        from openpyxl import load_workbook
        from litsearch.document_review import review_workbook

        bad = wrap('<tr><td rowspan="2">BAD-VALUE</td></tr>', name="bad", label="表 2")
        with review_workbook(self.parse(article(wrap(ROWS) + bad))) as stream:
            book = load_workbook(stream)
        self.addCleanup(book.close)
        rows = list(book["逐格复核"].values)
        self.assertIn("跨行超出", str(rows))
        self.assertIn("第1行第1格跨2行", str(rows))
        self.assertIn("表 2", str(rows))
        self.assertNotIn("BAD-VALUE", str(rows))
        self.assertIn("Two", str(rows))

    def test_report_preserves_escaped_label_and_explicit_markup_in_text_only_view(self):
        doc = article(wrap(ROWS, title="&lt;/script&gt;&lt;img&gt;"))
        output = io.BytesIO()
        report = parse_document(DocumentBytes(doc, ".xml"), Options(), html_review=output)
        view = output.getvalue()
        self.assertNotIn(b"</script><img>", view)
        data = json.loads(re.search(rb'<script type="application/json" id="data">(.*?)</script>', view, re.S)[1])
        self.assertEqual(data["jats"]["pmcid"], "PMC1234567")
        item, = data["groups"]
        self.assertEqual(item["kind"], "JATS XML")
        self.assertEqual(item["label"], "表 1")
        self.assertIn("</script>", item["caption"])
        self.assertIn("See note", item["footnotes"])
        self.assertEqual(item["cells"][0]["rows"], 2)
        self.assertIn("3〔上标 3〕", [c["value"] for c in item["cells"]])
        self.assertEqual(report["tables"][0]["source_sha256"], data["sha256"])

    @unittest.skipUnless(importlib.util.find_spec("openpyxl"), "Excel extra")
    def test_workbook_preserves_references_and_literal_user_text_without_pdf_page_inference(self):
        from openpyxl import load_workbook
        from litsearch.document_review import review_workbook

        report = self.parse(article(wrap(ROWS.replace("33", "=10+20"), label="=2+3")))
        with review_workbook(report) as stream:
            book = load_workbook(stream)
        self.addCleanup(book.close)
        sheet = book["逐格复核"]
        self.assertNotIn("页码", [c.value for c in sheet[1]])
        self.assertIn("3〔上标 3〕", [r[5] for r in list(sheet.values)[1:]])
        self.assertIn("=10+20", [r[5] for r in list(sheet.values)[1:]])
        for ws in book:
            self.assertFalse([c.coordinate for r in ws for c in r if c.data_type == "f"])
        self.assertIn("=2+3", str(list(book["原表目录"].values)))
        self.assertIn("See note", str(list(book["原表目录"].values)))
