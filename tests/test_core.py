from __future__ import annotations

import unittest
from itertools import permutations

from litsearch.core import (
    classify_and_score,
    contains_term,
    doi_url,
    extract_results_like,
    extract_target_yields,
    find_terms,
    key_for,
    merge_records,
    norm_doi,
    norm_title,
    split_sentences,
    subsection_summary_cn,
    title_key,
)
from litsearch.models import Record
from litsearch.pdfs import _pages_for_excerpt, pdf_matches_record
from litsearch.verification import _metadata_conflicts


class NormalizationTests(unittest.TestCase):
    def test_title_spacing_preserves_scientific_symbols_and_invisible_non_whitespace(self):
        self.assertEqual(norm_title("\u2003 X\u200bY\x1c β\n\t>=   10<sup>2</sup>\r\nmm²\u3000"),
                         "X\u200bY β >= 10² mm²")
        self.assertEqual(norm_title("\x85α\x1c\x1fβ &lt; 2\x85"), "α β < 2")
        self.assertEqual(norm_title("\x1c\x1d\x1e\x1f"), "")
        self.assertEqual(norm_title(None), "")

    def test_scientific_symbols_are_part_of_the_article_identity(self):
        for x, y in (("50%", "50"), ("50‰", "50%"), ("30 °C", "30 C"), ("45°", "45"),
                     ("2:1", "2 1"), ("5×6", "5 6"), ("2/3", "2 3"), ("3–7", "3 7"),
                     ("10²", "102"), ("10⁻³", "10–3"), ("1^3", "1 3"), ("12 3", "123"),
                     ("3.0", "3.00"), ("5", "50"), ("30", "30.5"), ("2/3", "23")):
            a, b = [Record("Optical measurements at threshold " + v, doi="10.1234/optical") for v in (x, y)]
            with self.subTest(x=x, y=y):
                self.assertEqual(len(merge_records([a, b])), 2)
                self.assertTrue(_metadata_conflicts(a, b))
                for own, other in ((a, b), (b, a)):
                    self.assertTrue(pdf_matches_record(own, own.title + "\nDOI: " + own.doi))
                    self.assertFalse(pdf_matches_record(own, other.title + "\nDOI: " + own.doi))

    def test_equivalent_numeric_typography_and_repeated_normalization(self):
        for x, y in (("50 %", "50％"), ("30 ℃", "30°C"), ("45°", "45 °"),
                     ("2:1", "2 : 1"), ("3–7", "3 - 7"), ("10²", "10^2"),
                     ("m²", "m<sup>2</sup>"), ("10⁻³", "10<jats:sup>−3</jats:sup>"),
                     ("10⁻³", "10^-3"), ("3 &times; 7", "3×7"),
                     ("H₂O", "H<sub>2</sub>O"), ("B5", "B<jats:sub>5</jats:sub>"),
                     ("Co3O4", "Co<sub>3</sub>O<sub>4</sub>")):
            a, b = [Record("Optical measurements at threshold " + v, doi="10.1234/optical") for v in (x, y)]
            with self.subTest(x=x, y=y):
                self.assertEqual(title_key(a.title), title_key(norm_title(b.title)))
                self.assertEqual(norm_title(a.title), norm_title(norm_title(a.title)))
                self.assertEqual(len(merge_records([a, b])), 1)
                self.assertFalse(_metadata_conflicts(a, b))
                self.assertTrue(pdf_matches_record(a, b.title + "\nDOI: " + a.doi))

    def test_comparisons_survive_literal_and_tagged_titles(self):
        cases = [
            ("A < 5 and B > 20", "A < 5 and B > 20"),
            ("A&lt;B and C&gt;D", "A<B and C>D"),
            ("A<B>C", "A<B>C"),
            ("λ &lt; 550 <i>nm</i> and p &gt; 0.05", "λ < 550 nm and p > 0.05"),
            ('<jats:p id="s1">A < 5 and <jats:italic>B</jats:italic> > 0.1</jats:p>', "A < 5 and B > 0.1"),
            ("H<sub>2</sub>O<br/>and <strong>γ</strong>", "H2O and γ"),
            ("IC<JATS:SUB> 50 </JATS:SUB> threshold", "IC50 threshold"),
            ("10<sub>2</sub> and 10<sup>2</sup>", "10 2 and 10²"),
            ("H <sub>2</sub> O or B 5", "H 2 O or B 5"),
            ("A<sub>x</sub>B", "A x B"),
            ("IC\n    <sub>50</sub>\n    EC\n    <sub>50</sub>", "IC50 EC50"),
            ("P\n    <sub>1</sub>\n    P\n    <sub>2</sub>", "P1 P2"),
            ("No\n    <sub>2</sub>", "No 2"),
            ("Co\n    <sub>3</sub>\n    O\n    <sub>4</sub>", "Co3O4"),
            ("A<sub>2</sub>3", "A 2 3"),
        ]
        for value, expected in cases:
            with self.subTest(value=value):
                self.assertEqual(norm_title(value), expected)
                self.assertEqual(norm_title(expected), expected)

    def test_opposite_comparisons_cannot_verify_or_merge_as_the_same_work(self):
        for first, second in (("< 3", "> 3"), ("≤ 5", "≥ 5"), ("> 8", "8"),
                              ("< 5 for A > 2", "< 7 for B > 2"), ("-5", "+5"), ("1.2", "1–2")):
            a, b = (Record("Long optical measurements with threshold " + value, doi="10.1234/optical")
                    for value in (first, second))
            with self.subTest(first=first, second=second):
                self.assertEqual(len(merge_records([a, b])), 2)
                self.assertTrue(_metadata_conflicts(a, b))
                self.assertFalse(pdf_matches_record(a, b.title + "\nDOI " + a.doi))
                self.assertTrue(pdf_matches_record(a, a.title + "\nDOI " + a.doi))
        self.assertEqual(title_key("λ <= 550"), title_key("λ ≤ 550"))
        self.assertEqual(title_key("p &gt;= 0.05"), title_key("p ≥ 0.05"))
        self.assertEqual(title_key("−5 °C"), title_key("-5 °C"))
        self.assertEqual(title_key("β-arbutin"), title_key("beta arbutin"))

    def test_batched_screening_keeps_regex_semantics_for_unicode_and_boundaries(self):
        cases = [
            ("İSTANBUL ıstanbul, 100 K and glaſs", ["istanbul", "glass", "K", "k", "i"]),
            ("ＡＢＣ β‑arbutin 的检测", ["ABC", "ＡＢＣ", "β arbutin", "检测", "β arbutin"]),
            ("µg/mL, μg/ml, 量子点测量", ["µg/mL", "μG/ML", "量子点", "g/mL", "量子"]),
            ("E.\ncoli and An-other-word", ["e. coli", "e coli", "other word", "word", "an"]),
            ("Straße and a coﬀee", ["strasse", "Straße", "coffee", "ﬀ", "ß"]),
            ("", ["", ".", "test"]),
        ]
        for text, terms in cases:
            with self.subTest(text=text):
                self.assertEqual(find_terms(text, iter(terms)),
                                 [term for term in terms if contains_term(text, term)])

    def test_repeated_phrase_separators_keep_minimum_length(self):
        self.assertFalse(contains_term("left right", "left  right"))
        self.assertTrue(contains_term("left‐ \nright", "left  right"))
        self.assertFalse(contains_term("left" + " " * 120 + "other", "left" + " " * 30 + "right"))

    def test_sentence_splitting_preserves_abbreviation_whitespace_and_literals(self):
        for separator in (" ", "   ", "\t", "\n"):
            with self.subTest(separator=separator):
                sentence = f"Engineered E.{separator}coli produced pantothenate at 1.2 g/L."
                text = f"  {sentence}  Did it work?  Yes! 下一句。再一句！末句？ <dot> stays.  "
                self.assertEqual(split_sentences(text),
                                 [sentence, "Did it work?", "Yes!", "下一句。", "再一句！", "末句？", "<dot> stays."])
                self.assertEqual(extract_target_yields(text), [sentence])

    def test_normalizes_doi_urls_without_guessing_suffix(self) -> None:
        self.assertEqual(
            norm_doi(" DOI: https://doi.org/10.1000/ABC.123 "),
            "10.1000/abc.123",
        )

    def test_rejects_non_doi(self) -> None:
        self.assertEqual(norm_doi("not an identifier"), "")

    def test_doi_names_are_stable_without_url_or_html_decoding_the_suffix_twice(self):
        pairs = (
            ("10.1234/a%23b", "10.1234/a#b"),
            ("10.1234/a%FF", "10.1234/a%FE"),
            ("10.1234/A&copy;", "10.1234/a©"),
            ("10.1234/Straße", "10.1234/STRASSE"),
            ("10.1234/Δ", "10.1234/δ"),
        )
        for first, second in pairs:
            with self.subTest(first=first):
                records = [Record("Optical detector design", doi=d) for d in (first, second)]
                self.assertNotEqual(key_for(records[0]), key_for(records[1]))
                self.assertEqual(len(merge_records(records)), 2)
        for printed, normalized in (
            ("https://doi.org/10.5678/a%2523B?via=link#x", "10.5678/a%23b"),
            ("http://DX.DOI.ORG/10.5678/a%23B#x", "10.5678/a#b"),
            ("https://doi.org/10.5678/Z%3Fa%2BB?via=link", "10.5678/z?a+b"),
            ("10.5678/Z%252F", "10.5678/z%252f"),
            ("https://doi.org/10.5678/%CE%94+A", "10.5678/Δ+a"),
            ("10.5678/ABC?flag#tail", "10.5678/abc?flag#tail"),
        ):
            with self.subTest(printed=printed):
                self.assertEqual(norm_doi(printed), normalized)
                self.assertEqual(norm_doi(normalized), normalized)

    def test_resolver_rejects_broken_bytes_control_and_misleading_host(self):
        for value in ("https://doi.org/10.1234/%FF", "http://doi.org/10.1234/%9",
                      "https://doi.org/10.1234/a%00b", "https://doi.org/10.1234/a%20",
                      "https://doı.org/10.1234/a", "10.１２３４/x", "10.1234/a\x7fb", "10.1234/ab\ufffd"):
            with self.subTest(value=value):
                self.assertEqual(norm_doi(value), "")
                self.assertEqual(doi_url(value), "")

    def test_doi_links_round_trip_without_treating_raw_names_as_queries(self):
        for suffix in ("a%23B", "a#B", "Straße&copy;", "δ?/A#1", "(a+b);:1", "Δ∕=", "%2F"):
            name = "10.5678/" + suffix
            with self.subTest(name=name):
                link = doi_url(name)
                self.assertTrue(link.startswith("https://doi.org/10.5678/"))
                self.assertNotRegex(link, r"[?#& ]")
                self.assertEqual(norm_doi(link + "?ref=site#section"), norm_doi(name))
                self.assertEqual(doi_url(link), link)
                self.assertEqual(norm_doi("doi:" + name), norm_doi(name))

    def test_short_gene_names_use_boundaries(self) -> None:
        self.assertTrue(contains_term("PanE improves flux", "pane"))
        self.assertFalse(contains_term("a panel study", "pane"))


