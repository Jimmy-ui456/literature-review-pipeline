"""Desktop front end for explicitly approved public keyword searches."""
from __future__ import annotations

import argparse
import sys
import webbrowser
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from queue import Empty, SimpleQueue
from threading import Event

from . import access_batch, access_history, access_shelf, arxiv_search, public_search, selected_checks
from .article_ids import valid_pmid
from .core import norm_doi
from .library_assistant import _GREEN, _INK, _PAPER, _theme
from .quantities import normalize_search_text

_WARNING = "#8a4c05"
_ERROR = "#a12817"
_GROUP_LENGTH = 1024
_GROUP_TOO_LONG = f"多行查找最多 {_GROUP_LENGTH} 个字符，请分批粘贴。"


def _show_dialog(parent, dialog):
    dialog.bind("<Escape>", lambda _: dialog.destroy())
    dialog.update_idletasks()
    width = min(dialog.winfo_reqwidth(), parent.winfo_screenwidth() - 48)
    height = min(dialog.winfo_reqheight(), parent.winfo_screenheight() - 110)
    x = max(0, min(parent.winfo_rootx() + (parent.winfo_width() - width) // 2,
                   parent.winfo_screenwidth() - width - 20))
    y = max(0, min(parent.winfo_rooty() + (parent.winfo_height() - height) // 2,
                   parent.winfo_screenheight() - height - 90))
    dialog.geometry(f"{width}x{height}+{x}+{y}")
    dialog.grab_set()


def _confirm(parent, query: public_search.Search | public_search.Supplement | public_search.SourceExpansion |
             public_search.RetrySelection | selected_checks.Selection | access_batch.Selection |
             arxiv_search.Query | arxiv_search.IdQuery | arxiv_search.Selection) -> bool:
    """Keep even long terms visible in a scrollable, read-only preview."""
    import tkinter as tk
    from tkinter import ttk

    accepted = False
    dialog = tk.Toplevel(parent)
    dialog.title("核对发送内容")
    dialog.transient(parent)
    dialog.configure(background="white")
    body = ttk.Frame(dialog, padding=18)
    body.pack(fill="both", expand=True)
    checking = isinstance(query, selected_checks.Selection)
    reading = isinstance(query, access_batch.Selection)
    heading = "核对将要发送的编号" if checking or reading or isinstance(
        query, (arxiv_search.Selection, arxiv_search.IdQuery)) else "以下检索词将通过网络发送"
    ttk.Label(body, text=heading, style="Head.TLabel").pack(anchor="w")
    buttons = ttk.Frame(body)
    buttons.pack(side="bottom", fill="x", pady=(14, 0))

    def approve():
        nonlocal accepted
        accepted = True
        dialog.destroy()

    cancel = ttk.Button(buttons, text="返回修改", command=dialog.destroy)
    cancel.pack(side="left")
    if reading:
        action = "确认获取全文"
    elif checking:
        action = "确认核验"
    elif isinstance(query, (public_search.Supplement, public_search.SourceExpansion)):
        action = "确认联网补查"
    elif isinstance(query, public_search.RetrySelection):
        action = "确认补查"
    elif isinstance(query, (arxiv_search.Query, arxiv_search.IdQuery)):
        action = "确认查 arXiv"
    elif isinstance(query, arxiv_search.Selection):
        action = "确认核对作者稿"
    elif query.more:
        action = "确认续查"
    else:
        action = "确认补查" if query.capture else "确认联网"
    ttk.Button(buttons, text=action, style="Go.TButton", command=approve).pack(side="right")
    preview = query.preview()
    panel = ttk.Frame(body)
    panel.pack(fill="both", expand=True, pady=(12, 0))
    area = tk.Text(panel, width=52, height=min(17, preview.count("\n") + 2), wrap="char",
                   font=ttk.Style(parent).lookup(".", "font"), fg=_INK, bg=_PAPER,
                   relief="flat", padx=12, pady=10, spacing1=2, spacing3=2)
    scroll = ttk.Scrollbar(panel, command=area.yview)
    scroll.pack(side="right", fill="y")
    area.configure(yscrollcommand=scroll.set)
    area.pack(fill="both", expand=True)
    area.insert("1.0", preview)
    area.configure(state="disabled")
    _show_dialog(parent, dialog)
    cancel.focus_set()
    parent.wait_window(dialog)
    return accepted


def _identifier_group(text: str, choices: tuple[access_batch.Choice | selected_checks.Choice, ...],
                      maximum: int) -> set[int] | None:
    """Match a pasted column against the full catalog, including rows hidden by filters."""
    if "\n" not in text and "\r" not in text:
        return None
    if len(text) > _GROUP_LENGTH:
        raise ValueError(_GROUP_TOO_LONG)
    # Keep blank lines for diagnostics. Strip only the DOI prefix produced by
    # record_key, so pasted links and unrelated metadata keys stay invalid.
    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    for index in range(len(lines)):
        value = lines[index].strip(" ")
        lines[index] = value[4:] if value.startswith("doi:10.") else value
    count = len(lines) - lines.count("")
    if count < 2 or not any(s.startswith("10.") or s[:5].lower() == "pmid:" for s in lines):
        return None
    if count > maximum:
        raise ValueError(f"每次最多选 {maximum} 条，请分批粘贴。")
    requested = {}
    for line in range(1, len(lines) + 1):
        value = lines[line - 1]
        if not value:
            continue
        if value.startswith("10."):
            key = norm_doi(value)
        else:
            pmid = value[5:].strip(" ") if value[:5].lower() == "pmid:" else ""
            key = pmid if valid_pmid(pmid) else ""
        if not key:
            raise ValueError(f"第 {line} 行请填写完整 DOI 或 PMID:数字。")
        if key in requested:
            raise ValueError(f"第 {line} 行编号重复。")
        requested[key] = line
    matches = {}
    for choice in choices:
        if choice.doi not in requested and choice.pmid not in requested:
            continue
        for key in (choice.doi, choice.pmid):
            if key in requested:
                if key in matches:
                    raise ValueError(f"第 {requested[key]} 行对应多条记录，请单独核对。")
                matches[key] = choice.number
    numbers = set()
    for key, line in requested.items():
        if key not in matches:
            raise ValueError(f"第 {line} 行在这批记录中没有匹配项。")
        if matches[key] in numbers:
            raise ValueError(f"第 {line} 行与前面一行指向同一条记录。")
        numbers.add(matches[key])
    return numbers


def _queue_choice(text: str, choices: tuple[access_batch.Choice | selected_checks.Choice, ...]
                  ) -> access_batch.Choice | selected_checks.Choice | None:
    """Resolve one explicit queue key before applying visibility filters. Never pick it."""
    value = text.strip(" \r\n")
    if value.startswith("doi:10."):
        key = norm_doi(value[4:])
    elif value.startswith("pmid:") and valid_pmid(value[5:]):
        key = value[5:]
    else:
        return None
    if not key:
        return None
    match = None
    for choice in choices:
        if choice.doi == key or choice.pmid == key:
            if match is not None:
                raise ValueError("编号对应多条记录，请单独核对。")
            match = choice
    if match is None:
        raise ValueError("编号在这批记录中没有匹配项。")
    return match


