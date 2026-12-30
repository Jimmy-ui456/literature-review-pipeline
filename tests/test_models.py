from __future__ import annotations

import unittest
from dataclasses import dataclass, field
from unittest.mock import patch

from litsearch.models import Record


class RecordValidationTests(unittest.TestCase):
    def test_loads_legacy_row_and_ignores_unknown_fields(self) -> None:
        record = Record.from_dict({"title": "Paper", "doi": "10.1000/x", "legacy": 1})
        self.assertEqual(record.title, "Paper")
        self.assertFalse(hasattr(record, "legacy"))

    def test_rejects_wrong_list_type(self) -> None:
        with self.assertRaisesRegex(ValueError, "authors"):
            Record.from_dict({"title": "Paper", "authors": "One Author"})

    def test_batch_validation_builds_only_the_requested_records_with_independent_defaults(self):
        Record.from_dict({"title": "Prior"})
        with patch.object(Record, "__init__", autospec=True, side_effect=Record.__init__) as build:
            rows = [Record.from_dict({"title": f"Paper {i}"}) for i in range(4)]
        self.assertEqual(build.call_count, len(rows))
        rows[0].authors.append("A")
        rows[0].identity_checks.append({"status": "matched"})
        rows[0].evidence.append({"eligible": True})
        rows[0].review_status = "approved"
        for row in [*rows[1:], Record.from_dict({"title": "Later"})]:
            self.assertEqual((row.authors, row.identity_checks, row.evidence), ([], [], []))
            self.assertEqual(row.review_status, "pending")

    def test_repeated_validation_never_reuses_a_successful_value_check(self):
        good = {"title": "Study", "results_pages": [1], "relevance_score": 1,
                "source_notices": [{"source": "pubmed", "type": "incomplete"}]}
        for name, value in (("authors", ["A", 2]), ("results_pages", [True]), ("results_pages", [0]),
                            ("relevance_score", True), ("source_notices", [{"type": "incomplete"}]),
                            ("identity_checks", [None]), ("evidence", ["approved"]), ("title", "  ")):
            with self.subTest(name=name, value=value):
                Record.from_dict(good)
                with self.assertRaises(ValueError):
                    Record.from_dict({**good, name: value})

    def test_subclass_fields_are_validated_without_changing_base_schema(self):
        @dataclass
        class ExtendedRecord(Record):
            batch: int = 0
            temporary: str = field(init=False)

        row = {"title": "Study", "batch": 4}
        self.assertEqual(ExtendedRecord.from_dict(row).batch, 4)
        with self.assertRaisesRegex(ValueError, "batch"):
            ExtendedRecord.from_dict({**row, "batch": True})
        self.assertFalse(hasattr(Record.from_dict(row), "batch"))

    def test_clears_old_derived_values_but_keeps_source_metadata(self) -> None:
        record = Record(
            title="Paper",
            doi="10.1000/x",
            pdf_file="paper.pdf",
            final_yield="old",
            results_excerpt="old excerpt",
            method_result_cn="old summary",
            screening_reasons=["old reason"],
        )
        record.clear_derived_fields()
        self.assertEqual(record.title, "Paper")
        self.assertEqual(record.pdf_file, "paper.pdf")
        self.assertEqual(record.final_yield, "")
        self.assertEqual(record.results_excerpt, "")
        self.assertEqual(record.screening_reasons, [])


if __name__ == "__main__":
    unittest.main()