class ScreeningTests(unittest.TestCase):
    def test_production_paper_is_core(self) -> None:
        record = Record(
            title="Metabolic engineering of Escherichia coli for D-pantothenic acid production"
        )
        classify_and_score(record)
        self.assertEqual(record.library_tier, "核心生产/合成文献")
        self.assertTrue(record.screening_reasons)

    def test_chirality_not_dropped_and_review_is_not_primary(self) -> None:
        titles = (
            "Selective Aqueous Biocatalysis of d -Panthenol via Engineered Enzyme",
            "Biotechnological Production of D‐Pantothenic Acid",
            "Development of a whole-cell catalyst for synthesis of d-(−)-pantolactone",
            "Progress on Production of D-calcium Pantothenate and D-panthenol",
        )
        for title in titles:
            with self.subTest(title=title):
                record = Record(title=title)
                classify_and_score(record)
                self.assertNotEqual(record.relevance_status, "out_of_scope")
                if title.startswith("Progress"):
                    self.assertEqual(record.relevance_status, "background_review")

    def test_infection_biosynthesis_paper_is_not_core(self) -> None:
        record = Record(
            title="Pantothenate biosynthesis is critical for chronic infection by Toxoplasma gondii"
        )
        classify_and_score(record)
        self.assertNotEqual(record.library_tier, "核心生产/合成文献")
        self.assertIn("非生产场景", "；".join(record.screening_reasons))

    def test_supplement_is_not_core(self) -> None:
        record = Record(
            title="Additional file 1 of metabolic engineering for D-pantothenic acid production"
        )
        classify_and_score(record)
        self.assertNotEqual(record.library_tier, "核心生产/合成文献")

    def test_target_enzyme_used_for_another_product_is_not_core(self) -> None:
        record = Record(
            title=(
                "Enhanced supply of acetyl-CoA by exogenous pantothenate kinase "
                "promotes synthesis of poly(3-hydroxybutyrate)"
            )
        )
        classify_and_score(record)
        self.assertNotEqual(record.library_tier, "核心生产/合成文献")

    def test_target_used_as_input_for_other_product_is_not_core(self) -> None:
        titles = (
            "Impact of pantothenic acid addition on H2S production by Saccharomyces",
            "PI3K drives the de novo synthesis of coenzyme A from vitamin B5",
            "Metabolomics reveals an involvement of pantothenate for male production",
        )
        for title in titles:
            with self.subTest(title=title):
                record = Record(title=title)
                classify_and_score(record)
                self.assertNotEqual(record.library_tier, "核心生产/合成文献")


