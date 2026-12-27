"""Pasting identifiers narrows the local picker. It cannot confirm a request."""
import sys
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock, patch

from litsearch import access_batch, search_assistant as ui, selected_checks
from litsearch.core import key_for
from litsearch.models import Record
from tests.test_reading_window import _Value


def paper(number, suffix, pmid=""):
    return access_batch.Choice(number, f"Paper {number}", "2026", f"10.5555/{suffix}", pmid, "")


class IdentifierPicks(unittest.TestCase):
    def setUp(self):
        self.rows = (paper(1, "a", "123"), paper(2, "aa", "1234"), paper(3, "a#b", "12345"))

    def test_exact_names_and_pmid_across_whole_catalog(self):
        match = ui._identifier_group
        self.assertEqual(match("10.5555/A#b\r\n\r\nPMID:123\r\n", self.rows, 5), {1, 3})
        self.assertIsNone(match("10.5555/a\n", self.rows, 5))
        self.assertIsNone(match("ordinary\nsearch text", self.rows, 5))
        self.assertIsNone(match("PMID:123", self.rows, 5))
        unicode_rows = (paper(4, "ß"), paper(5, "ss"))
        self.assertEqual(match("10.5555/ß\n10.5555/SS", unicode_rows, 5), {4, 5})

    def test_review_queue_keys_can_mix_with_raw_identifiers_without_resolving_links(self):
        match = ui._identifier_group
        keys = [key_for(Record(title="Test", doi="10.5555/A#B")), key_for(Record(title="Test", pmid="123"))]
        self.assertEqual(match("\r\n".join(keys), self.rows, 5), {1, 3})
        self.assertEqual(match("doi:10.5555/aa\ndoi:10.5555/a", self.rows, 5), {1, 2})
        self.assertEqual(match("10.5555/a\ndoi:10.5555/aa", self.rows, 5), {1, 2})
        self.assertIsNone(match(keys[0] + "\n", self.rows, 5))
        for second in ("metadata:0123", "doi:https://doi.org/10.5555/aa", "doi:10.5555/aa\t1234",
                       "10.5555/A", "pmid:123", "doi:10.5555/a%23b", "doi:10.5555/missing"):
            with self.subTest(second=second), self.assertRaisesRegex(ValueError, "第 2 行"):
                match("doi:10.5555/a\n" + second, self.rows, 5)
        with self.assertRaisesRegex(ValueError, "第 1 行"):
            match("doi:10.5555/a\ndoi:10.5555/aa", (*self.rows, paper(4, "a")), 5)
        with self.assertRaisesRegex(ValueError, "第 4 行"):
            match("\rdoi:10.5555/a\r\n   \r\nmetadata:abc", self.rows, 5)
        with self.assertRaisesRegex(ValueError, "最多选 2 条"):
            match("doi:10.5555/a\n\npmid:1234\ndoi:10.5555/a#b", self.rows, 2)

    def test_reject_the_whole_group_on_duplicate_ambiguous_or_missing(self):
        for second in ("10.5555/A", "PMID:123", "PMID:1230", "2026", "2", "Paper 2", "PMID:01234",
                       "10.5555/aa.", "10.5555/a%23b", "https://doi.org/10.5555/aa#b", "10.5555/aa\t2"):
            with self.subTest(second=second), self.assertRaisesRegex(ValueError, "第 2 行"):
                ui._identifier_group("10.5555/a\n" + second, self.rows, 5)
        for extra in (paper(4, "a"), paper(4, "other", "1234")):
            with self.subTest(extra=extra), self.assertRaises(ValueError):
                ui._identifier_group("10.5555/a\nPMID:1234", (*self.rows, extra), 5)
        with self.assertRaises(ValueError):
            ui._identifier_group("10.5555/a\n10.5555/aa\n10.5555/a#b", self.rows, 2)
        with self.assertRaises(ValueError):
            ui._identifier_group("10.5555/a\n" + "A" * 100_000, self.rows, 5)

    def pick(self, catalog, exercise):
        tk, parent = Mock(), Mock()
        tk.StringVar.side_effect = lambda p: _Value(p, "")
        tk.BooleanVar.side_effect = _Value
        visible = []
        listing = tk.Listbox.return_value
        listing.delete.side_effect = lambda *_: visible.clear()
        listing.insert.side_effect = lambda _, row: visible.append(row)
        listing.curselection.side_effect = lambda: (0,) if visible else ()

        def interact(_):
            buttons = {v.kwargs.get("text"): v.kwargs["command"] for v in tk.ttk.Button.call_args_list}
            checks = {v.kwargs["text"]: v.kwargs["variable"] for v in tk.ttk.Checkbutton.call_args_list}
            widget = tk.Entry if sys.platform == "win32" else tk.ttk.Entry
            widget.assert_called_once()
            entry = widget.call_args.kwargs["textvariable"]
            validate = tk.Toplevel.return_value.register.call_args.args[0]
            self.assertTrue(validate("X" * 8192))
            self.assertTrue(validate("X\n" + "X" * 1022))
            self.assertFalse(validate("X\r" + "X" * 1023))
            self.assertEqual(entry.get(), "")
            exercise(entry, buttons, checks, visible)
            buttons["核对发送内容…"]()

        parent.wait_window.side_effect = interact
        with patch.dict(sys.modules, {"tkinter": tk}), patch.object(ui, "_show_dialog"), \
                patch.object(ui, "_confirm", side_effect=AssertionError):
            return ui._pick(parent, catalog)

    def test_paste_waits_for_action_and_keeps_picks_across_filters(self):
        rows = tuple(selected_checks.Choice(i, f"Paper {i}", "2026", f"10.5555/t{i}", str(1230 + i),
                                           str(i) * 64, i <= 5, i > 5) for i in range(1, 8))
        catalog = selected_checks.Catalog(Mock(), "0" * 64, rows)

        def exercise(entry, buttons, checks, visible):
            buttons[None]()  # Manually selected paper 1.
            entry.set("PMID:1232\n10.5555/t6")
            self.assertFalse(visible)  # One belongs to the abstract gap list.
            entry.set("PMID:1233\n10.5555/t2")
            self.assertEqual(len(visible), 2)
            self.assertTrue(all("已选" not in row for row in visible))
            buttons[None]()
            self.assertEqual(len(visible), 3)
            self.assertTrue(checks["只看已选"].get())
            checks["只看已选"].set(False)
            checks["补查缺摘要 (2)"].set(True)
            entry.set("10.5555/t7\n10.5555/t6")
            buttons[None]()
            self.assertEqual(len(visible), 5)
            checks["只看已选"].set(False)
            checks["补查缺摘要 (2)"].set(False)
            entry.set("10.5555/t4\n10.5555/t5")
            self.assertFalse(visible)  # Limit includes choices on the other list.
            entry.set("")

        self.assertEqual(self.pick(catalog, exercise).choices, rows[:3] + rows[5:])

    def test_record_keys_only_filter_until_selected_and_use_current_catalog_order(self):
        rows = (selected_checks.Choice(2, "Current article", "2026", "10.5555/a", "123", "a" * 64, True),
                selected_checks.Choice(8, "Index only", "2025", "", "999", "b" * 64, True))
        catalog = selected_checks.Catalog(Mock(), "0" * 64, rows)

        def exercise(entry, buttons, checks, visible):
            entry.set("pmid:999\ndoi:10.5555/a")
            self.assertEqual(len(visible), 2)
            self.assertTrue(all("已选" not in row for row in visible))
            buttons[None]()
            self.assertTrue(checks["只看已选"].get())

        for platform in ("win32", "linux"):
            with self.subTest(platform=platform), patch.object(sys, "platform", platform):
                selection = self.pick(catalog, exercise)
                self.assertEqual(selection.choices, rows)
                self.assertEqual(selection.outgoing(), catalog.select((2, 8)).outgoing())

    def test_reading_manual_group_survives_clearing_suggestions(self):
        rows = (*self.rows, replace(paper(4, "manual"), manual=True))
        catalog = access_batch.Catalog(Path("screen"), "0" * 64, rows, 0)

        def exercise(entry, buttons, checks, visible):
            buttons["补齐至 10 篇"]()
            self.assertEqual(len(visible), 3)
            entry.set("doi:10.5555/aa\ndoi:10.5555/manual")
            self.assertFalse(visible)
            entry.set("PMID:1234\n10.5555/manual")
            self.assertFalse(visible)
            checks["只看已选"].set(False)
            self.assertEqual(len(visible), 2)
            buttons[None]()
            buttons["清除推荐"]()
            self.assertEqual(len(visible), 4)
            self.assertEqual(sum("已选" in row for row in visible), 2)
            entry.set("10.5555/a\n10.5555/missing")
            self.assertFalse(visible)
            entry.set("")

        self.assertEqual(self.pick(catalog, exercise).choices, (rows[1], rows[3]))

    def test_hidden_collision_and_invalid_columns_do_not_change_a_prior_pick(self):
        rows = tuple(selected_checks.Choice(i, f"Paper {i}", "2026", f"10.5555/t{i}",
                                           "123" if i != 2 else "124", "0" * 64, i < 3, i == 3)
                     for i in range(1, 4))
        catalog = selected_checks.Catalog(Mock(), "0" * 64, rows)

        def exercise(entry, buttons, checks, visible):
            buttons[None]()
            for value in ("PMID:123\n10.5555/t2", "10.5555/t1\t123\n10.5555/t2\t124",
                          "10.5555/t1\n10.5555/t2\n10.5555/t2"):
                entry.set(value)
                self.assertFalse(visible)
                entry.set("")
                self.assertEqual(len(visible), 2)
                self.assertEqual(sum("已选" in row for row in visible), 1)

        self.assertEqual(self.pick(catalog, exercise).choices, rows[:1])
