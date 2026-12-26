"""Adversarial checks for the shared JSON reader."""
import json
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

from litsearch import jsonio
from litsearch.jsonio import _unique_object, loads


class StrictJSONTests(unittest.TestCase):
    def test_one_reader_decodes_many_documents_without_cross_document_state(self):
        raw = b'{"items":[1,2.5],"label":"ok"}'
        expected = {"items": [1, 2.5], "label": "ok"}
        with patch.object(json, "JSONDecoder", wraps=json.JSONDecoder) as make:
            reader = jsonio.JSONReader()
            first = reader.loads(raw)
            first["items"].clear()
            duplicate = r'{"name":1,"\u006eame":2}'
            with self.assertRaisesRegex(ValueError, "duplicate JSON key") as hidden:
                reader.loads(duplicate, diagnostic_keys=frozenset())
            self.assertNotIn("name", str(hidden.exception))
            with self.assertRaisesRegex(ValueError, "name"):
                reader.loads(duplicate, diagnostic_keys=frozenset({"name"}))
            for bad in (b"\xff", "1e999", "NaN", '"\\udfff"', "[" * 129 + "]" * 129, "{}{}"):
                with self.assertRaises(ValueError):
                    reader.loads(bad)
                self.assertEqual(reader.loads(raw), expected)
            self.assertEqual(make.call_count, 1)
        self.assertEqual(loads(raw), expected)

    def test_independent_readers_do_not_share_working_data(self):
        def run(index):
            reader = jsonio.JSONReader()
            for counter in range(8):
                value = {"id": index, "data": [counter, "𝛼"]}
                self.assertEqual(reader.loads(json.dumps(value).encode("utf-8-sig")), value)
                with self.assertRaises(ValueError):
                    reader.loads('{"id":1,"id":2}')
            return reader.loads("[]")

        with ThreadPoolExecutor(max_workers=4) as pool:
            lists = list(pool.map(run, range(12)))
        self.assertEqual(len({id(value) for value in lists}), len(lists))

    def test_standalone_hook_rejects_duplicate_without_echoing_key(self):
        raw = '{"evidence":[{"diagnostic_probe":1,"diagnostic_probe":2}]}'
        with self.assertRaisesRegex(ValueError, "duplicate JSON key") as caught:
            json.loads(raw, object_pairs_hook=_unique_object)
        self.assertNotIn("diagnostic_probe", str(caught.exception))
        self.assertNotIn("diagnostic_probe", repr(caught.exception))

    def test_unencodable_literal_and_escaped_text_fail_in_keys_and_values(self):
        for bad in ("\ud800", "\udfff", "\ud800\udfff", r"\uD800", r"\udFfF", r"\ud83dA"):
            for source in ('"%s"', '{"%s": [0]}', '[{"key": "%s"}]'):
                with self.subTest(bad=bad, source=source), self.assertRaisesRegex(ValueError, "invalid JSON input"):
                    loads(source % bad)
        for raw in (b'"\xed\xa0\x80"', br'{"\ud800":0}', br'[{"x":"\uDFFF"}]'):
            with self.subTest(raw=raw), self.assertRaisesRegex(ValueError, "invalid JSON input"):
                loads(raw)

    def test_unicode_escapes_and_brackets_inside_strings_do_not_hide_containers(self):
        value = {"测量𝑥": ["🙂", r"\ud800", "}{[" * 300, 1, None, False]}
        for ascii_only in (True, False):
            text = json.dumps(value, ensure_ascii=ascii_only)
            self.assertEqual(loads(text), value)
            self.assertEqual(loads(text.encode("utf-8-sig")), value)

    def test_nesting_limit_counts_containers_not_leaves(self):
        for leaf in ("null", r'"\ud83d\ude42"', '"数据"'):
            for count in (127, 128, 129):
                source = leaf
                for i in range(count):
                    source = "[" + source + "]" if i % 2 else '{"x":' + source + "}"
                for data in (source, source.encode()):
                    with self.subTest(leaf=leaf, count=count, byte_input=isinstance(data, bytes)):
                        if count <= 128:
                            self.assertEqual(loads(data), json.loads(data))
                        else:
                            with self.assertRaisesRegex(ValueError, "nesting exceeds 128"):
                                loads(data)

    def test_decoded_duplicate_keys_and_nonfinite_numbers_still_fail(self):
        for text in (r'[{"x":1,"\u0078":2}]', '{"测":1,"测":1}', "NaN", "Infinity", "-Infinity", "[1e9999]"):
            for source in (text, text.encode()):
                with self.subTest(source=source), self.assertRaises(ValueError):
                    loads(source)

    def test_empty_containers_count_at_the_boundary(self):
        for empty in ("[]", "{}"):
            self.assertTrue(loads("[" * 127 + empty + "]" * 127))
            with self.assertRaisesRegex(ValueError, "nesting exceeds 128"):
                loads("[" * 128 + empty + "]" * 128)