class DeduplicationTests(unittest.TestCase):
    def test_distinct_indexed_patent_numbers_never_share_an_article_or_review_key(self):
        from litsearch.core import record_fingerprint

        def item(source, **fields):
            return Record("Same sensor", year="2001", authors=["Lee"], abstract="Same text",
                          source_ids=[source], **fields)

        one = item("EuropePMC:PAT:US123", publication_types=["Patent"])
        other = item("EuropePMC:PAT:WO123", publication_types=["Patent"])
        article = item("crossref:1", doi="10.1234/one", publication_types=["Journal Article"])
        extra = item("EuropePMC:PAT:US123", publication_types=["Patent"])
        extra.source_ids.append("other:12")
        for order in permutations([one, other, article, extra]):
            merged = merge_records(order)
            self.assertEqual(len(merged), 3)
            self.assertEqual(len({key_for(row) for row in merged}), 3)
            self.assertEqual(len({record_fingerprint(row) for row in merged}), 3)
            self.assertTrue(all(len(row.duplicate_keys) == 2 for row in merged))
            self.assertEqual([r.source_ids for r in merged if r.doi], [["crossref:1"]])
            self.assertCountEqual([sorted(r.source_ids) for r in merged if not r.doi],
                                  [sorted(extra.source_ids), other.source_ids])
        self.assertEqual(len(merge_records([one, extra], identifiers_only=True)), 2)
        self.assertEqual(one.source_ids, ["EuropePMC:PAT:US123"])
        self.assertEqual(one.doi, "")

    def test_sparse_patent_and_paper_of_same_name_stay_separate(self):
        first = Record("Bare title", source_ids=["EuropePMC:PAT:X_001"])
        second = Record("Bare title", source_ids=["EuropePMC:PAT:X_002"])
        third = Record("Bare title")
        self.assertEqual(len(merge_records([first, first, second, third])), 3)

    def test_identifiers_only_keeps_each_missing_row_but_respects_a_joint_identifier(self):
        common = dict(title="Sensor", year="2024", authors=["Lee"])
        sources = [Record(**common, source_ids=[key], **fields) for key, fields in (
            ("a", {"doi": "10.5555/ABC"}), ("b", {"pmid": "111"}),
            ("c", {"doi": "10.5555/abc", "pmid": "111"}), ("d", {}), ("e", {}))]
        for order in permutations(sources):
            result = merge_records(iter(order), identifiers_only=True)
            self.assertEqual({tuple(r.source_ids): (r.doi, r.pmid) for r in result},
                             {("a", "b", "c"): ("10.5555/abc", "111"), ("d",): ("", ""), ("e",): ("", "")})
            self.assertTrue(all(r.duplicate_keys for r in result))
        self.assertTrue(all(not r.duplicate_keys and not r.processing_warnings for r in sources))
        self.assertEqual(len(merge_records(sources[:2], identifiers_only=True)), 2)
        self.assertEqual(len(merge_records(sources)), 1)

    def test_identifiers_only_rejects_placeholder_ids_and_conflicts(self):
        for fields in ({"doi": "unknown"}, {"pmid": "0"}, {"pmid": "N/A"}, {"pmid": "１２３"},
                       {"pmcid": "PMC123"}, {"doi": "10.5555/p", "pmid": "-1"}):
            original = Record("Light", **fields)
            self.assertEqual(len(merge_records([original, original], identifiers_only=True)), 2, fields)
        conflict = [Record("Light", doi="10.5555/d", pmid=n) for n in ("", "111", "222")]
        for order in permutations(conflict):
            self.assertEqual(len(merge_records(order, identifiers_only=True)), 3)

    def test_library_page_and_unrelated_article_number_need_a_link(self):
        details = dict(title="Optical sensor", year="2023", authors=["Lee"], journal="Light")
        for field, value in (("doi", "10.5555/id"), ("pmid", "12345"), ("doi", "")):
            for numbered in ("page", "article"):
                page = Record(**details, source_ids=["ris:1:1"], volume="2", pages="12-15", abstract="Original")
                article = Record(**details, source_ids=["endnote_xml:2:1"], article_number="e41")
                setattr(page if numbered == "page" else article, field, value)
                for order in permutations([page, article]):
                    with self.subTest(field=field, value=value, numbered=numbered):
                        merged = merge_records(order)
                        self.assertEqual(len(merged), 2)
                        self.assertTrue(all(r.duplicate_keys for r in merged))
                        self.assertEqual({r.source_ids[0]: (r.doi, r.pmid, r.abstract) for r in merged},
                                         {r.source_ids[0]: (r.doi, r.pmid, r.abstract) for r in order})
                self.assertFalse(page.processing_warnings or article.processing_warnings)

    def test_library_locators_with_a_common_reference_still_merge(self):
        details = dict(title="Optical sensor", year="2023", authors=["Lee"], journal="Light")
        page = Record(**details, source_ids=["ris:1:1"], pages="12-15")
        article = Record(**details, source_ids=["bibtex:2:1"], article_number="e41", doi="10.5555/id")
        bridge = Record(**details, source_ids=["endnote_tagged:3:1"], pages="12", article_number="e41")
        for order in permutations([page, article, bridge]):
            merged, = merge_records(order)
            self.assertEqual((len(merged.source_ids), merged.doi), (3, article.doi))
        page.doi = article.doi
        self.assertEqual(len(merge_records([page, article])), 1)
        page.doi = ""
        page.pages = "E41"
        self.assertEqual(len(merge_records([page, article])), 1)

    def test_incomplete_number_in_one_library_must_not_borrow_a_competing_identifier(self):
        common = dict(year="2023", authors=["A Lee"], journal="Sensor Notes", volume="1", pages="2-6")
        for field, value in [("doi", "10.5555/known"), ("pmid", "12345")]:
            for prefixes in [("ris", "endnote_tagged"), ("endnote_xml:1", "bibtex:2")]:
                a, b = prefixes
                rows = [Record("Optical sensor", source_ids=[f"{a}:1"], **common, **{field: value}),
                        Record("Optical sensor", source_ids=[f"{a}:2"], abstract="Unlinked text", **common),
                        Record("Optical sensor", source_ids=[f"{b}:1"], **common, **{field: value})]
                for order in permutations(rows):
                    merged = merge_records(order)
                    self.assertEqual({getattr(r, field): (set(r.source_ids), r.abstract) for r in merged},
                                     {value: ({f"{a}:1", f"{b}:1"}, ""), "": ({f"{a}:2"}, "Unlinked text")})
                    self.assertTrue(all(r.duplicate_keys for r in merged))
                self.assertFalse(any(row.processing_warnings for row in rows))

    def test_repeated_anonymous_records_cannot_pick_a_number_from_an_external_file(self):
        common = dict(year="2023", authors=["A Lee"])
        rows = [Record("Optical sensor", source_ids=["ris:2:1"], doi="10.5555/known", **common),
                Record("Optical sensor", source_ids=["ris:1:2"], **common),
                Record("Optical sensor", source_ids=["ris:1:12"], **common)]
        for order in permutations(rows):
            self.assertEqual({r.doi: set(r.source_ids) for r in merge_records(order)},
                             {"10.5555/known": {"ris:2:1"}, "": {"ris:1:2", "ris:1:12"}})

    def test_single_unambiguous_copy_in_another_library_can_still_match(self):
        common = dict(year="2023", authors=["A Lee"])
        for first, second in [("ris:1:1", "ris:2:2"), ("ris:1", "bibtex:2"), ("provider:1", "provider:2")]:
            rows = [Record("Sensor", doi="10.5555/id", source_ids=[first], **common),
                    Record("Sensor", source_ids=[second], **common)]
            merged, = merge_records(rows)
            self.assertEqual(set(merged.source_ids), {first, second})

    def test_repeated_title_can_still_match_a_distinct_precise_location(self):
        common = dict(year="2023", authors=["A Lee"], journal="J Optics", volume="6")
        rows = [Record("Sensor", doi="10.5555/id", source_ids=["ris:1:1"], pages="11", **common),
                Record("Sensor", source_ids=["ris:2:1"], pages="11-20", **common),
                Record("Sensor", source_ids=["ris:2:2"], pages="24", **common)]
        self.assertEqual({r.doi: set(r.source_ids) for r in merge_records(rows)},
                         {"10.5555/id": {"ris:1:1", "ris:2:1"}, "": {"ris:2:2"}})

    def test_conflict_preserves_an_exact_located_copy_without_swallowing_its_neighbor(self):
        common = dict(year="2009", authors=["Lee, A."], journal="Journal of Optics", volume="22")
        rows = [Record("Monitoring", issue="6", pages="288", doi="10.5555/a", source_ids=["A"], **common),
                Record("Monitoring", issue="6", pages="288", source_ids=["B"], **common),
                Record("Monitoring", issue="5", pages="240", source_ids=["C"], **common),
                Record("Monitoring", source_ids=["D"], **common)]
        for order in permutations(rows):
            merged = merge_records(order)
            self.assertEqual({tuple(r.source_ids): r.doi for r in merged},
                             {("A", "B"): "10.5555/a", ("C",): "", ("D",): ""})

    def test_anonymous_copy_must_agree_with_joint_identifier_enrichment(self):
        rows = [Record("Optical sensor", doi="10.5555/id", pmid="111", journal="First", issue="4", source_ids=["A"]),
                Record("Optical sensor", pmid="111", authors=["Lee"], year="2025", source_ids=["B"]),
                Record("Optical sensor", authors=["Lee"], year="2025", journal="Other", issue="7", source_ids=["C"])]
        for order in permutations(rows):
            merged = merge_records(order)
            self.assertEqual({r.doi: r.source_ids for r in merged}, {"10.5555/id": ["A", "B"], "": ["C"]})

    def test_journal_abbreviation_with_shared_serial_and_location_is_compatible(self):
        fields = dict(year="2025", authors=["Lee"], pages="45-47")
        a = Record("Letters", doi="10.5555/1", journal="Optics and Imaging", standard_numbers=["2456-789X"], **fields)
        b = Record("Letters", journal="Opt. Imaging", standard_numbers=["2456789x"], **fields)
        self.assertEqual(len(merge_records([a, b])), 1)
        b.pages = "156-159"
        self.assertEqual(len(merge_records([a, b])), 2)
        b.pages = "45"
        b.standard_numbers = ["1567-890X"]
        self.assertEqual(len(merge_records([a, b])), 2)

    def test_missing_locator_strings_neither_split_a_valid_copy_nor_prove_a_match(self):
        fields = dict(title="Optical sensors", year="2025", authors=["Li", "Meyer"],
                      standard_numbers=["2456-789X"])
        complete = Record(**fields, journal="Optics", volume="28", issue="A", pages="v-vii")
        source = Record(**fields, journal="Optics.", doi="10.5555/1",
                        volume="&NA;", issue="n/a", pages="Not available")
        for order in permutations([complete, source]):
            only, = merge_records(order)
            self.assertEqual((only.volume, only.issue, only.pages, only.doi), ("28", "A", "v-vii", source.doi))
        self.assertEqual((source.volume, source.issue, source.pages), ("&NA;", "n/a", "Not available"))

        # Abbreviated journal names and a common ISSN require an actual page
        # or article number. Identical placeholders do not locate a paper.
        other = Record(**fields, journal="Opt.", volume="28", pages="NOT AVAILABLE")
        self.assertEqual(len(merge_records([source, other])), 2)
        for pages in ("N/A1", "e0001", "0", "NA", "Not Available 4", "sA-sB"):
            original = Record(**fields, pages=pages)
            self.assertEqual(merge_records([original])[0].pages, pages)

    def test_missing_pages_cannot_link_two_competing_versions(self):
        fields = dict(title="Measurements", journal="Optics", year="2024", authors=["Lee"], volume="4")
        copies = [Record(**fields, pages="1", doi="10.5555/a"), Record(**fields, pages="8", doi="10.5555/b"),
                  Record(**fields, pages="Not Available")]
        for order in permutations(copies):
            self.assertEqual({row.doi: row.pages for row in merge_records(order)},
                             {"10.5555/a": "1", "10.5555/b": "8", "": ""})

    def test_anonymous_copies_cannot_borrow_ids_across_publication_locations(self):
        for field, a, b in (("volume", "12", "15"), ("issue", "4", "6"),
                            ("pages", "13-15", "18–20"), ("article_number", "e121", "e122"),
                            ("journal", "Journal of Light", "Imaging Journal")):
            for with_doi in ("", "10.5555/identified"):
                first = Record("Editorial", year="2023", authors=["A Lee"], doi=with_doi, source_ids=["A"])
                other = Record("Editorial", year="2023", authors=["A Lee"], source_ids=["B"])
                setattr(first, field, a)
                setattr(other, field, b)
                for rows in permutations([first, other]):
                    with self.subTest(field=field, doi=with_doi):
                        merged = merge_records(rows)
                        self.assertEqual(len(merged), 2)
                        self.assertEqual({r.source_ids[0]: r.doi for r in merged}, {"A": with_doi, "B": ""})
                        self.assertTrue(all(r.duplicate_keys for r in merged))

    def test_work_types_separate_unidentified_copies_without_splitting_known_editions(self):
        for a, b, expected in (("Book", "Journal Article", 2), ("Book", "book-section", 2),
                               ("conference-paper", "Conference Proceedings", 2),
                               ("Thesis", "Report", 2), ("Journal Article", "Electronic Article", 1),
                               ("Book", "Electronic Book", 1), ("Generic", "Book", 1),
                               ("journal-article", "Review", 1)):
            for doi in ("", "10.5555/book"):
                first = Record("Optics", doi=doi, publication_types=[a], source_ids=["A"])
                other = Record("Optics", publication_types=[b], source_ids=["B"])
                for rich in (False, True):
                    if rich:
                        first.authors = other.authors = ["Lee"]
                        first.year = other.year = "2023"
                    for order in permutations([first, other]):
                        with self.subTest(a=a, b=b, doi=doi, rich=rich):
                            merged = merge_records(order)
                            self.assertEqual(len(merged), 2 if doi and not rich else expected)
                            if expected == 2:
                                self.assertEqual({r.source_ids[0]: r.doi for r in merged}, {"A": doi, "B": ""})

    def test_unspecified_type_does_not_bridge_incompatible_works(self):
        rows = [Record("Optics", year="2025", authors=["A Lee"], source_ids=[str(i)],
                       publication_types=[kind], journal="Light", pages="12-18")
                for i, kind in enumerate(("Book", "Generic", "Journal Article", "Electronic Book"))]
        for order in permutations(rows):
            self.assertEqual({tuple(r.source_ids) for r in merge_records(order)},
                             {("0", "3"), ("1",), ("2",)})

    def test_location_conflict_does_not_use_an_incomplete_record_as_a_bridge(self):
        rows = [Record("Editorial", year="2023", authors=["A Lee"], pages=page, source_ids=[str(i)])
                for i, page in enumerate(("5", "", "12", "5"))]
        for order in permutations(rows):
            self.assertEqual({tuple(r.source_ids) for r in merge_records(order)},
                             {("0", "3"), ("1",), ("2",)})

    def test_sparse_metadata_preserves_conflicting_journals_and_combines_exact_copies(self):
        rows = [Record("Editorial", journal=journal, source_ids=[str(i)])
                for i, journal in enumerate(("First", "Other", "First"))]
        for order in permutations(rows):
            self.assertEqual({tuple(r.source_ids) for r in merge_records(order)}, {("0", "2"), ("1",)})

    def test_publication_formatting_is_not_a_location_conflict(self):
        base = dict(year="2025", authors=["Smith, Alex"])
        a = Record("Optics", doi="10.5555/one", journal="J. Opt.", volume="012", issue="02",
                   pages="e20–e25", source_ids=["A"], **base)
        b = Record("Optics", journal="J Opt", volume="12", issue="2", pages="e20--e25", source_ids=["B"], **base)
        c = Record("Optics", pages="e20", source_ids=["C"], **base)
        for rows in permutations([a, b, c]):
            merged, = merge_records(rows)
            self.assertEqual(merged.source_ids, ["A", "B", "C"])
            self.assertFalse(merged.input_conflicts)
        # Where a stable identifier really is shared, a cataloguing difference
        # can still be inspected via the original fields in a library batch.
        b.doi, b.issue = a.doi, "3"
        same, = merge_records([a, b])
        self.assertEqual(same.source_ids, ["A", "B"])
        self.assertTrue(same.input_conflicts)

    def test_conflicting_issn_cannot_be_hidden_by_combining_the_serial_lists(self):
        a = Record("Optics", doi="10.5555/one", standard_numbers=["0378-5955"], source_ids=["a"])
        b = Record("Optics", doi=a.doi, standard_numbers=["2049-3630"], source_ids=["b"])
        both = Record("Optics", doi=a.doi, standard_numbers=["2049-3630", "0378-5955"], source_ids=["c"])
        for order in permutations((a, b, both)):
            result, = merge_records(order)
            self.assertEqual(result.identity_status, "metadata_conflict")
            self.assertTrue(result.input_conflicts)
        self.assertFalse(a.input_conflicts or b.input_conflicts or both.input_conflicts)
        for other in (a, b):
            matched, = merge_records([both, other])
            self.assertFalse(matched.input_conflicts)

    def test_merge_isolates_nested_audit_fields_and_preserves_links_within_one_copy(self):
        original = Record(title="Measurements", authors=["A. Blue"], source_ids=["A"],
                          identity_checks=[{"details": {"years": [2024]}}],
                          evidence=[{"quote": "Original", "flags": []}])
        original.extra_authors = original.authors
        clone, = merge_records([original])
        self.assertIs(clone.extra_authors, clone.authors)
        self.assertIsNot(clone.authors, original.authors)
        clone.authors.append("C. Red")
        clone.evidence[0]["flags"].append("local")
        clone.identity_checks[0]["details"]["years"].append(2025)
        clone.publication_types.append("Review")
        self.assertEqual(original.authors, ["A. Blue"])
        self.assertEqual(original.evidence, [{"quote": "Original", "flags": []}])
        self.assertEqual(original.identity_checks, [{"details": {"years": [2024]}}])
        self.assertEqual(original.publication_types, [])

    def test_anonymous_rows_only_borrow_from_compatible_author_and_year(self):
        rows = [Record("Editorial", authors=["A Lee", "E Wu"], year="2023",
                       doi="10.1000/1", source_ids=["source A"]),
                Record("Editorial", authors=["B Lin"], year="2023", doi="10.1000/2"),
                Record("Editorial", authors=["E Wu"], year="2024", doi="10.1000/3"),
                Record("Editorial", authors=["E Wu", "A Lee"], year="2023", source_ids=["source B"])]
        for order in permutations(rows):
            merged = merge_records(order)
            self.assertEqual(len(merged), 3)
            self.assertEqual({r.doi: r.source_ids for r in merged if r.source_ids},
                             {"10.1000/1": ["source A", "source B"]})

    def test_author_and_year_can_be_learned_from_separate_indexed_rows(self):
        rows = [Record("Editorial", doi="10.1000/1", pmid="123", source_ids=["a"]),
                Record("Editorial", pmid="123", authors=["A Lee"], source_ids=["b"]),
                Record("Editorial", doi="10.1000/1", year="2023", source_ids=["c"]),
                Record("Editorial", year="2023", authors=["A Lee"], source_ids=["d"])]
        for order in permutations(rows):
            merged = merge_records(order)
            self.assertEqual(len(merged), 1)
            self.assertEqual(merged[0].source_ids, ["a", "b", "c", "d"])

    def test_multiple_distinct_titles_with_one_identifier_are_all_flagged(self):
        rows = [Record(f"Editorial {i}", doi="10.1000/same") for i in range(12)]
        merged = merge_records(rows + [Record("Editorial 3", doi="10.1000/same", pmid="5")])
        self.assertEqual(len(merged), 12)
        self.assertTrue(all(len(r.processing_warnings) == 1 and r.duplicate_keys == [] for r in merged))

    def test_duplicate_collection_fields_are_independent_and_preserve_all_sources(self):
        rows = [Record("Editorial", doi="10.1000/same", source_ids=[str(i)], pdf_urls=[str(i % 3)],
                       publication_types=["Article", "Review"] if i % 2 else ["Article"]) for i in range(600)]
        merged, = merge_records(rows)
        self.assertEqual(merged.source_ids, sorted(str(i) for i in range(len(rows))))
        self.assertEqual(merged.pdf_urls, ["0", "1", "2"])
        self.assertEqual(merged.publication_types, ["Article", "Review"])
        self.assertEqual(rows[0].source_ids, ["0"])

    def test_shared_title_index_roundtrips_counts_without_suppressing_collisions(self):
        rows = [Record("Editorial", doi=f"10.1000/{i}") for i in range(505)]
        rows[0].year = "2022"
        rows.append(Record("Editorial", doi="10.1000/0", year="2024"))
        rows[1].duplicate_keys = ["external:1"]
        expected = merge_records(rows)
        groups = {}
        compact = merge_records(reversed(rows), shared_titles=groups)
        group_key, = groups
        self.assertTrue(group_key.startswith("title-group:"))
        counts = groups[group_key]["key_counts"]
        self.assertEqual(counts["doi:10.1000/0"], 2)
        self.assertEqual(sum(counts.values()), len(rows))
        for row in compact:
            self.assertIn(group_key, row.duplicate_keys)
            row.duplicate_keys.remove(group_key)
            row.duplicate_keys.extend(k for k, n in counts.items() if k != key_for(row) or n > 1)
            row.duplicate_keys.sort()
        self.assertEqual(compact, expected)

    def test_conflicting_identifiers_do_not_absorb_an_underspecified_third_observation(self):
        for field, values in (("pmid", ["12", "13"]), ("pmcid", ["PMC12", "PMC13"]),
                              ("year", ["2024", "2025"])):
            rows = [Record(title="Shared title", doi="10.1100/duplicate", source_ids=[value],
                           **{field: value}) for value in values]
            rows.append(Record(title="Shared title", doi="10.1100/duplicate", source_ids=["ambiguous"],
                               abstract="This record must not lend its text to either candidate."))
            expected = None
            for order in permutations(rows):
                with self.subTest(field=field, order=[r.source_ids for r in order]):
                    merged = merge_records(order)
                    self.assertEqual(len(merged), 3)
                    self.assertTrue(all(r.processing_warnings for r in merged))
                    self.assertEqual([r.source_ids for r in merged if r.abstract], [["ambiguous"]])
                    self.assertTrue(all(r.duplicate_keys == ["doi:10.1100/duplicate"] for r in merged))
                    if expected is None:
                        expected = merged
                    self.assertEqual(merged, expected)

    def test_identifier_collision_still_combines_unambiguous_duplicates(self):
        one = Record(title="Shared title", doi="10.1000/one", pmid="1", source_ids=["A"])
        other = Record(title="Shared title", doi="10.1000/one", pmid="2", source_ids=["B"])
        duplicate = Record(title="Shared title", doi="10.1000/one", pmid="2",
                           source_ids=["C"], abstract="Only PMID 2 has this text.")
        for order in permutations((one, other, duplicate)):
            merged = merge_records(order)
            self.assertEqual({r.pmid: r.source_ids for r in merged}, {"1": ["A"], "2": ["B", "C"]})
            self.assertEqual([r.pmid for r in merged if r.abstract], ["2"])

    def test_rich_but_ambiguous_metadata_cannot_lend_text_to_a_conflicting_id(self):
        for field, alternatives in (("pmid", ["12", "13"]), ("pmcid", ["PMC12", "PMC13"]),
                                    ("year", ["2022", "2023"]), ("authors", [["W Lin"], ["Y Ma"]])):
            details = {"year": "2024", "authors": ["Other"], "pmid": "7", "pmcid": "PMC7"}
            del details[field]
            rows = [Record("Optical measurements", doi="10.1234/1", source_ids=[str(v)], **{field: v})
                    for v in alternatives]
            rows.append(Record("Optical measurements", doi="10.1234/1", source_ids=["unknown"],
                               abstract="Do not assign this text to either work.", **details))
            for order in permutations(rows):
                with self.subTest(field=field, order=[r.source_ids for r in order]):
                    merged = merge_records(order)
                    self.assertEqual(len(merged), 3)
                    self.assertEqual([r.source_ids for r in merged if r.abstract], [["unknown"]])
                    self.assertTrue(all(r.processing_warnings for r in merged))

    def test_joint_identifier_joins_two_consistent_sources_without_losing_author(self):
        rows = [
            Record("Optical measurements", doi="10.1234/1", pmid="1", source_ids=["index"]),
            Record("Optical measurements", doi="10.1234/1", authors=["Y Ma"], year="2022", source_ids=["a"]),
            Record("Optical measurements", pmid="1", pmcid="PMC10", year="2022", source_ids=["b"]),
        ]
        for order in permutations(rows):
            merged = merge_records(order)
            self.assertEqual(len(merged), 1)
            self.assertEqual(merged[0].authors, ["Y Ma"])
            self.assertEqual(merged[0].source_ids, ["a", "b", "index"])
            self.assertEqual(merged[0].pmcid, "PMC10")
            self.assertFalse(merged[0].processing_warnings)
        rows[2].year = "2023"
        for order in permutations(rows):
            self.assertEqual(len(merge_records(order)), 3)

    def test_source_order_does_not_change_which_nonempty_fields_are_retained(self):
        rows = [Record("Optical measurements", doi="10.1234/1", journal=journal)
                for journal in ("Journal B", "Journal A")]
        self.assertEqual(merge_records(rows), merge_records(reversed(rows)))

    def test_metadata_fingerprint_cannot_override_conflicting_pmcids(self):
        first = Record(title="Same article", pmcid="PMC1", year="2020", authors=["A"])
        second = Record(title="Same article", pmcid="PMC2", year="2020", authors=["A"])
        merged = merge_records([first, second])
        self.assertEqual(len(merged), 2)
        self.assertEqual(merged, merge_records([second, first]))
        self.assertTrue(all(r.duplicate_keys == [key_for(first)] for r in merged))

    def test_duplicate_links_exclude_self_but_keep_preexisting_and_shared_keys(self):
        rows = [Record(title="Index", doi="10.1000/a", duplicate_keys=["external:1"]),
                Record(title="Index", doi="10.1000/b", pmid="1"),
                Record(title="Index", doi="10.1000/b", pmid="2")]
        merged = merge_records(rows)
        self.assertEqual(len(merged), 3)
        for row in merged:
            self.assertEqual(row.duplicate_keys, (["doi:10.1000/b", "external:1"] if not row.pmid
                                                  else ["doi:10.1000/a", "doi:10.1000/b"]))
        self.assertEqual(rows[0].duplicate_keys, ["external:1"])

    def test_title_author_year_merge_is_order_independent(self) -> None:
        with_doi = Record(
            title="A useful paper",
            doi="10.1000/useful",
            year="2025", authors=["Test Author"],
            source_ids=["OpenAlex"],
        )
        without_doi = Record(
            title="A useful paper",
            abstract="longer abstract",
            year="2025", authors=["Test Author"],
            source_ids=["PubMed"],
        )
        forward = merge_records([without_doi, with_doi])
        reverse = merge_records(
            [
                Record(title="A useful paper", doi="10.1000/useful", year="2025", authors=["Test Author"], source_ids=["OpenAlex"]),
                Record(title="A useful paper", abstract="longer abstract", year="2025", authors=["Test Author"], source_ids=["PubMed"]),
            ]
        )
        self.assertEqual(len(forward), 1)
        self.assertEqual(len(reverse), 1)
        self.assertEqual(forward[0].doi, reverse[0].doi)
        self.assertEqual(forward[0].abstract, "longer abstract")
        self.assertEqual(set(forward[0].source_ids), {"OpenAlex", "PubMed"})

    def test_repository_version_is_linked_not_deleted_without_relation_metadata(self) -> None:
        records = [
            Record(title="Same work", doi="10.6084/m9.figshare.123.v1", source_ids=["repo"]),
            Record(title="Same work", doi="10.1186/journal-article", source_ids=["publisher"]),
        ]
        merged = merge_records(records)
        self.assertEqual(len(merged), 2)
        self.assertTrue(all(rec.duplicate_keys for rec in merged))

    def test_distinct_publisher_dois_with_same_title_are_preserved(self) -> None:
        merged = merge_records(
            [
                Record(title="Annual report", doi="10.1000/one"),
                Record(title="Annual report", doi="10.1000/two"),
            ]
        )
        self.assertEqual(len(merged), 2)


