import csv
import hashlib
import io
import json
import tempfile
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from unittest.mock import patch
from zipfile import ZipFile

from scripts import benchmark_screening as bench


def _files(include_second=True):
    labels = io.StringIO()
    text = csv.writer(labels)
    text.writerow(("openalex_id", "label_abstract_included", "label_included"))
    # Labels and works are deliberately in different orders. W3 is absent.
    for number, first, last in ((2, 0, 0), (1, 1, 0), (3, 1, 1)):
        text.writerow((f"https://openalex.org/W{number}", first, last))
    index = {"fiber": [18], "token": list(range(18)), "sensor": [19]}
    rows = [{"id": f"https://openalex.org/W{i}", "title": f"Private caption {i}",
             "open_access": {"is_oa": i == 1}, "abstract_inverted_index_cleaned": index}
            for i in (1, 2)]
    if not include_second:
        rows[1] = rows[0]
    archive = io.BytesIO()
    with ZipFile(archive, "w") as file:
        file.writestr("works_0_1.json", json.dumps(rows))
    return labels.getvalue().encode(), archive.getvalue()


class OfflineBenchmarkTests(unittest.TestCase):
    def test_label_mapping_paired_abstracts_missing_and_no_disclosure(self):
        labels, works = _files()

        def pinned(number, raw):
            return bench.File(number, len(raw), hashlib.sha256(raw).hexdigest())

        study = bench.Study("sample", "reserved", "example", ("optics", "fiber"), ("sensor",),
                            pinned(1, labels), pinned(2, works))
        with patch.object(bench, "STUDIES", (study,)), tempfile.TemporaryDirectory() as temporary:
            folder = Path(temporary)
            (folder / "1.csv").write_bytes(labels)
            (folder / "2.zip").write_bytes(works)
            output = folder / "scores.json"
            args = ["--data-dir", str(folder), "--output", str(output)]
            self.assertEqual(bench.main(args), 0)
            raw = output.read_bytes()
            data = json.loads(raw)
            self.assertEqual(data["pooled"], data["phases"]["reserved"])
            scores = data["pooled"]["screening"]
            self.assertEqual(data["pooled"]["unmatched_or_untitled"],
                             {"total": 1, "screening_positive": 1, "final_positive": 1})
            self.assertEqual(scores["available"]["expanded"]["tp"], 1)
            self.assertEqual(scores["available"]["expanded"]["tn"], 1)
            self.assertEqual(scores["available"]["primary"]["tp"], 0)
            self.assertEqual(scores["paired_title_only"]["both"]["recall"], 0)
            self.assertEqual(scores["paired_with_abstract"]["both"]["total"], 1)
            self.assertEqual(scores["paired_with_abstract"]["both"]["recall"], 1)
            self.assertIsNone(data["pooled"]["final"]["available"]["expanded"]["recall"])
            self.assertNotIn(b"Private caption", raw)
            self.assertNotIn(b"token", raw)
            self.assertNotIn(b"openalex.org", raw)
            with redirect_stderr(io.StringIO()):
                self.assertEqual(bench.main(args), 1)
            self.assertEqual(output.read_bytes(), raw)
            (folder / "2.zip").write_bytes(works[:-1] + b"!")
            with self.assertRaisesRegex(ValueError, "4.0"):
                bench.benchmark(folder)

    def test_reject_duplicate_incomplete_and_nonbinary_data(self):
        labels, works = _files(False)
        with self.assertRaisesRegex(ValueError, "书目"):
            list(bench._joined(labels, works))
        for changed in (labels.replace(b"W2", b"W1"), labels.replace(b",1,0", b",,0")):
            with self.assertRaisesRegex(ValueError, "标签文件"):
                list(bench._joined(changed, works))
        with self.assertRaisesRegex(ValueError, "词序"):
            bench._abstract({"abstract_inverted_index_cleaned": {"word": [1]}, "open_access": {"is_oa": True}})
        self.assertEqual(bench._abstract({"abstract_inverted_index_cleaned": {"short": [0]},
                                          "open_access": {"is_oa": True}}), "")
