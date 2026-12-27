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
            boxes = {v.kwargs["text"]: v.kwargs for v in tk.ttk.Checkbutton.call_args_list}
            checks = {label: box["variable"] for label, box in boxes.items()}

            def toggle_only():
                only = checks["只看已选"]
                only.set(not only.get())
                if command := boxes["只看已选"].get("command"):
                    command()

            buttons["只看已选"] = toggle_only
            widget = tk.Entry if sys.platform == "win32" else tk.ttk.Entry
            widget.assert_called_once()
            entry = widget.call_args.kwargs["textvariable"]
            entry.validate = tk.Toplevel.return_value.register.call_args.args[0]
            exercise(entry, buttons, checks, visible)
            buttons["核对发送内容…"]()

        parent.wait_window.side_effect = interact
        with patch.dict(sys.modules, {"tkinter": tk}), patch.object(ui, "_show_dialog"), \
                patch.object(ui, "_confirm", side_effect=AssertionError):
            return ui._pick(parent, catalog)

    def test_single_queue_key_is_exact_but_still_needs_a_manual_pick(self):
        rows = (*self.rows, paper(4, "ß"), paper(5, "ss"))
        checks = tuple(selected_checks.Choice(c.number, c.title, c.year, c.doi, c.pmid, "a" * 64, True)
                       for c in rows)

        def exercise(entry, buttons, filters, visible):
            for value, number in (("doi:10.5555/A", 1), (" doi:10.5555/a#b\r\n", 3),
                                  ("pmid:123", 1), ("pmid:1234\n", 2),
                                  ("doi:10.5555/ß", 4), ("doi:10.5555/SS", 5)):
                entry.set(value)
                self.assertEqual(len(visible), 1, value)
                self.assertIn(f"Paper {number}", visible[0])
                self.assertNotIn("已选", visible[0])
            entry.set("10.5555/a")
            self.assertEqual(len(visible), 3)  # Bare identifiers remain substring searches.
            entry.set("Paper")
            self.assertEqual(len(visible), 5)
            entry.set("pmid:1234")
            buttons[None]()
            self.assertFalse(filters["只看已选"].get())
            self.assertIn("已选", visible[0])
            buttons[None]()
            self.assertNotIn("已选", visible[0])
            entry.set("doi:10.5555/a#b")
            buttons[None]()

        for catalog in (selected_checks.Catalog(Mock(), "0" * 64, checks),
                        access_batch.Catalog(Path("screen"), "0" * 64, rows, 0)):
            with self.subTest(catalog=type(catalog)):
                self.assertEqual(self.pick(catalog, exercise).choices, catalog.choices[2:3])

    def test_single_key_cannot_match_a_title_or_ignore_a_hidden_collision(self):
        rows = (replace(self.rows[0], title="doi:10.5555/missing pmid:444"),
                self.rows[1], replace(paper(3, "a", "1234"), abstract_gap=True))
        catalog = access_batch.Catalog(Path("screen"), "0" * 64, rows, 0)

        def exercise(entry, buttons, filters, visible):
            buttons[None]()
            for value in ("doi:10.5555/missing", "pmid:444", "doi:10.5555/a", "pmid:1234"):
                entry.set(value)
                self.assertFalse(visible, value)
                buttons[None]()
            buttons["只看已选"]()
            entry.set("doi:10.5555/aa")
            self.assertFalse(visible)
            entry.set("")
            self.assertEqual(len(visible), 1)

        self.assertEqual(self.pick(catalog, exercise).choices, rows[:1])

    def test_rejected_edit_cannot_apply_the_previous_group_or_drop_a_pick(self):
        papers = tuple(paper(i, f"a{i}", str(100 + i)) for i in range(1, 6))
        checks = tuple(selected_checks.Choice(c.number, c.title, c.year, c.doi, c.pmid, "a" * 64, True)
                       for c in papers)

        def exercise(entry, buttons, filters, visible):
            buttons[None]()  # Keep paper 1, then preview papers 2 and 3.
            prior = "10.5555/a2\n10.5555/a3"
            entry.set(prior)
            self.assertEqual(len(visible), 2)
            self.assertFalse(entry.validate(prior + "\n" + "X" * 1024))
            self.assertEqual(entry.get(), prior)
            self.assertFalse(visible)
            buttons[None]()
            buttons["只看已选"]()
            self.assertFalse(visible)
            entry.set("")
            self.assertEqual(len(visible), 1)
            self.assertTrue(entry.validate("X" * 8192))
            self.assertTrue(entry.validate("X\n" + "X" * 1022))
            self.assertFalse(entry.validate("X\r" + "X" * 1023))
            self.assertEqual(entry.get(), "")
            self.assertFalse(visible)
            buttons[None]()
            if "同时获取公开 PDF" in filters:
                filters["同时获取公开 PDF"].set(False)
                self.assertFalse(visible)
            buttons["只看已选"]()
            self.assertEqual(len(visible), 5)
            entry.set("pmid:104\ndoi:10.5555/a5")
            buttons[None]()

        for catalog in (selected_checks.Catalog(Mock(), "0" * 64, checks),
                        access_batch.Catalog(Path("screen"), "0" * 64, papers, 0)):
            with self.subTest(catalog=type(catalog)):
                self.assertEqual([c.number for c in self.pick(catalog, exercise).choices], [1, 4, 5])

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
            buttons["只看已选"]()
            checks["补查缺摘要 (2)"].set(True)
            entry.set("10.5555/t7\n10.5555/t6")
            buttons[None]()
            self.assertEqual(len(visible), 5)
            buttons["只看已选"]()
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
            with patch.object(ui, "_identifier_group", wraps=ui._identifier_group) as match:
                buttons[None]()
                self.assertEqual([call.args[0] for call in match.call_args_list], [""])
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
            buttons["只看已选"]()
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