def _pick(parent, catalog: selected_checks.Catalog | access_batch.Catalog, *, last_reading=None
          ) -> selected_checks.Selection | access_batch.Selection | access_shelf.Request | None:
    """Filter locally and keep checked rows selected across different filters."""
    import tkinter as tk
    from tkinter import ttk

    dialog = tk.Toplevel(parent)
    reading = isinstance(catalog, access_batch.Catalog)
    dialog.title("获取开放全文" if reading else "选篇核验")
    dialog.transient(parent)
    dialog.configure(background="white")
    body = ttk.Frame(dialog, padding=16)
    body.pack(fill="both", expand=True)
    maximum = access_batch.MAX_SELECTED if reading else selected_checks.MAX_SELECTED
    font = ttk.Style(parent).lookup(".", "font")
    chosen: set[int] = set()
    suggested: set[int] = set()
    visible = []
    group = None
    group_error = ""
    rejected_edit = False
    answer = None
    labels = {(c.number, pick_pdf): c.reading_hint(pick_pdf)
              for c in catalog.choices for pick_pdf in (False, True)} if reading else {}
    index = []
    for c in catalog.choices:
        hint = labels[c.number, True].label if reading else ""
        fields = (c.title, str(c.year), c.identifiers, *getattr(c, "origins", ()), hint)
        index.append((c, normalize_search_text(" ".join(fields)).casefold()))
    gaps = sum(c.abstract_gap for c in catalog.choices)
    purpose = "获取开放全文" if reading else "核对书目、撤稿和更正"
    ttk.Label(body, text=f"选 1 至 {maximum} 条，{purpose}", style="Head.TLabel").pack(anchor="w")
    fields_hint = "题名、年份、编号或平台" if reading else "题名、年份或编号"
    ttk.Label(body, text=f"查{fields_hint}，双击或空格选。可贴 DOI、PMID:数字或 record_key 列。",
              style="Hint.TLabel").pack(anchor="w", pady=(3, 8))
    fields = ttk.Frame(body)
    fields.pack(fill="x")
    term, only = tk.StringVar(dialog), tk.BooleanVar(dialog)
    # On Windows the themed entry repeatedly lays out long pasted columns
    # while scrolling to the caret. Keep Tk's standard paste and key bindings.
    if sys.platform == "win32":
        entry = tk.Entry(fields, textvariable=term, relief="flat", highlightthickness=1,
                         highlightcolor=_GREEN, highlightbackground="#989e9f", bg="white", fg=_INK)
        entry.pack(side="left", fill="x", expand=True, ipady=4)
    else:
        entry = ttk.Entry(fields, textvariable=term)
        entry.pack(side="left", fill="x", expand=True)
    # Only a user click can dismiss a rejection with an empty search.
    # Programmatic picks set both fields and redraw once on term.set("").
    ttk.Checkbutton(fields, text="只看已选", variable=only,
                    command=lambda: refresh(switched=True)).pack(side="right", padx=(12, 0))
    missing = tk.BooleanVar(dialog, value=gaps == len(index))
    gap_filter = ttk.Checkbutton(fields, text=f"补查缺摘要 ({gaps})", variable=missing)
    if gaps:
        gap_filter.pack(side="right", padx=(12, 0))
    pdf = tk.BooleanVar(dialog, value=reading)
    repositories = tk.BooleanVar(dialog)
    prefer = tk.BooleanVar(dialog, value=reading)
    spread = tk.BooleanVar(dialog)
    history = access_history.History()
    histories: list[Path] = []
    other_lists: list[Path] = []
    goal = tk.StringVar(dialog)
    goal.set(str(maximum))
    loading = False

    def reset_history():
        nonlocal history
        history = access_history.History()
        unfinished.set(False)
        unfinished_filter.pack_forget()
        histories.clear()
        other_lists.clear()
        undo.configure(state="disabled")
        summary.configure(text="补齐保留已选。已查条目仍可手选重试。", foreground=_INK)
        refresh()

    def clear_suggestions():
        chosen.difference_update(suggested)
        suggested.clear()
        only.set(False)
        refresh()

    def make_shelf():
        nonlocal answer
        if not loading and histories:
            answer = access_shelf.Request(catalog, tuple(histories))
            dialog.destroy()

    def show_history():
        note = f"本批 {len(histories)} 份清单。{history.note()}" if histories else ""
        if other_lists:
            note += f"跨批对照 {len(other_lists)} 份清单，跳过 {len(history.other_pdf)} 篇已有出版版 PDF。"
        summary.configure(text=note, foreground=_INK)

    def load_history(*, across=False):
        from tkinter import filedialog
        nonlocal loading
        if loading:
            return
        folders = other_lists if across else histories
        start = folders[-1].parent if folders else last_reading
        options = {"initialdir": start} if start else {}
        prompt = "选择其他阅读清单，只跳过已有的出版版 PDF" if across else "选择同一次初筛的阅读清单文件夹"
        folder = filedialog.askdirectory(parent=dialog, title=prompt, mustexist=True, **options)
        if not folder:
            return
        loading = True
        skip.configure(state="disabled")
        deduplicate.configure(state="disabled")
        undo.configure(state="disabled")
        summary.configure(text="正在本机核对已取到的文件…", foreground=_INK)
        show()
        worker = ThreadPoolExecutor(max_workers=1)
        inspect = access_history.skip_existing_pdfs if across else access_history.inspect
        task = worker.submit(inspect, catalog, Path(folder), history)
        worker.shutdown(wait=False)

        def done():
            nonlocal loading, history
            if not task.done():
                dialog.after(90, done)
                return
            loading = False
            try:
                history = task.result()
                if Path(folder) not in folders:
                    folders.append(Path(folder))
                if histories:
                    unfinished_filter.pack(side="right", padx=(12, 0))
                show_history()
            except (OSError, ValueError):
                summary.configure(text="清单不匹配或已损坏，仍保留原选择。", foreground=_ERROR)
            skip.configure(state="normal")
            deduplicate.configure(state="normal")
            undo.configure(state="normal" if histories or other_lists else "disabled")
            refresh()

        dialog.after(90, done)

    def change_preference(*, from_spread=False):
        if from_spread and spread.get():
            prefer.set(True)
        elif not prefer.get():
            spread.set(False)
        refresh(position=(listing.curselection() or [0])[0])

    if reading:
        unfinished = tk.BooleanVar(dialog)
        unfinished_filter = ttk.Checkbutton(fields, text="只看未完成", variable=unfinished,
                                            state="disabled", command=lambda: refresh())
        ttk.Checkbutton(fields, text="补查作者稿和存档", variable=repositories).pack(side="right", padx=(12, 0))
        ttk.Checkbutton(fields, text="同时获取公开 PDF", variable=pdf).pack(side="right", padx=(12, 0))
        actions = ttk.Frame(body)
        actions.pack(fill="x", pady=(7, 0))
        suggest = ttk.Button(actions, text=f"补齐至 {maximum} 篇", command=lambda: fill())
        suggest.pack(side="left", padx=(0, 10))
        skip = ttk.Button(actions, text="跳过已查…", command=load_history)
        skip.pack(side="left", padx=(12, 6))
        deduplicate = ttk.Button(actions, text="跨批去重…", command=lambda: load_history(across=True))
        deduplicate.pack(side="left", padx=(0, 6))
        undo = ttk.Button(actions, text="取消跳过", command=reset_history, state="disabled")
        undo.pack(side="left")
        supplement = ttk.Button(actions, text="补选 PDF", command=lambda: fill(missing_pdf=True), state="disabled")
        supplement.pack(side="left", padx=(6, 0))
        shelf = ttk.Button(actions, text="生成总清单", command=make_shelf, state="disabled")
        shelf.pack(side="left", padx=(6, 0))
        modes = ttk.Frame(body)
        modes.pack(fill="x", pady=(7, 0))
        ttk.Label(modes, text="目标篇数").pack(side="left")
        target = ttk.Combobox(modes, width=3, values=tuple(range(1, maximum + 1)), textvariable=goal,
                              state="readonly")
        target.pack(side="left", padx=(5, 12))
        target.bind("<<ComboboxSelected>>", lambda _: show())
        ttk.Checkbutton(modes, text="优先全文线索", variable=prefer,
                        command=change_preference).pack(side="left")
        ttk.Checkbutton(modes, text="分散平台", variable=spread,
                        command=lambda: change_preference(from_spread=True)).pack(side="left", padx=12)
        spread_note = ttk.Label(modes, style="Hint.TLabel")
        spread_note.pack(side="left")
        summary = ttk.Label(body, text="“跳过已查”用于同次初筛。“跨批去重”只跳过其他清单已有的出版版 PDF。",
                            style="Hint.TLabel", wraplength=560, justify="left")
        summary.pack(fill="x", pady=(5, 0))
        ttk.Label(body, text="补齐按关键词分配名额。优先模式下请手选来信和评论。全文线索仍需核对。",
                  style="Hint.TLabel").pack(anchor="w", pady=(4, 0))
        if catalog.excluded:
            ttk.Label(body, text=f"已略过 {catalog.excluded} 篇缺少有效 DOI、重复或版本待查的记录。",
                      style="Hint.TLabel").pack(anchor="w", pady=(4, 0))

    def accept():
        nonlocal answer
        if chosen:
            answer = (catalog.select(chosen, include_pdf=pdf.get(), check_arxiv=repositories.get(),
                                     check_archives=repositories.get())
                      if reading else catalog.select(chosen))
            dialog.destroy()

    buttons = ttk.Frame(body)
    buttons.pack(side="bottom", fill="x", pady=(12, 0))
    ttk.Button(buttons, text="取消", command=dialog.destroy).pack(side="left")
    count = ttk.Label(buttons, style="Hint.TLabel")
    count.pack(side="left", padx=10)
    proceed = ttk.Button(buttons, text="核对发送内容…", style="Go.TButton", command=accept)
    proceed.pack(side="right")
    switch = ttk.Button(buttons, command=lambda: select_group() if group else toggle())
    switch.pack(side="right", padx=8)
    if reading:
        clear = ttk.Button(buttons, text="清除推荐", command=clear_suggestions)
        clear.pack(side="right")

    def panel(cls, **options):
        frame = ttk.Frame(body)
        frame.pack(side=options.pop("side"), fill="both", expand=cls is tk.Listbox, pady=(9, 0))
        widget = cls(frame, font=font, width=62, fg=_INK, relief="flat", **options)
        scroll = ttk.Scrollbar(frame, command=widget.yview)
        scroll.pack(side="right", fill="y")
        widget.configure(yscrollcommand=scroll.set)
        widget.pack(fill="both", expand=True)
        return widget

    detail = panel(tk.Text, side="bottom", wrap="char", height=3, bg=_PAPER, padx=8, pady=6)
    listing = panel(tk.Listbox, side="top", height=9, bg="white", selectmode="browse",
                    selectbackground=_GREEN, selectforeground="white", exportselection=False)

    def describe(text, *, error=False):
        detail.configure(state="normal", fg=_ERROR if error else _INK)
        detail.delete("1.0", "end")
        detail.insert("1.0", text)
        detail.configure(state="disabled")

    def validate_edit(value):
        nonlocal group, group_error, rejected_edit
        # Reject oversized columns before Tk scrolls through the pasted text.
        if len(value) > _GROUP_LENGTH and ("\n" in value or "\r" in value):
            # Tk may keep the old text or delete a highlighted range first.
            # Neither the old group nor a newly highlighted row is actionable.
            rejected_edit = True
            group = None
            group_error = _GROUP_TOO_LONG + " 本次输入未写入，已保留原选择。请重新输入，或清空后切换“只看已选”。"
            visible.clear()
            listing.delete(0, "end")
            show()
            return False
        return True

    entry.configure(validate="key", validatecommand=(dialog.register(validate_edit), "%P"))

    shown = None

    def show(_=None):
        nonlocal shown
        current = listing.curselection()
        c = visible[current[0]] if current else None
        # Toggling a pick leaves the frozen choice and its detail text unchanged.
        if c is None:
            describe(group_error or "没有符合条件的记录，请更换查找词或切换列表。", error=bool(group_error))
        elif c is not shown:
            note = f"{c.origin_note}\n" if reading and c.origins else ""
            describe(f"{c.identifiers}\n{note}{c.title}")
        shown = c
        if group:
            switch.configure(text=f"选中这 {len(group)} 条", state="normal" if c and not loading else "disabled")
        else:
            switch.configure(text="移出已选" if c and c.number in chosen else "选中这条",
                             state="normal" if c else "disabled")
        count.configure(text=f"显示 {len(visible)} 条　已选 {len(chosen)} / {maximum}", foreground=_INK)
        proceed.configure(state="normal" if chosen and not group and not group_error else "disabled")
        if reading:
            clear.configure(state="normal" if suggested and not loading else "disabled")
            hint_note = "清除推荐会保留手选。切换选项后可重新补齐。"
            if unfinished.get() and not only.get():
                hint_note = "保留全部已选项。请先确认原任务已停止。"
            elif spread.get() and chosen:
                platforms = {labels[n, pdf.get()].platform for n in chosen} - {""}
                hint_note = f"已选含 {len(platforms)} 个平台线索，实际获取结果待查。"
            spread_note.configure(text=hint_note)
            available = set()
            suggest.configure(text=f"补齐至 {goal.get()} 篇")
            if not loading and not group and len(chosen) < int(goal.get()):
                prioritize = prefer.get()
                available = {c.number for c in visible if c.number not in chosen and not (prioritize and c.manual)}
            suggest.configure(state="disabled" if available.issubset(history.skip) else "normal")
            can_fill = not available.isdisjoint(history.missing_pdf - history.other_pdf)
            supplement.configure(state="normal" if can_fill else "disabled")
            shelf.configure(state="normal" if histories and not loading else "disabled")

    def refresh(*_, position=0, edited=False, switched=False):
        nonlocal history, group, group_error, rejected_edit
        text = term.get()
        if rejected_edit and not (edited or (switched and not text)):
            show()
            return
        rejected_edit = False
        selected_only, show_gaps = only.get(), missing.get()
        subset = None
        if reading:
            if unfinished.get() and not selected_only:
                if history.pending_lists:
                    history = history.check_pending()
                    show_history()
                subset = history.unfinished
            unfinished_filter.configure(state="normal" if histories and not selected_only else "disabled")
        gap_filter.configure(state="disabled" if selected_only or subset is not None or gaps == len(index) else "normal")
        if selected_only:
            subset = chosen
        group_error = ""
        try:
            group = _identifier_group(text, catalog.choices, maximum)
            single = None if group else _queue_choice(text, catalog.choices)
        except ValueError as exc:
            group, single, group_error = None, None, str(exc)
        if group and len(chosen | group) > maximum:
            group_error = f"连同已选超过 {maximum} 条。请减少编号或先移出部分已选项。"
        if not group_error:
            rows = ((single, ""),) if single else index
            needle = "" if group or single else normalize_search_text(text).strip().casefold()
            visible[:] = [c for c, label in rows if (c.number in group if group else needle in label)
                          and (c.number in subset if subset is not None else c.abstract_gap == show_gaps)]
            if (group and len(visible) != len(group)) or (single and not visible):
                group_error = "有编号不在当前列表，请核对筛选条件或分批选取。"
        if group_error:
            group = None
            group_error += " 已保留原选择。"
            visible.clear()
        listing.delete(0, "end")
        if reading:
            include_pdf, prioritize = pdf.get(), prefer.get()
        for c in visible:
            flag = "已选" if c.number in chosen else "　　"
            kind = "未保留 · 缺摘要 · " if c.abstract_gap else "" if c.retained else "撤回待查 · "
            if reading:
                hint = labels[c.number, include_pdf].label
                if c.number in suggested:
                    flag = "已选·推荐"
                kind = "需手选 · " if prioritize and c.manual else f"{hint}线索 · " if hint else ""
                if label := history.label(c.number):
                    kind = label + " · " + ("需手选 · " if unfinished.get() and prioritize and c.manual else "")
            listing.insert("end", f"{flag}  {c.number}　{c.year or '—'}  {kind}{c.title}")
        if visible:
            pos = min(position, len(visible) - 1)
            listing.selection_set(pos)
            listing.activate(pos)
            listing.see(pos)
        show()

    def select_group():
        if group and not loading:
            chosen.update(group)
            suggested.difference_update(group)
            only.set(True)
            term.set("")

    def fill(*, missing_pdf=False):
        picks = catalog.suggest(int(goal.get()), keep=chosen, visible=(c.number for c in visible),
                                prefer_open=prefer.get(), history=history, missing_pdf=missing_pdf,
                                include_pdf=pdf.get(), spread_platforms=spread.get())
        suggested.update(n for n in picks if n not in chosen)
        chosen.update(picks)
        if missing_pdf:
            pdf.set(True)
            summary.configure(text="保留已选，已勾选整批获取 PDF。发送前仍可调整，联网时会重新核对正文和许可。",
                              foreground=_INK)
        only.set(True)
        term.set("")

    def toggle(event=None):
        current = listing.curselection()
        if current:
            number = visible[current[0]].number
            if number in chosen:
                chosen.remove(number)
                suggested.discard(number)
            elif len(chosen) == maximum:
                count.configure(text=f"最多选 {maximum} 条", foreground=_WARNING)
                return "break"
            else:
                chosen.add(number)
            refresh(position=current[0])
        return "break"

    term.trace_add("write", lambda *_: refresh(edited=True))
    missing.trace_add("write", refresh)
    if reading:
        pdf.trace_add("write", lambda *_: refresh(position=(listing.curselection() or [0])[0]))
    listing.bind("<<ListboxSelect>>", show)
    listing.bind("<Double-Button-1>", toggle)
    listing.bind("<space>", toggle)
    refresh()
    _show_dialog(parent, dialog)
    entry.focus_set()
    parent.wait_window(dialog)
    return answer


