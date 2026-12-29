"""Exercise the real save and reopen path with a small JSON byte budget."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from litsearch import synthesis, synthesis_draft
from litsearch.synthesis_sources import read_json


class SavedJsonSizeTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)

    def test_editor_limit_applies_to_the_download_not_the_outline_fields(self):
        from litsearch.synthesis_editor import editor
        from litsearch.synthesis_sources import Catalog

        markup = editor({"title": "中文", "points": []}, Catalog(), [])
        data = json.loads(markup.split('id="data">', 1)[1].split("</script>", 1)[0])
        self.assertEqual(data["maxBytes"], synthesis.MAX_SYNTHESIS_JSON_BYTES)
        self.assertEqual(data["maxBytes"], 16 * 1024 * 1024)
        self.assertNotIn("maxBytes", data["outline"])

    def test_reopen_when_only_the_formatted_manifest_exceeds_the_limit(self):
        title = '跨域  验证 "A" 𠀀'
        reference = self.root / "reference"
        expected = synthesis.prepare(reference, title=title)
        manifest = read_json(reference / "synthesis_manifest.json")
        limit = len(json.dumps(manifest, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
        self.assertLess((reference / "outline.json").stat().st_size, limit)
        self.assertGreater((reference / "synthesis_manifest.json").stat().st_size, limit)
        target = self.root / "target"
        with patch.object(synthesis, "MAX_SYNTHESIS_JSON_BYTES", limit), \
                patch.object(synthesis_draft, "read_json", lambda path: read_json(path, limit)):
            self.assertEqual(synthesis.prepare(target, title=title), expected)
            self.assertEqual(synthesis_draft.read_previous(target).outline["title"], title)
        self.assertEqual((target / "outline.json").read_bytes(), (reference / "outline.json").read_bytes())
        self.assertEqual((target / "synthesis_manifest.json").stat().st_size, limit)
        self.assertEqual(read_json(target / "synthesis_manifest.json", limit), manifest)

    def test_measure_formatted_outline_bytes_and_preserve_quoted_whitespace(self):
        path = self.root / "outline.json"
        value = {"title": "模型  𠀀", "terms": ["测试  集", 'a "b"', "x\\y", "a\nb"]}
        formatted = json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False) + "\n"
        reference = self.root / "reference.json"
        reference.write_text(formatted, encoding="utf-8")
        size = reference.stat().st_size
        with patch.object(synthesis, "MAX_SYNTHESIS_JSON_BYTES", size):
            synthesis._save(path, value)
        self.assertEqual(path.read_bytes(), reference.read_bytes())
        with patch.object(synthesis, "MAX_SYNTHESIS_JSON_BYTES", size - 1):
            synthesis._save(path, value)
        self.assertEqual(read_json(path, size - 1), value)

    def test_no_version_published_when_even_the_compact_manifest_is_too_large(self):
        target = self.root / "target"
        with patch.object(synthesis, "MAX_SYNTHESIS_JSON_BYTES", 1400), \
                patch.object(synthesis_draft, "read_json", lambda path: read_json(path, 1400)):
            with self.assertRaisesRegex(ValueError, "synthesis_manifest.json .*读取上限") as exc:
                synthesis.prepare(target, title="验证")
        self.assertIn("生成的版本记录", str(exc.exception))
        self.assertIn("1400 字节", str(exc.exception))
        self.assertFalse(target.exists())
        self.assertEqual(list(self.root.iterdir()), [])

    def test_case_folding_can_make_a_readable_outline_too_large_to_save(self):
        spec = synthesis.normalize_outline({"schema_version": 1, "title": "模型",
                                            "points": [{"id": "q", "section": "方法", "question": "结果"}]})
        spec["points"][0]["terms"] = ["İa"]
        original = json.dumps(spec, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        path = self.root / "edited.json"
        path.write_bytes(original)
        limit = len(original)
        self.assertEqual(read_json(path, limit), spec)
        target = self.root / "target"
        with patch.object(synthesis, "MAX_SYNTHESIS_JSON_BYTES", limit), \
                patch.object(synthesis_draft, "read_json", lambda file: read_json(file, limit)):
            message = rf"outline\.json 规范化后的大纲超出读取上限.*{limit + 1} 字节.*{limit} 字节"
            with self.assertRaisesRegex(ValueError, message):
                synthesis.prepare(target, outline_file=path)
        self.assertEqual(path.read_bytes(), original)
        self.assertEqual(list(self.root.iterdir()), [path])
