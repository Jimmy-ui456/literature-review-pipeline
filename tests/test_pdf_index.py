"""Library lookup must stay cheap without losing alternatives for identity checks."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from litsearch.core import safe_pdf_name
from litsearch.models import Record
from litsearch.pdfs import PdfIndex, _legacy_pdf_name, link_existing_pdfs


class LibraryLookupTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve() / "library"
        self.record = Record(title="Noise in optical signals", doi="10.1234/laser--sensor.A")
        self.current = safe_pdf_name(self.record)
        self.stem = Path(self.current).stem

    def place(self, name):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"%PDF-1.7\n" + b"0" * 1024)
        return path

    def test_exact_names_precede_content_variants_then_legacy_with_stable_fallbacks(self):
        preferred = self.place("_litsearch_accepted/" + self.current)
        duplicate = self.place("local/" + self.current.swapcase()[:-4] + ".pdf")
        variant = self.place("_litsearch_accepted/" + self.stem + "--ab0123456789cdef-8744aafe.pdf")
        extra = self.place("local/" + self.stem + "--legacy-copy.pdf")
        legacy = self.place("_old/" + _legacy_pdf_name(self.record))
        self.place(self.stem + "-almost.pdf")
        self.place(self.stem[:-1] + "--not-the-same.pdf")
        remaining = [preferred, duplicate, variant, extra, legacy]
        index = PdfIndex.build(self.root)
        while remaining:
            self.assertEqual(index.find(self.record), remaining[0])
            self.assertEqual(list(index.matching_paths(self.record)), remaining)
            index.discard(remaining.pop(0))
        self.assertIsNone(index.find(self.record))
        self.assertEqual(list(index.matching_paths(self.record)), [])
        self.assertTrue(duplicate.exists())

    def test_added_and_replaced_candidates_are_visible_once(self):
        index = PdfIndex.build(self.root)
        variant = self.place(self.stem + "--abc.pdf")
        exact = self.place(self.current)
        for path in (variant, exact, variant, exact):
            index.add(path)
        self.assertEqual(list(index.matching_paths(self.record)), [exact, variant])
        index.discard(exact)
        self.assertEqual(index.find(self.record), variant)
        exact.write_bytes(b"%PDF-1.7\n" + b"1" * 1200)
        index.add(exact)
        self.assertEqual(index.find(self.record), exact)
        self.assertEqual(list(index.matching_paths(self.record)), [exact, variant])

    def test_no_hit_never_walks_the_library_again(self):
        for i in range(50):
            self.place(f"folder/file{i}.pdf")
        index = PdfIndex.build(self.root)
        with patch.object(Path, "resolve", side_effect=AssertionError("unrelated path accessed")):
            self.assertIsNone(index.find(self.record))
            self.assertEqual(list(index.matching_paths(self.record)), [])

    def test_lookup_keeps_both_delimiters_inside_a_doi(self):
        rec = Record(title="Optical signals", doi="10.1234/test_abcdabcdabcdabcd--a--b")
        filename = Path(safe_pdf_name(rec)).stem + "--feedfacefeedface.pdf"
        candidate = self.place(filename)
        index = link_existing_pdfs([rec], self.root)
        self.assertEqual(index.find(rec), candidate)
        self.assertEqual(rec.pdf_file, str(candidate))
        self.assertNotEqual(rec.pdf_identity_status, "matched")

    def test_removed_path_and_case_insensitive_extension(self):
        first = self.place("a/" + self.current)
        fallback = self.place("b/" + self.current.upper())
        index = PdfIndex.build(self.root)
        first.unlink()
        self.assertEqual(index.find(self.record), fallback)
        self.assertEqual(list(index.matching_paths(self.record)), [fallback])

    def test_redirection_outside_library_is_rejected_at_build_and_on_later_lookup(self):
        changed = self.place("a/" + self.current)
        fallback = self.place("b/" + self.current)
        outside = self.root.parent / "outside.pdf"
        outside.write_bytes(b"unrelated" * 150)
        original = Path.resolve
        index = PdfIndex.build(self.root)

        def redirected(path, *args, **kwargs):
            return outside if path == changed else original(path, *args, **kwargs)

        with patch.object(Path, "resolve", redirected):
            self.assertEqual(PdfIndex.build(self.root).paths, [fallback])
            self.assertEqual(PdfIndex.build(self.root, honor_rejections=False).paths, [fallback])
            self.assertEqual(index.find(self.record), fallback)
            self.assertEqual(list(index.matching_paths(self.record)), [fallback])