def _pick_sources(parent, choices: public_search.SourceChoices):
    """Select additional first pages without changing the existing request scope."""
    import tkinter as tk
    from tkinter import ttk

    answer = None
    dialog = tk.Toplevel(parent)
    dialog.title("加查来源")
    dialog.transient(parent)
    body = ttk.Frame(dialog, padding=16)
    body.pack(fill="both", expand=True)
    ttk.Label(body, text="选择还没查过的途径", style="Head.TLabel").pack(anchor="w")
    previous = choices.previous
    note = f"沿用上次的 {len(previous.terms)} 个公开词，每词每条途径最多取前 {previous.page_size} 条。"
    ttk.Label(body, text=note, style="Hint.TLabel", wraplength=440).pack(anchor="w", pady=(6, 8))
    flags = {k: tk.BooleanVar(dialog, False) for k in choices.available}
    journals = tk.BooleanVar(dialog, False)
    controls = {}

    def selected():
        return tuple(k for k, var in flags.items() if var.get())

    def update():
        if "crossref" in flags:
            enabled = flags["crossref"].get()
            if not enabled:
                journals.set(False)
                flags["crossref_publishers"].set(False)
            controls["crossref_publishers"].configure(state="normal" if enabled else "disabled")
            journal_filter.configure(state="normal" if enabled else "disabled")
        if "europepmc" in flags:
            enabled = flags["europepmc"].get()
            if not enabled:
                flags["europepmc_open"].set(False)
            controls["europepmc_open"].configure(state="normal" if enabled else "disabled")
        count = len(selected()) * len(previous.terms)
        accept.configure(state="normal" if count else "disabled")
        hint.configure(text=f"最多新增 {count} 次请求。下一步核对发送内容，原文件不变。")

    def choose():
        nonlocal answer
        answer = choices.select(selected(), journal_only=journals.get())
        dialog.destroy()

    for key, label in choices.available.items():
        cb = ttk.Checkbutton(body, text=label, variable=flags[key], command=update)
        cb.pack(anchor="w", pady=3)
        controls[key] = cb
        if key == "crossref":
            journal_filter = ttk.Checkbutton(body, text="Crossref 仅查期刊文章", variable=journals)
            journal_filter.pack(anchor="w", padx=(22, 0))
    hint = ttk.Label(body, style="Hint.TLabel", wraplength=440)
    hint.pack(anchor="w", pady=(10, 0))
    buttons = ttk.Frame(body)
    buttons.pack(fill="x", pady=(14, 0))
    ttk.Button(buttons, text="取消", command=dialog.destroy).pack(side="left")
    accept = ttk.Button(buttons, text="核对发送内容…", command=choose, style="Go.TButton")
    accept.pack(side="right", padx=(20, 0))
    update()
    _show_dialog(parent, dialog)
    parent.wait_window(dialog)
    return answer


