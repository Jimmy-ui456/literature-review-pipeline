"""Bounded XML feeds retain the source checks, root and end-of-document validation."""
import unittest
from unittest.mock import patch

from litsearch import jats_tables, xml_events


class JatsInputTests(unittest.TestCase):
    def test_chunk_boundaries_preserve_unicode_and_namespaces_without_a_full_text_stream(self):
        first = '<article xmlns:h="http://www.w3.org/1999/xhtml"><front><article-meta/></front><body>'
        last = '<h:p id="a">图😀&amp;β</h:p></body></article>'
        for chunk in (1, 7, 16 * 1024):
            gap = " " * (16 * 1024 - len(first) - 3)
            raw = (first + gap + last).encode()
            with self.subTest(chunk=chunk), patch.object(xml_events, "_CHUNK", chunk), \
                    patch("io.StringIO", side_effect=AssertionError("whole input copied")):
                for normalize in (True, False):
                    root = jats_tables._article(raw, normalize_xhtml=normalize)
                    tag = "p" if normalize else "{http://www.w3.org/1999/xhtml}p"
                    self.assertEqual(root.findtext("body/" + tag), "图😀&β")

    def test_early_rejections_and_final_validation(self):
        xml = b"<article><front><article-meta/></front></article>"
        for raw, error in ((b"", "Invalid JATS XML"), (b"<article>", "Invalid JATS XML"),
                           (xml + b" " * 16384 + b"<second/>", "Invalid JATS XML"),
                           (b"<article>" + b"<sec>" * 96, "structure exceeds limits"),
                           (b"<article xmlns:x='" + b"x" * 513 + b"'/>", "namespace exceeds limits"),
                           (b"<article xmlns:x='urn:other'><x:table/></article>", "Unsupported JATS namespace")):
            with self.subTest(error=error), self.assertRaisesRegex(ValueError, error):
                jats_tables._article(raw)
