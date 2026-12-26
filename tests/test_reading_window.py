"""Exercise the reading dialog's real callbacks without a display or a network."""
import sys
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from litsearch import access_batch, access_history, search_assistant


class _Value:
    def __init__(self, parent, value=False):
        self.value = value
        self.callbacks = []

    def get(self):
        return self.value

    def set(self, value):
        self.value = value
        for callback in self.callbacks:
            callback()

    def trace_add(self, mode, callback):
        self.callbacks.append(callback)


class ReadingWindowTests(unittest.TestCase):
    def test_unfinished_filter_keeps_hidden_picks_and_does_not_refill_an_empty_list(self):
        rows = tuple(access_batch.Choice(i, f"Title {i}", "2025", f"10.5555/test{i}", "", "", manual=i == 3)
                     for i in range(1, 5))
        catalog = access_batch.Catalog(Path("screen"), "0" * 64, rows, 0)
        parent, tk, worker = Mock(), Mock(), Mock()
        tk.StringVar.side_effect = lambda p: _Value(p, "")
        tk.BooleanVar.side_effect = _Value
        tk.Toplevel.return_value.after.side_effect = lambda delay, done: done()
        visible = []
        listing = tk.Listbox.return_value
        listing.delete.side_effect = lambda *_: visible.clear()
        listing.insert.side_effect = lambda _, row: visible.append(row)
        listing.curselection.side_effect = lambda: (0,) if visible else ()
        worker.submit.return_value.result.side_effect = [
            access_history.History(not_started=frozenset({2}), interrupted=frozenset({3})),
            access_history.History(attempted=frozenset({2, 3}))]

        def interact(dialog):
            checks = {v.kwargs["text"]: v.kwargs for v in tk.ttk.Checkbutton.call_args_list}
            buttons = {v.kwargs.get("text"): v.kwargs.get("command") for v in tk.ttk.Button.call_args_list}
            buttons[None]()  # Manually keep number 1 outside the filter.
            buttons["跳过已查…"]()
            self.assertEqual(len(visible), 4)
            checks["只看未完成"]["variable"].set(True)
            checks["只看未完成"]["command"]()
            self.assertEqual(len(visible), 2)
            self.assertIn("需手选", visible[1])
            buttons["补齐至 10 篇"]()
            self.assertEqual(len(visible), 2)
            self.assertIn("Title 1", visible[0])
            self.assertIn("Title 2", visible[1])
            buttons["清除推荐"]()
            self.assertEqual(len(visible), 2)
            buttons["跳过已查…"]()
            self.assertEqual(visible, [])
            buttons["取消跳过"]()
            self.assertEqual(len(visible), 4)
            buttons["核对发送内容…"]()

        tk.filedialog.askdirectory.side_effect = ["first", "second"]
        parent.wait_window.side_effect = interact
        with patch.dict(sys.modules, {"tkinter": tk}), patch.object(search_assistant, "_show_dialog"), \
                patch.object(search_assistant, "ThreadPoolExecutor", return_value=worker):
            picked = search_assistant._pick(parent, catalog)
        self.assertEqual(picked.choices, (rows[0],))

    def test_reading_list_refresh_and_balanced_selection(self):
        rows = tuple(access_batch.Choice(i, f"Title {i}", "2025", f"10.1371/journal.pone.{i:07d}", "", "")
                     for i in range(1, 12))
        extra = access_batch.Choice(12, "Public software", "2025", "10.21105/joss.01234", "", "")
        catalog = access_batch.Catalog(Path("screen"), "0" * 64, rows + (extra,), 0)
        parent, tk = Mock(), Mock()
        tk.StringVar.side_effect = lambda p: _Value(p, "")
        tk.BooleanVar.side_effect = _Value
        listing = tk.Listbox.return_value
        listing.curselection.return_value = (0,)

        def interact(dialog):
            checks = {v.kwargs["text"]: v.kwargs for v in tk.ttk.Checkbutton.call_args_list}
            buttons = {v.kwargs.get("text"): v.kwargs.get("command") for v in tk.ttk.Button.call_args_list}

            def toggle(text):
                box = checks[text]
                box["variable"].set(not box["variable"].get())
                if box.get("command"):
                    box["command"]()

            self.assertEqual(listing.insert.call_count, 12)
            self.assertIn("JOSS PDF", listing.insert.call_args.args[-1])
            toggle("同时获取公开 PDF")
            self.assertNotIn("JOSS", listing.insert.call_args.args[-1])
            toggle("同时获取公开 PDF")
            toggle("分散平台")
            toggle("优先全文线索")
            self.assertFalse(checks["分散平台"]["variable"].get())
            toggle("分散平台")
            self.assertTrue(checks["优先全文线索"]["variable"].get())
            buttons["补齐至 10 篇"]()
            self.assertTrue(checks["只看已选"]["variable"].get())
            self.assertIn("已选", listing.insert.call_args.args[-1])
            self.assertIn("推荐", listing.insert.call_args.args[-1])
            buttons["清除推荐"]()
            self.assertFalse(checks["只看已选"]["variable"].get())
            self.assertFalse(any("已选" in v.args[-1] for v in listing.insert.call_args_list[-12:]))
            buttons[None]()  # First row selected by hand.
            buttons["补齐至 10 篇"]()
            toggle("只看已选")
            listing.curselection.return_value = (1,)
            buttons[None]()  # Remove an automatic selection, then add it by hand.
            buttons[None]()
            toggle("只看已选")
            buttons["清除推荐"]()
            remaining = [v.args[-1] for v in listing.insert.call_args_list[-12:] if "已选" in v.args[-1]]
            self.assertEqual(len(remaining), 2)
            self.assertIn("Title 1", remaining[0])
            self.assertIn("Title 2", remaining[1])
            self.assertFalse(any("推荐" in title for title in remaining))
            buttons["补齐至 10 篇"]()
            buttons["核对发送内容…"]()

        parent.wait_window.side_effect = interact
        with patch.dict(sys.modules, {"tkinter": tk}), patch.object(search_assistant, "_show_dialog"):
            picked = search_assistant._pick(parent, catalog)
        self.assertTrue(picked.include_pdf)
        self.assertEqual(len(picked.choices), 10)
        self.assertIn(extra, picked.choices)
        self.assertNotIn(extra.number, catalog.suggest(prefer_open=True, include_pdf=True))