def _multi_list(parent, body, size: int, width: int = 58):
    import tkinter as tk
    from tkinter import ttk

    panel = ttk.Frame(body)
    panel.pack(fill="both", expand=True)
    listing = tk.Listbox(panel, width=width, height=min(10, max(3, size)),
                         selectmode="multiple", exportselection=False, activestyle="dotbox",
                         font=ttk.Style(parent).lookup(".", "font"), fg=_INK, bg=_PAPER,
                         selectbackground=_GREEN, selectforeground="white")
    vertical = ttk.Scrollbar(panel, command=listing.yview)
    vertical.pack(side="right", fill="y")
    horizontal = ttk.Scrollbar(panel, orient="horizontal", command=listing.xview)
    horizontal.pack(side="bottom", fill="x")
    listing.configure(yscrollcommand=vertical.set, xscrollcommand=horizontal.set)
    listing.pack(fill="both", expand=True)
    return listing


def _pick_authors(parent, catalog: arxiv_search.Catalog):
    import tkinter as tk
    from tkinter import ttk

    dialog = tk.Toplevel(parent)
    dialog.title("核对 arXiv 作者稿")
    dialog.transient(parent)
    body = ttk.Frame(dialog, padding=16)
    body.pack(fill="both", expand=True)
    limit = arxiv_search.MAX_CHECKS
    ttk.Label(body, text=f"选择 1 至 {limit} 篇，序号与作者稿检索结果一致", style="Head.TLabel").pack(anchor="w")
    ttk.Label(body, text="先核对版本页。作者稿不会进入正式出版物清单。", style="Hint.TLabel").pack(anchor="w")
    buttons = ttk.Frame(body)
    buttons.pack(side="bottom", fill="x", pady=(12, 0))
    want_pdf = tk.BooleanVar(dialog, False)
    check_doi = tk.BooleanVar(dialog, False)
    crossref = ttk.Checkbutton(body, text="向 Crossref 核对首页 DOI（仅在官方题录缺失时）",
                               variable=check_doi, state="disabled")

    def toggle_pdf():
        if not want_pdf.get():
            check_doi.set(False)
        crossref.configure(state="normal" if want_pdf.get() else "disabled")

    ttk.Checkbutton(body, text="同时保存已确认 CC BY 4.0 或 CC0 1.0 的作者稿 PDF", variable=want_pdf,
                    command=toggle_pdf).pack(anchor="w")
    crossref.pack(anchor="w", padx=(18, 0))
    listing = _multi_list(parent, body, len(catalog.rows), 68)
    for i, (paper, _) in enumerate(catalog.rows, 1):
        listing.insert("end", f"{i}　{paper.identifier}　{paper.title}")
    selection = None

    def choose():
        nonlocal selection
        numbers = [i + 1 for i in listing.curselection()]
        if 1 <= len(numbers) <= limit:
            selection = catalog.select(numbers, pdf=want_pdf.get(), check_doi=check_doi.get())
            dialog.destroy()

    def update(_=None):
        count = len(listing.curselection())
        submit.configure(text=f"下一步 · 已选 {count} 篇", state="normal" if 1 <= count <= limit else "disabled")

    ttk.Button(buttons, text="取消", command=dialog.destroy).pack(side="left")
    submit = ttk.Button(buttons, command=choose, style="Go.TButton")
    submit.pack(side="right")
    listing.bind("<<ListboxSelect>>", update)
    update()
    _show_dialog(parent, dialog)
    listing.focus_set()
    parent.wait_window(dialog)
    return selection


