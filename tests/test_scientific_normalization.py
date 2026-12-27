"""Keep printed powers, adjacent subscript digits and fractions distinct during normalization."""
import unicodedata
import unittest

from litsearch import quantities


class ScientificNormalizationTests(unittest.TestCase):
    def test_preserves_printed_quantities_but_still_normalizes_other_text(self):
        for raw, expected in [
            ("Ａ 10⁻² μｍ², 1½", "A 10⁻² μm², 1½"),
            ("① ⁺ ⁻ Ｈ₂Ｏ", "1 + − H2O"),
            ("1₀₂ ₀₂9 ２₃ ₄٥", "1₀₂ ₀₂9 2₃ ₄٥"),
            ("A\u030a\u00a0\u2162 ５⅝", "Å III 5⅝"),
            ("10² 102 1½ 11⁄2", "10² 102 1½ 11⁄2"),
        ]:
            with self.subTest(raw=raw):
                self.assertEqual(quantities.normalize_scientific_text(raw), expected)

    def test_fast_path_agrees_with_splitting_at_every_protected_run(self):
        symbols = "⁰¹²³⁴⁵⁶⁷⁸⁹⁺⁻¼½¾⅐⅑⅒⅓⅔⅕⅖⅗⅘⅙⅚⅛⅜⅝⅞₀₁₂₃₄₅₆₇₈₉"
        for atom in (*symbols, "⁻⁰⁰", "⁺³", "₁₂", "Ⅳ", "Ａ", "⼀", "ﬀ", "\u0301", "🌐"):
            for left in ("", "x", "⁺", "9", "０", "π₃"):
                for right in ("", "A", "٥", "⁻", "4", "₉", "m²"):
                    raw = left + atom + right
                    parts = quantities._PROTECTED.split(raw)
                    if len(parts) > 1:
                        self.assertFalse(unicodedata.is_normalized("NFKC", raw), raw)
                    expected = "".join(p if i % 2 else unicodedata.normalize("NFKC", p)
                                       for i, p in enumerate(parts))
                    self.assertEqual(quantities.normalize_scientific_text(raw), expected, raw)

    def test_long_normal_prefix_does_not_hide_a_protected_run(self):
        prefix = "plain text " * 300
        for text, normalized in (("1₀", "1₀"), ("⁻²", "⁻²"), ("⁻ and 1₂", "− and 1₂"),
                                 ("H₂O and 3⅞", "H2O and 3⅞"), ("H₂O only", "H2O only")):
            self.assertEqual(quantities.normalize_scientific_text(prefix + text), prefix + normalized)