class EvidenceTests(unittest.TestCase):
    def test_yield_requires_target_in_same_sentence(self) -> None:
        text = (
            "Glucose reached 80 g/L in the feed. "
            "The D-pantothenic acid titer reached 22.5 g/L after 48 h."
        )
        matches = extract_target_yields(text)
        self.assertEqual(len(matches), 1)
        self.assertIn("22.5 g/L", matches[0])
        self.assertNotIn("80 g/L", matches[0])

    def test_supplement_dose_is_not_reported_as_yield(self) -> None:
        text = "Mice were supplemented with pantothenic acid at 5 g/L in drinking water."
        self.assertEqual(extract_target_yields(text), [])

    def test_subsection_does_not_reuse_global_yield(self) -> None:
        record = Record(
            title="D-pantothenic acid production",
            abstract="D-pantothenic acid reached 88 g/L.",
            final_yield="D-pantothenic acid reached 88 g/L.",
            results_excerpt="some results",
        )
        summary = subsection_summary_cn(
            record,
            "Enzyme activity",
            "The enzyme activity increased after mutation, without a product titer.",
        )
        self.assertNotIn("88 g/L", summary)

    def test_results_parser_prefers_last_heading_over_toc(self) -> None:
        text = (
            "Contents\nResults\nMethods\n"
            + "table of contents " * 30
            + "\n[[PAGE 4]]\n3 Results\n"
            + "D-pantothenic acid production improved under fermentation conditions. " * 8
            + "\n4 Conclusion\nDone."
        )
        excerpt = extract_results_like(text)
        self.assertTrue(excerpt.startswith("3 Results"))
        self.assertNotIn("Contents", excerpt)

    def test_result_excerpt_retains_pdf_page_provenance(self) -> None:
        text = (
            "\n[[PAGE 1]]\nIntroduction text. "
            "\n[[PAGE 2]]\n3 Results\n"
            + "D-pantothenic acid reached 10 g/L in fermentation. " * 8
            + "\n[[PAGE 3]]\n"
            + "D-pantothenic acid reached 12 g/L after optimization. " * 8
            + "\n4 Conclusion\nDone."
        )
        excerpt = extract_results_like(text)
        self.assertEqual(_pages_for_excerpt(text, excerpt), [2, 3])

    def test_following_section_does_not_contribute_a_page_to_results(self) -> None:
        body = "Results\nAll of the readings were recorded separately for each sample"
        text = "[[PAGE 2]]\n" + "Results\n\n" * 700 + body + "\n[[PAGE 3]]\n[[PAGE 4]]\nMethods\nOther."
        self.assertEqual(extract_results_like(text), body)
        self.assertEqual(_pages_for_excerpt(text, body), [2])


if __name__ == "__main__":
    unittest.main()