def _pick_retry(parent, query: public_search.Search):
    """Exclude refused and quota-limited sources by default. Confirmation remains a separate step."""
    import tkinter as tk
    from tkinter import ttk

    options = query.retry_options()
    answer = None
    dialog = tk.Toplevel(parent)
    dialog.title("选择补查项")
    dialog.transient(parent)
    body = ttk.Frame(dialog, padding=16)
    body.pack(fill="both", expand=True)
    ttk.Label(body, text="本次补查哪些请求？", style="Head.TLabel").pack(anchor="w")
    ttk.Label(body, text="单击选择或取消。限流和拒绝访问的平台默认不选，请确认服务已恢复并允许访问后再试。",
              style="Hint.TLabel", wraplength=540).pack(anchor="w", pady=(4, 10))
    buttons = ttk.Frame(body)
    buttons.pack(side="bottom", fill="x", pady=(10, 0))
    hint = ttk.Label(body, style="Hint.TLabel", wraplength=540)
    hint.pack(side="bottom", anchor="w", pady=(6, 0))
    listing = _multi_list(parent, body, len(options), 64)
    for row in options:
        listing.insert("end", f"{row.provider}  ·  {row.reason}  ·  第 {row.page} 页    {row.term}")
        if row.suggested:
            listing.selection_set(row.number - 1)

    def update(_=None):
        count = len(listing.curselection())
        proceed.configure(state="normal" if count else "disabled")
        hint.configure(text=f"选中 {count}/{len(options)} 项。已成功的页面将沿用，其他失败项仍可稍后补查。")

    def choose():
        nonlocal answer
        answer = query.retry(tuple(options[i].number for i in listing.curselection()))
        dialog.destroy()

    ttk.Button(buttons, text="取消", command=dialog.destroy).pack(side="left")
    proceed = ttk.Button(buttons, text="核对发送内容…", command=choose, style="Go.TButton")
    proceed.pack(side="right", padx=(20, 0))
    listing.bind("<<ListboxSelect>>", update)
    update()
    _show_dialog(parent, dialog)
    parent.wait_window(dialog)
    return answer


def _pick_spellings(parent, options: public_search.Spellings):
    """No preselection. A separate network preview is mandatory for a fresh query."""
    import tkinter as tk
    from tkinter import ttk

    answer = None
    dialog = tk.Toplevel(parent)
    dialog.title("补筛写法")
    dialog.transient(parent)
    body = ttk.Frame(dialog, padding=16)
    body.pack(fill="both", expand=True)
    ttk.Label(body, text="其他写法可能找回哪些记录？", style="Head.TLabel").pack(anchor="w")
    ttk.Label(body, text="单击选择，可多选。同一篇可能命中多个词，最终以去重后的清单为准。",
              style="Hint.TLabel", wraplength=550).pack(anchor="w", pady=(4, 10))
    buttons = ttk.Frame(body)
    buttons.pack(side="bottom", fill="x", pady=(10, 0))
    hint = ttk.Label(body, text="本机补筛会另存结果。联网检索会先请你核对发送内容。",
                     wraplength=550, style="Hint.TLabel")
    hint.pack(side="bottom", anchor="w", pady=(6, 0))
    example = ttk.Label(body, text="选择一行查看题名示例。", width=1, wraplength=550, justify="left")
    example.pack(side="bottom", fill="x", pady=(8, 0))
    listing = _multi_list(parent, body, len(options.choices))
    for row in options.choices:
        mark = "（已在本机补筛）" if row.term in options.search.local_terms else ""
        listing.insert("end", f"{row.records} 条 · 题名命中 {row.titles} 条    {row.term}{mark}")

    def show(_=None):
        selected = listing.curselection()
        for control in (offline, online):
            control.configure(state="normal" if selected else "disabled")
        if selected:
            current = listing.index("active")
            row = options.choices[current if current in selected else selected[-1]]
            example.configure(text=f"{row.term}  ·  {row.example}" if row.example else row.term)
        else:
            example.configure(text="选择一行查看题名示例。")
        available = 6 - len(options.search.local_terms)
        hint.configure(text=f"已选 {len(selected)} 项。还可在本机补筛 {available} 项。联网检索前会单独确认。",
                       foreground=_INK)

    def choose(new_search=False):
        nonlocal answer
        try:
            terms = tuple(options.choices[i].term for i in listing.curselection())
            answer = options.supplement(terms) if new_search else options.select(terms)
        except ValueError as exc:
            hint.configure(text=str(exc), foreground=_ERROR)
            return
        dialog.destroy()

    ttk.Button(buttons, text="取消", command=dialog.destroy).pack(side="left")
    offline = ttk.Button(buttons, text="仅在本机补筛", style="Go.TButton", command=choose)
    offline.pack(side="right")
    online = ttk.Button(buttons, text="只联网查选中的词…", command=lambda: choose(True))
    online.pack(side="right", padx=10)
    listing.bind("<<ListboxSelect>>", show)
    show()
    _show_dialog(parent, dialog)
    listing.focus_set()
    parent.wait_window(dialog)
    return answer


def _pick_batches(parent) -> tuple[Path, ...]:
    """Review independent keyword runs in order before replaying them offline."""
    import tkinter as tk
    from tkinter import filedialog, ttk
    from .search_collection import MAX_BATCHES

    dialog = tk.Toplevel(parent)
    dialog.title("合并初筛")
    dialog.transient(parent)
    body = ttk.Frame(dialog, padding=16)
    body.pack(fill="both", expand=True)
    ttk.Label(body, text=f"选择同一课题的 2 至 {MAX_BATCHES} 批原检索结果", style="Head.TLabel").pack(anchor="w")
    ttk.Label(body, text="每批选最后一次翻页或补查后的文件夹。第一批作为对照。\n"
              "本机重放后合并去重，使用所有原检索词重新初筛。不会联网或沿用审核决定。",
              style="Hint.TLabel", justify="left", wraplength=530).pack(anchor="w", pady=(5, 12))
    folders: list[Path] = []
    result = ()
    items = tk.Listbox(body, width=66, height=MAX_BATCHES, exportselection=False, activestyle="dotbox")
    scroll = ttk.Scrollbar(body, orient="horizontal", command=items.xview)
    items.configure(xscrollcommand=scroll.set)
    items.pack(fill="both", expand=True)
    scroll.pack(fill="x")
    hint = ttk.Label(body, text="请先添加第一批。", style="Hint.TLabel")
    hint.pack(anchor="w", pady=(8, 10))

    def update():
        accept.configure(state="normal" if len(folders) >= 2 else "disabled")
        add_button.configure(state="disabled" if len(folders) >= MAX_BATCHES else "normal")
        remove_button.configure(state="normal" if folders else "disabled")
        hint.configure(text=f"已选 {len(folders)} 批。合并结果另存为一个新文件夹。")

    def add():
        opts = {"initialdir": folders[-1].parent} if folders else {}
        path = filedialog.askdirectory(parent=dialog, title="选择原公开检索结果文件夹", mustexist=True, **opts)
        if not path:
            return
        folder = Path(path)
        if folder in folders:
            hint.configure(text="已经添加过这批结果。")
            return
        folders.append(folder)
        items.insert("end", f"{folder.name}    ·    {folder.parent}")
        items.selection_clear(0, "end")
        items.selection_set("end")
        update()

    def remove():
        if positions := items.curselection():
            folders.pop(positions[0])
            items.delete(positions[0])
            if folders:
                items.selection_set("end")
            update()

    def choose():
        nonlocal result
        result = tuple(folders)
        dialog.destroy()

    buttons = ttk.Frame(body)
    buttons.pack(fill="x")
    add_button = ttk.Button(buttons, text="添加检索…", command=add)
    add_button.pack(side="left")
    remove_button = ttk.Button(buttons, text="移出所选", command=remove)
    remove_button.pack(side="left", padx=8)
    accept = ttk.Button(buttons, text="在本机合并", command=choose, style="Go.TButton")
    accept.pack(side="right")
    ttk.Button(buttons, text="取消", command=dialog.destroy).pack(side="right", padx=8)
    update()
    _show_dialog(parent, dialog)
    parent.wait_window(dialog)
    return result


