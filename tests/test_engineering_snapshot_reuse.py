"""Snapshot text may be reused, but each claim still needs fresh bytes and its own checks."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from litsearch import engineering as eng


class SnapshotReuseTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.doc = self.root / "draft.txt"
        self.catalog = self.root / "sources.json"
        self.ledger = self.root / "claims.json"
        self.url = "https://example.org/synthetic"
        source = dict(id="s", citation="Synthetic fixture", urls=[self.url], kind="research",
                      access_level="full_text", audit_note="Synthetic observations")
        self.catalog.write_text(json.dumps(dict(schema_version=1, sources=[source])), encoding="utf8")
        self.raw = "Model A used 2 ms. Model B used 3 ms. Model C used 4 ms."

    def prepare(self, snapshots):
        checks, paragraphs = [], []
        for i, (name, raw) in enumerate(snapshots):
            path = self.root / name
            path.write_text(raw, encoding="utf8")
            quote = f"Model {chr(65 + i)} used {i + 2} ms."
            paragraphs.append(quote + " [1]")
            context = dict.fromkeys(eng.CONTEXT, "explicit fixture")
            context.update(metric="other", value=str(i + 2), unit="ms")
            checks.append(dict(paragraph_sha256=eng.text_digest(paragraphs[-1]), source_ids=["s"], context=context,
                               quote=quote, locator="Results", snapshot_path=name, snapshot_sha256=eng.digest(path),
                               source_url=self.url))
        self.doc.write_text("\n".join(paragraphs) + "\nReferences\n[1] " + self.url, encoding="utf8")
        self.ledger.write_text(json.dumps(dict(schema_version=1, document_sha256=eng.digest(self.doc),
                                               checks=checks)), encoding="utf8")

    def issues(self):
        result = eng.audit_report(self.doc, self.catalog, eng.load_protocol("wet_etch"), self.ledger)
        self.assertFalse(result["scientific_approval"])
        return [item["issues"] for item in result["quantity_checks"]]

    def test_equal_text_is_prepared_once_per_report_but_each_quote_is_checked(self):
        raw = self.raw.replace("3 ms", "9 ms")
        self.prepare([("first.txt", raw), ("copy.txt", raw), ("first.txt", raw)])
        with patch.object(eng, "norm_title", wraps=eng.norm_title) as norm:
            for count in (1, 2):
                self.assertEqual(self.issues(), [[], ["quote_or_locator_not_replayable"], []])
                self.assertEqual(sum(c.args == (raw,) for c in norm.call_args_list), count)

    def test_changed_or_missing_input_cannot_borrow_the_previous_result(self):
        self.prepare([("source.txt", self.raw)] * 3)
        read = eng._snapshot_text
        calls = []

        def replace(path, expected):
            if len(calls) == 1:
                path.write_text(self.raw.replace("3 ms", "9 ms"), encoding="utf8")
            elif len(calls) == 2:
                path.rename(path.with_suffix(".withdrawn"))
            calls.append(path)
            return read(path, expected)

        with patch.object(eng, "_snapshot_text", side_effect=replace):
            missing = ["source_snapshot_missing_or_changed"]
            self.assertEqual(self.issues(), [[], missing, missing])
            self.assertEqual(len(calls), 3)

    def test_replacement_with_its_own_valid_hash_is_checked_again(self):
        revised = self.raw.replace("3 ms", "9 ms")
        self.prepare([("first.txt", self.raw), ("other.txt", revised), ("first.txt", self.raw)])
        with patch.object(eng, "norm_title", wraps=eng.norm_title) as norm:
            self.assertEqual(self.issues(), [[], ["quote_or_locator_not_replayable"], []])
            self.assertEqual([c.args[0] for c in norm.call_args_list if c.args[0] in (self.raw, revised)],
                             [self.raw, revised, self.raw])

    def test_large_inputs_are_checked_without_retaining_their_text(self):
        raw = self.raw + "x" * (512 * 1024)
        self.prepare([("large.txt", raw)] * 2)
        with patch.object(eng, "norm_title", wraps=eng.norm_title) as norm:
            self.assertEqual(self.issues(), [[], []])
            self.assertEqual(sum(c.args == (raw,) for c in norm.call_args_list), 2)