class SearchWindow:
    def __init__(self, root):
        import tkinter as tk
        from tkinter import ttk

        self.root = root
        self.worker = ThreadPoolExecutor(max_workers=1)
        self.job = self.result = None
        self.messages = SimpleQueue()
        self.stop = Event()
        self.parent = tk.StringVar(root)
        self.epmc = tk.BooleanVar(root, True)
        self.open_extra = tk.BooleanVar(root, False)
        self.publisher_extra = tk.BooleanVar(root, False)
        self.openalex = tk.BooleanVar(root, False)
        self.openaire = tk.BooleanVar(root, False)
        self.doaj = tk.BooleanVar(root, False)
        self.dblp = tk.BooleanVar(root, False)
        self.crossref = tk.BooleanVar(root, True)
        self.journals = tk.BooleanVar(root, False)
        self.page_size = tk.IntVar(root, public_search.PAGE_SIZES[0])
        self.controls = []
        root.title("公开文献检索")
        root.protocol("WM_DELETE_WINDOW", self.close)
        root.configure(background=_PAPER)
        _theme(root, ttk)
        compact = root.winfo_screenheight() < 400 + root.winfo_fpixels("260p")
        gap = 6 if compact else 12
        banner = ttk.Frame(root, style="Banner.TFrame")
        banner.pack(fill="x", padx=22, pady=gap)
        ttk.Label(banner, text="公开文献检索", style="Title.TLabel").pack(side="left")
        ttk.Label(banner, text="确认后才联网", style="Badge.TLabel").pack(side="right")
        self._button(banner, "查 arXiv…", self._arxiv).pack(side="left", padx=(18, 6))
        self._button(banner, "核对作者稿…", self._check_authors).pack(side="left")
        card = ttk.Frame(root, padding=(20, gap + 4))
        card.pack(fill="both", expand=True, padx=18, pady=(0, gap))
        ttk.Label(card, text="检索词每行一个，最多 6 行    ·    查 arXiv 也可粘贴最多 10 个编号", style="Head.TLabel").pack(anchor="w")
        ttk.Label(card, text="可分行填写同义词或不同拼写，例如 photonic crystal fiber 和 photonic crystal fibre。",
                  style="Hint.TLabel").pack(anchor="w", pady=(3, gap))
        entry = ttk.Frame(card)
        entry.pack(fill="both", expand=True)
        self.terms = tk.Text(entry, width=54, height=4 if compact else 6, wrap="word", undo=True,
                             font=ttk.Style(root).lookup(".", "font"), fg=_INK, relief="flat",
                             padx=8, pady=5, highlightthickness=1, highlightcolor=_GREEN,
                             highlightbackground="#a8bfbd")
        scroll = ttk.Scrollbar(entry, command=self.terms.yview)
        scroll.pack(side="right", fill="y")
        self.terms.configure(yscrollcommand=scroll.set)
        self.terms.pack(fill="both", expand=True)
        self.terms.bind("<Tab>", self._next)
        self.controls.append(self.terms)
        fields = ttk.Frame(card)
        fields.pack(fill="x", pady=(gap, 4))
        ttk.Label(fields, text="检索来源", style="Head.TLabel").pack(side="left", padx=(0, 12))
        for label, flag in (("Europe PMC", self.epmc), ("OpenAlex", self.openalex),
                            ("OpenAIRE", self.openaire), ("DOAJ 开放期刊", self.doaj), ("Crossref", self.crossref),
                            ("Crossref 仅查期刊文章", self.journals)):
            choice = ttk.Checkbutton(fields, text=label, variable=flag, command=self._sources)
            choice.pack(side="left", padx=(0, 12))
            self.controls.append(choice)
        self.filter = choice
        limits = ttk.Frame(card)
        limits.pack(fill="x")
        ttk.Label(limits, text="每次查询", style="Hint.TLabel").pack(side="left", padx=(0, 10))
        for size in public_search.PAGE_SIZES:
            option = ttk.Radiobutton(limits, text=f"前 {size} 条", variable=self.page_size, value=size)
            option.pack(side="left", padx=(0, 12))
            self.controls.append(option)
        self.open_filter = ttk.Checkbutton(limits, text="Europe PMC 另查开放全文（只取题录）",
                                           variable=self.open_extra)
        self.open_filter.pack(side="left")
        self.controls.append(self.open_filter)
        dblp = ttk.Checkbutton(limits, text="dblp 计算机科学", variable=self.dblp, command=self._sources)
        dblp.pack(side="left", padx=(12, 0))
        self.controls.append(dblp)
        self.publisher_filter = ttk.Checkbutton(limits, text="Crossref 补查出版平台", variable=self.publisher_extra)
        self.publisher_filter.pack(side="left", padx=(12, 0))
        self.controls.append(self.publisher_filter)
        target = ttk.Frame(card)
        target.pack(fill="x", pady=gap)
        ttk.Label(target, text="保存位置", style="Head.TLabel").pack(side="left", padx=(0, 12))
        self.path = ttk.Entry(target, textvariable=self.parent, width=25)
        self.path.pack(side="left", fill="x", expand=True)
        self.controls.append(self.path)
        self._button(target, "选择文件夹…", self._choose).pack(side="right", padx=(10, 0))
        actions = ttk.Frame(card)
        actions.pack(fill="x", pady=(0, gap))
        self.start = self._button(actions, "核对并检索…", self._new, style="Go.TButton")
        self.start.pack(side="left", padx=(0, 10))
        self.retry = self._button(actions, "补查失败项…", lambda: self._saved(True))
        self.retry.pack(side="left", padx=(0, 10))
        self.replay = self._button(actions, "离线重放…", lambda: self._saved(False))
        self.replay.pack(side="left")
        self._button(actions, "快照复核…", lambda: self._saved(False, snapshots=True)).pack(side="left", padx=(10, 0))
        self.add_sources = self._button(actions, "加查来源…", lambda: self._expand(sources=True))
        self.add_sources.pack(side="left", padx=(10, 0))
        self.spelling = self._button(actions, "补筛写法…", self._spellings)
        self.spelling.pack(side="left", padx=(10, 0))
        self.halt = ttk.Button(actions, text="停止后续请求", command=self._halt, state="disabled")
        self.halt.pack(side="right", padx=(12, 0))
        # Use each label's actual width instead of the theme's minimum for seven buttons.
        for button in actions.winfo_children():
            button.configure(width=0)
        ttk.Separator(card).pack(fill="x")
        self.status = ttk.Label(card, justify="left", width=1, anchor="w", wraplength=600, style="Hint.TLabel")
        self.status.pack(fill="x", pady=gap)
        self.status.bind("<Configure>", self._wrap_status)
        self._status("每次运行都会新建文件夹。请保留整个文件夹，方便下次重放、补查或再查一页。")
        links = ttk.Frame(card)
        links.pack(fill="x")
        self.report = ttk.Button(links, text="查看初筛结果", command=self._open, state="disabled")
        self.report.pack(side="left")
        self.folder = ttk.Button(links, text="打开结果文件夹", command=lambda: self._open(True), state="disabled")
        self.folder.pack(side="left", padx=10)
        self.combine = self._button(links, "合并初筛…", self._combine)
        self.combine.pack(side="left")
        self.read = self._button(links, "获取全文…", self._read)
        self.read.pack(side="right", padx=(10, 0))
        self.verify = self._button(links, "选篇核验…", self._verify)
        self.verify.pack(side="right")
        self._button(links, "重核原选篇…", self._recheck).pack(side="right", padx=(10, 10))
        self.more = self._button(links, "再查一页…", lambda: self._saved(True, advance=True))
        self.more.pack(side="right")
        for button in links.winfo_children():
            button.configure(width=0)
        root.update_idletasks()
        root.minsize(root.winfo_reqwidth(), root.winfo_reqheight() - 30)
        self.terms.focus_set()

    @staticmethod
    def _next(event):
        event.widget.tk_focusNext().focus_set()
        return "break"

    def _button(self, frame, text, command, **options):
        from tkinter import ttk
        button = ttk.Button(frame, text=text, command=command, **options)
        self.controls.append(button)
        return button

    def _sources(self):
        if not self.epmc.get():
            self.open_extra.set(False)
        self.open_filter.configure(state="normal" if self.epmc.get() else "disabled")
        if not self.crossref.get():
            self.journals.set(False)
            self.publisher_extra.set(False)
        self.publisher_filter.configure(state="normal" if self.crossref.get() else "disabled")
        self.filter.configure(state="normal" if self.crossref.get() else "disabled")

    def _status(self, text, color=_INK):
        self.status.configure(text=text, foreground=color)

    def _wrap_status(self, event):
        width = max(100, event.width - 4)
        if self.status.winfo_pixels(self.status.cget("wraplength")) != width:
            self.status.configure(wraplength=width)

    def _choose(self):
        from tkinter import filedialog
        path = filedialog.askdirectory(parent=self.root, title="选择保存位置，每次运行会新建文件夹", mustexist=True)
        if path:
            self.parent.set(path)
            self.path.xview_moveto(1)

    def _new(self):
        text = self.terms.get("1.0", "end-1c")
        if any(line.strip().lower().startswith("arxiv:") for line in text.splitlines()):
            self._status("查作者稿编号请点上方“查 arXiv”。本次没有发送任何内容。", _ERROR)
            return
        try:
            query = public_search.prepare(text, europepmc=self.epmc.get(),
                                          crossref=self.crossref.get(), journal_only=self.journals.get(),
                                          openalex=self.openalex.get(), openaire=self.openaire.get(), doaj=self.doaj.get(),
                                          dblp=self.dblp.get(),
                                          europepmc_open_extra=self.open_extra.get(),
                                          crossref_publisher_extra=self.publisher_extra.get(),
                                          page_size=self.page_size.get())
        except ValueError as exc:
            self._status(str(exc), _ERROR)
            return
        self._submit(query, True)

    def _arxiv(self):
        try:
            query = arxiv_search.prepare(self.terms.get("1.0", "end-1c"), self.page_size.get())
        except ValueError as exc:
            self._status(str(exc), _ERROR)
            return
        self._submit(query, True)

    def _check_authors(self):
        from tkinter import filedialog
        if self.job is not None:
            return
        start = getattr(self, "_last_arxiv", None)
        folder = filedialog.askdirectory(parent=self.root, title="选择 arXiv 作者稿检索结果文件夹",
                                         mustexist=True, **({"initialdir": start} if start else {}))
        if folder:
            self._status("正在本机核对作者稿题录，尚未联网…")
            self._start(self.worker.submit(arxiv_search.catalog, Path(folder)), False)

    def _combine(self):
        from . import search_collection
        if self.job is not None or not (folders := _pick_batches(self.root)):
            return
        if not self.parent.get().strip():
            self._choose()
        target = self.parent.get()
        if not target.strip() or not Path(target).is_dir():
            self._status("请先选择保存结果的文件夹。", _ERROR)
            return
        self.stop.clear()
        self._status("正在本机核对原始响应并合并初筛，不联网…")
        self._start(self.worker.submit(search_collection.run, folders, Path(target)), False)

    def _recheck(self):
        from tkinter import filedialog
        if self.job is not None:
            return
        folder = filedialog.askdirectory(parent=self.root, mustexist=True,
                                         title="选择原选篇核验目录（verify-…），仅用 7 天内的本地快照重核原选篇")
        if folder:
            self._submit(selected_checks.SavedSelection(Path(folder)), False)
        else:
            self._status("已取消重核，没有联网。")

    def _saved(self, online, *, advance=False, snapshots=False):
        from tkinter import filedialog
        if self.job is not None:
            return
        start = getattr(self, "_last_search", None)
        options = {"initialdir": start} if start else {}
        title = "选择要离线复核的公开检索结果" if snapshots else "选择上次公开检索的结果文件夹"
        folder = filedialog.askdirectory(parent=self.root, title=title, mustexist=True, **options)
        if not folder:
            return
        if snapshots:
            prior = filedialog.askdirectory(parent=self.root, mustexist=True, initialdir=str(Path(folder).parent),
                                            title="选择可信的选篇核验目录（verify-…），只用相同编号 7 天内的快照")
            if not prior:
                self._status("已取消快照复核，没有联网。")
                return
            self._submit(public_search.SnapshotReplay(Path(folder), Path(prior)), False)
            return
        if online is False and not advance:
            self._submit(public_search.LocalReplay(Path(folder)), False)
            return
        self._saved_online = online
        self._status("正在本机核对之前的检索，尚未联网…")
        prepare = public_search.next_page if advance else public_search.from_folder
        kwargs = {"keep_failures": True} if advance else {}
        self._start(self.worker.submit(prepare, Path(folder), **kwargs), False)

    def _spellings(self):
        self._expand(sources=False)

    def _expand(self, *, sources):
        from tkinter import filedialog
        if self.job is not None:
            return
        start = getattr(self, "_last_search", None)
        options = {"initialdir": start} if start else {}
        folder = filedialog.askdirectory(parent=self.root, title="选择公开检索的结果文件夹", mustexist=True,
                                         **options)
        if folder:
            action = public_search.extra_sources if sources else public_search.spellings
            self._status("正在本机核对原检索使用的来源…" if sources else "正在本机核对原始响应，查找可能漏掉的写法…")
            self._start(self.worker.submit(action, Path(folder)), False)

    def _read(self):
        self._load_choices(reading=True)

    def _verify(self):
        self._load_choices(reading=False)

    def _load_choices(self, *, reading: bool):
        from tkinter import filedialog
        if self.job is not None:
            return
        start = getattr(self, "_last_search", None)
        options = {"initialdir": start} if start else {}
        title = "选择要获取全文的初筛结果文件夹" if reading else "选择要核验的公开检索结果文件夹"
        folder = filedialog.askdirectory(parent=self.root, title=title,
                                         mustexist=True, **options)
        if folder:
            self._status("正在本机整理可选记录，尚未联网…")
            collect = access_batch.catalog if reading else selected_checks.catalog
            self._start(self.worker.submit(collect, Path(folder)), False)

    def _submit(self, query, online):
        if self.job is not None:
            return
        if not self.parent.get().strip():
            self._choose()
        parent = self.parent.get()
        if isinstance(query, selected_checks.SavedSelection) and selected_checks.network_path(Path(parent)):
            self._status("请在本机选择保存位置。", _ERROR)
            return
        if not parent.strip() or not Path(parent).is_dir():
            self._status("请先选择保存结果的文件夹。", _ERROR)
            return
        if online and not _confirm(self.root, query):
            self._status("已取消，没有发送请求。")
            return
        if isinstance(query, (arxiv_search.Query, arxiv_search.IdQuery, arxiv_search.Selection)):
            run, status = arxiv_search.run, "正在准备查询 arXiv…"
        elif isinstance(query, access_batch.Selection):
            run, status = access_batch.run, "正在核对选择并准备获取开放全文…"
        elif isinstance(query, selected_checks.Selection):
            run, status = selected_checks.run, "正在准备选篇核验…"
        elif isinstance(query, selected_checks.SavedSelection):
            run, status = selected_checks.run, "正在本机重核原选篇，不联网…"
        else:
            run, status = public_search.run, "正在准备检索…" if online else "正在核对本地快照，不联网…"
        self.stop.clear()
        self._status(status)
        self._start(self.worker.submit(run, query, Path(parent), online=online,
                                      cancelled=self.stop, progress=self.messages.put), online)

    def _start(self, job, online):
        self.job = job
        for control in [*self.controls, self.report, self.folder]:
            control.configure(state="disabled")
        self.halt.configure(state="normal" if online else "disabled")
        self.root.after(100, self._finish)

    def _finish(self):
        while True:
            try:
                message = self.messages.get_nowait()
            except Empty:
                break
            if not self.stop.is_set():
                self._status(message)
        if not self.job.done():
            self.root.after(100, self._finish)
            return
        catalog = spellings = sources = None
        query = None
        try:
            result = self.job.result()
        except ValueError as exc:
            self._status(f"未完成。{str(exc)[:150]}", _ERROR)
        except (Exception, SystemExit):
            self._status("处理未完成。请检查保存位置、可用空间和原始响应。已保存的文件会保留。", _ERROR)
        else:
            if isinstance(result, (selected_checks.Catalog, access_batch.Catalog, arxiv_search.Catalog)):
                catalog = result
                if isinstance(result, access_batch.Catalog):
                    self._last_search = result.screen
            elif isinstance(result, public_search.SourceChoices):
                sources = result
            elif isinstance(result, public_search.Spellings):
                spellings = result
            elif isinstance(result, public_search.Search):
                query = result
            else:
                self.result = result
                if isinstance(result, arxiv_search.Result):
                    if not result.directory.name.startswith("arxiv-check-"):
                        self._last_arxiv = result.directory
                elif result.directory.name.startswith("reading-"):
                    self._last_reading = result.directory
                elif not result.directory.name.startswith("shelf-"):
                    self._last_search = result.directory
                self._status(result.message, _GREEN if result.checked == result.total else _WARNING)
        self.job = None
        self.halt.configure(state="disabled")
        for control in self.controls:
            control.configure(state="normal")
        if self.result:
            label = "查看核验结果" if self.result.directory.name.startswith(("verify-", "recheck-")) else "查看初筛结果"
            if self.result.directory.name.startswith("reading-"):
                label = "查看阅读清单"
            elif self.result.directory.name.startswith("shelf-"):
                label = "查看阅读总清单"
            elif isinstance(self.result, arxiv_search.Result):
                label = "查看作者稿结果"
            self.report.configure(text=label, state="normal")
            self.folder.configure(state="normal")
        self._sources()
        if query:
            if self._saved_online and not query.outgoing():
                self._status("这次没有可补查的失败请求。可离线重放，或选择再查一页。")
            elif self._saved_online and query.capture and not query.more:
                selection = _pick_retry(self.root, query)
                if selection:
                    self._submit(selection, True)
                else:
                    self._status("已取消补查，没有发送请求。")
            else:
                self._submit(query, self._saved_online)
        if sources:
            choice = _pick_sources(self.root, sources)
            if choice:
                self._submit(choice, True)
            else:
                self._status("已取消加查来源，没有发送请求。")
        if spellings:
            choice = _pick_spellings(self.root, spellings)
            if choice:
                self._submit(choice, isinstance(choice, public_search.Supplement))
            else:
                self._status("已取消补筛，没有发送请求。")
        if isinstance(catalog, arxiv_search.Catalog):
            if not catalog.rows:
                self._status("该批没有可选的作者稿。请查看检索报告中的说明。", _WARNING)
            elif selection := _pick_authors(self.root, catalog):
                self._submit(selection, True)
            else:
                self._status("已取消核对作者稿，没有发送请求。")
        elif catalog:
            selection = _pick(self.root, catalog, last_reading=getattr(self, "_last_reading", None))
            if isinstance(selection, access_shelf.Request):
                self._status("正在本机逐份核对文件，生成阅读总清单…")
                self._start(self.worker.submit(access_shelf.build, selection), False)
            elif selection:
                self._submit(selection, True)
            else:
                self._status("已取消选篇，没有发送请求。")

    def _halt(self):
        self.stop.set()
        self.halt.configure(state="disabled")
        self._status("已请求停止。当前请求结束后，将整理已经收到的结果。", _WARNING)

    def _open(self, folder=False):
        if self.result is not None:
            path = self.result.directory if folder else self.result.report
            try:
                if path.exists() and webbrowser.open(path.as_uri()):
                    return
            except (OSError, webbrowser.Error):
                pass
            relative = self.result.report.relative_to(self.result.directory).as_posix()
            self._status(f"请在保存位置打开 {self.result.directory.name}，查看 {relative}。", _WARNING)

    def close(self):
        if self.job is not None:
            self._status("任务尚未结束。可先停止后续请求，等当前结果保存后再关闭。", _WARNING)
            return
        self.worker.shutdown(wait=False)
        self.root.destroy()


def _arxiv_cli(args, parser):
    if args.check_printed_doi and (not args.with_pdf or not args.select):
        parser.error("--check-printed-doi 需要 --select 和 --with-pdf。")
    if args.combine or (args.arxiv is None) == (args.arxiv_run is None):
        parser.error("请单独用 --arxiv 提交检索词，或用 --arxiv-run 选择作者稿检索目录。")
    try:
        if args.arxiv is not None:
            if args.select is not None or args.with_pdf:
                parser.error("请先查询作者稿，再用 --arxiv-run 和 --select 选择版本。")
            query = arxiv_search.prepare("\n".join(args.arxiv))
        else:
            catalog = arxiv_search.catalog(args.arxiv_run)
            if args.select is None:
                if args.online or args.with_pdf:
                    parser.error("请用 --select 指定作者稿序号。")
                for i, (paper, _) in enumerate(catalog.rows, 1):
                    print(i, paper.identifier, paper.title)
                print(f"作者稿共 {len(catalog.rows)} 篇，暂缓 {len(catalog.held)} 篇，未联网。")
                return 0
            query = catalog.select(args.select, pdf=args.with_pdf, check_doi=args.check_printed_doi)
        if not args.online:
            print("尚未联网。", query.preview(), sep="\n")
            return 0
        if not args.out_dir:
            parser.error("请用 --out-dir 指定已有保存位置。")
        result = arxiv_search.run(query, args.out_dir, online=True)
    except (OSError, ValueError, RuntimeError) as exc:
        parser.error(str(exc))
    print(result.message, result.report)
    return 0 if result.checked == result.total else 1


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="公开文献检索、合并、选篇核验和获取开放全文。确认后才联网。")
    parser.add_argument("--combine", nargs="+", type=Path, metavar="RUN", help="仅在本地合并 2 至 6 份公开检索结果")
    parser.add_argument("--out-dir", type=Path, help="选择已有保存位置，自动新建结果文件夹")
    parser.add_argument("--arxiv", nargs="+", metavar="TERM", help="独立查作者稿题名或 arXiv:编号，默认仅预览")
    parser.add_argument("--arxiv-run", type=Path, metavar="RUN", help="离线列出 arXiv 检索中的作者稿")
    parser.add_argument("--select", type=int, nargs="+", metavar="N", help="选择要核对的作者稿序号")
    parser.add_argument("--with-pdf", action="store_true", help="同时保存许可明确并核对通过的作者稿 PDF")
    parser.add_argument("--check-printed-doi", action="store_true", help="同意向 Crossref 核对首页额外 DOI")
    parser.add_argument("--online", action="store_true", help="仅为上述作者稿操作确认联网")
    args = parser.parse_args(argv)
    if args.arxiv or args.arxiv_run or args.select or args.with_pdf or args.check_printed_doi or args.online:
        return _arxiv_cli(args, parser)
    if args.combine is not None or args.out_dir is not None:
        from . import search_collection
        if not args.combine or not args.out_dir:
            parser.error("请同时指定 --combine 和 --out-dir。")
        try:
            result = search_collection.run(tuple(args.combine), args.out_dir)
        except (OSError, ValueError, RuntimeError) as exc:
            parser.error(str(exc))
        print(result.message, result.report)
        return 0
    try:
        import tkinter as tk
    except ImportError:
        print("公开检索窗口需要带 Tk 的 Python。也可以使用 literature-discover。", file=sys.stderr)
        return 2
    try:
        root = tk.Tk()
    except tk.TclError:
        print("请在有桌面和 Tk 的环境中启动公开检索窗口。", file=sys.stderr)
        return 2
    SearchWindow(root)
    root.mainloop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
