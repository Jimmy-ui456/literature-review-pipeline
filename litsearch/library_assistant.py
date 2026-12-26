"""An optional Tk window. Command-line tools do not depend on Tk or a display."""
from __future__ import annotations

import argparse
import sys
import webbrowser
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from .document_parse import IMAGE_SUFFIXES
from .jats_tables import JATS_SUFFIXES
from .library_actions import (TableSelection, assess, check, coverage, group_reading, practice, preview_table,
                              review_table, screen, synthesize)
from .library_import import LIBRARY_SUFFIXES

_FILE_TYPES = [("书目文件", " ".join("*" + ext for ext in LIBRARY_SUFFIXES)), ("所有文件", "*")]
_TABLE_TYPES = [("可复核的文件", " ".join("*" + ext for ext in (".pdf", *IMAGE_SUFFIXES, *sorted(JATS_SUFFIXES)))),
                ("论文全文 XML（JATS）", "*.xml *.nxml"), ("PDF", "*.pdf"),
                ("图片", " ".join("*" + ext for ext in IMAGE_SUFFIXES))]
_INK, _FAINT, _GREEN, _PAPER = "#192f42", "#506273", "#006b61", "#f3f6f8"


def _theme(root, ttk) -> None:
    style = ttk.Style(root)
    if "clam" in style.theme_names():
        style.theme_use("clam")
    family = "Microsoft YaHei UI" if sys.platform == "win32" else "TkDefaultFont"
    style.configure(".", font=(family, 10), foreground=_INK, background="white")
    style.configure("Banner.TFrame", background=_PAPER)
    style.configure("Title.TLabel", background=_PAPER, font=(family, 17, "bold"))
    style.configure("Badge.TLabel", foreground=_GREEN, background="#d9efea", padding=(12, 5))
    style.configure("Head.TLabel", font=(family, 10, "bold"))
    style.configure("Hint.TLabel", foreground=_FAINT)
    style.configure("TButton", padding=(11, 6), background=_PAPER, borderwidth=1)
    style.map("TButton", background=[("active", "#e0efed")], foreground=[("disabled", "#83949b")])
    style.configure("Go.TButton", background=_GREEN, foreground="white", padding=(22, 9))
    style.map("Go.TButton", background=[("disabled", "#607d7d"), ("active", "#005148")],
              foreground=[("disabled", "#eef7f5")])
    style.configure("TNotebook", background=_PAPER, borderwidth=0, tabmargins=0)
    style.configure("TNotebook.Tab", background="#e2e9ed", padding=(9, 7))
    style.map("TNotebook.Tab", background=[("selected", "white")], foreground=[("selected", _GREEN)],
              padding=[("selected", (9, 7))])
    style.configure("TEntry", padding=5)
    style.configure("Treeview", rowheight=int(root.winfo_fpixels("19p")), borderwidth=0)
    style.configure("Treeview.Heading", background=_PAPER, padding=(6, 3))
    style.map("Treeview", background=[("selected", _GREEN)], foreground=[("selected", "white")])


class LibraryWindow:
    def __init__(self, root):
        import tkinter as tk
        from tkinter import ttk

        self.root = root
        self.worker = ThreadPoolExecutor(max_workers=1)
        self.job = self.report = None
        self.compact = root.winfo_screenheight() < 460 + root.winfo_fpixels("260p")
        self.files = []
        self.controls = []
        root.title("文献库助手")
        root.configure(background=_PAPER)
        root.protocol("WM_DELETE_WINDOW", self.close)
        _theme(root, ttk)
        banner = ttk.Frame(root, style="Banner.TFrame")
        banner.pack(fill="x", padx=24, pady=6 if self.compact else (16, 10))
        ttk.Label(banner, text="文献库助手", style="Title.TLabel").pack(side="left")
        ttk.Label(banner, text="本机离线  ·  不修改文献库", style="Badge.TLabel").pack(side="right")

        self.tabs = ttk.Notebook(root)
        padding = (20, 8, 20, 2) if self.compact else (22, 16, 22, 10)
        local = self._tab(tk, ttk, "本地初筛", padding)
        compare = self._tab(tk, ttk, "导回核对", padding)
        demo = self._tab(tk, ttk, "导入练习", padding)
        table = self._tab(tk, ttk, "表格复核", padding)
        known = self._tab(tk, ttk, "检索查漏", padding)
        sampling = self._tab(tk, ttk, "抽样评测", padding)
        groups = self._tab(tk, ttk, "按词分组", padding)
        writing = self._tab(tk, ttk, "综述编排", padding)
        self.tabs.enable_traversal()
        self._screen_panel(local, tk, ttk)
        self._check_panel(compare, tk, ttk)
        self._practice_panel(demo, ttk)
        self._table_panel(table, tk, ttk)
        self._coverage_panel(known, ttk)
        self._sampling_panel(sampling, tk, ttk)
        self._groups_panel(groups, tk, ttk)
        self._synthesis_panel(writing, ttk)

        footer = ttk.Frame(root, padding=(22, 8, 22, 8 if self.compact else 16))
        footer.pack(side="bottom", fill="x", padx=24, pady=(0, 8 if self.compact else 18))
        self.tabs.pack(fill="both", expand=True, padx=24)
        self.destination = self._picker(footer, ttk, "结果保存到", folder=True)
        self.save_hint = ttk.Label(footer, style="Hint.TLabel")
        self.save_hint.pack(anchor="w")
        ttk.Separator(footer).pack(fill="x", pady=7 if self.compact else (14, 12))
        self.status = ttk.Label(footer, text="", anchor="w", justify="left")
        self.status.pack(fill="x")
        self.status.bind("<Configure>", lambda event: self.status.configure(wraplength=max(1, event.width - 4)))
        actions = ttk.Frame(footer)
        actions.pack(fill="x", pady=(10, 0))
        self.start = ttk.Button(actions, style="Go.TButton", command=self._run)
        self.start.pack(side="right")
        self.open = ttk.Button(actions, text="查看报告", state="disabled", command=self._open)
        self.open.pack(side="right", padx=12)
        self.folder = ttk.Button(actions, text="结果文件夹", state="disabled", command=lambda: self._open(folder=True))
        self.folder.pack(side="left")
        self.suggest = self._button(actions, ttk, "查看建议词", self._add_suggestions)
        self.tabs.bind("<<NotebookTabChanged>>", self._switch)
        self._switch()
        root.update_idletasks()
        width = min(root.winfo_reqwidth(), max(670, int(root.winfo_fpixels("410p"))))
        height = min(root.winfo_screenheight() - 82, root.winfo_reqheight())
        root.minsize(width, height)
        if self.compact and height < root.winfo_reqheight():
            root.geometry(f"{width}x{height}")

    def _tab(self, tk, ttk, title, padding):
        """On short screens, scroll the form while keeping the actions visible."""
        host = ttk.Frame(self.tabs, padding=padding)
        self.tabs.add(host, text=title)
        if not self.compact:
            return host
        canvas = tk.Canvas(host, background="white", highlightthickness=0, width=1,
                           height=int(self.root.winfo_fpixels("240p")))
        bar = ttk.Scrollbar(host, orient="vertical", command=canvas.yview)
        canvas.configure(yscrollcommand=bar.set)
        canvas.grid(row=0, column=0, sticky="nsew")
        host.columnconfigure(0, weight=1)
        host.rowconfigure(0, weight=1)
        body = ttk.Frame(canvas)
        window = canvas.create_window(0, 0, anchor="nw", window=body)

        def resize(event):
            width, height = canvas.winfo_width(), body.winfo_reqheight()
            canvas.itemconfigure(window, width=width)
            canvas.configure(scrollregion=(0, 0, width, height))
            if height > canvas.winfo_height():
                bar.grid(row=0, column=1, sticky="ns")
            else:
                bar.grid_remove()
                canvas.yview_moveto(0)

        def inside(widget):
            return body.winfo_ismapped() and str(widget).startswith(str(body) + ".")

        def reveal(event):
            if inside(event.widget):
                top = event.widget.winfo_rooty() - body.winfo_rooty()
                bottom = top + event.widget.winfo_height()
                offset, size = canvas.canvasy(0), canvas.winfo_height()
                if top < offset or bottom > offset + size:
                    target = top if top < offset else min(top, bottom - size)
                    canvas.yview_moveto(max(0, target) / max(1, body.winfo_height()))

        def wheel(event):
            if (inside(event.widget) and event.widget.winfo_class() not in ("Text", "Treeview")
                    and bar.winfo_ismapped() and event.delta):
                canvas.yview_scroll(-1 if event.delta > 0 else 1, "units")

        canvas.bind("<Configure>", resize)
        body.bind("<Configure>", resize)
        self.root.bind("<FocusIn>", reveal, add="+")
        self.root.bind("<MouseWheel>", wheel, add="+")
        return body

    def _button(self, box, ttk, title, command):
        button = ttk.Button(box, text=title, command=command)
        self.controls.append(button)
        return button

    def _screen_panel(self, panel, tk, ttk):
        heading = ttk.Frame(panel)
        heading.pack(fill="x")
        self.total = ttk.Label(heading, text="添加导出的书目", style="Head.TLabel")
        self.total.pack(side="left")
        self._button(heading, ttk, "添加文件", self._add).pack(side="right")
        self._button(heading, ttk, "移除选中", self._remove).pack(side="right", padx=8)
        files = ttk.Frame(panel)
        files.pack(fill="both", expand=True, pady=(7, 4))
        self.items = ttk.Treeview(files, columns=("name", "dir"), show="headings", height=2 if self.compact else 3)
        for key, label, width in (("name", "文件名", 280), ("dir", "所在文件夹", 430)):
            self.items.heading(key, text=label, anchor="w")
            self.items.column(key, width=width, anchor="w")
        bar = ttk.Scrollbar(files, orient="vertical", command=self.items.yview)
        self.items.configure(yscrollcommand=bar.set)
        bar.pack(side="right", fill="y")
        self.items.pack(side="left", fill="both", expand=True)
        self.file_hint = ttk.Label(panel, style="Hint.TLabel", width=1)
        self.file_hint.pack(fill="x")
        self.items.bind("<<TreeviewSelect>>", self._selected)
        self._selected()
        options = ttk.Frame(panel)
        options.pack(fill="x", pady=(8, 4))
        ttk.Label(options, text="关键词或短语", style="Head.TLabel").pack(side="left")
        self.identifiers_only = tk.BooleanVar(master=self.root, value=False)
        strict = ttk.Checkbutton(options, text="仅按 DOI 或 PMID 合并，缺号逐条保留",
                                 variable=self.identifiers_only, command=self._reset)
        strict.pack(side="right")
        self.controls.append(strict)
        self.keywords = tk.Text(panel, height=2 if self.compact else 3, width=44, wrap="word", undo=True,
                                font=ttk.Style(self.root).lookup(".", "font"), padx=6, pady=5,
                                highlightbackground="#acbdc6", highlightcolor=_GREEN, highlightthickness=1, bd=0)
        self.keywords.pack(fill="x")
        self.keywords.bind("<Tab>", self._next_field)
        self.keywords.bind("<<Modified>>", self._edited)
        self.controls.append(self.keywords)
        field_hint = ttk.Frame(panel)
        field_hint.pack(fill="x", pady=5)
        hint = "每行一项，匹配题名或摘要。" if self.compact else "每行一个。题名或摘要命中任意一个即可入选。"
        ttk.Label(field_hint, text=hint, style="Hint.TLabel").pack(side="left")
        self.keyword_hints = tk.BooleanVar(master=self.root, value=False)
        extra = ttk.Checkbutton(field_hint, text="补查书目关键词，仅列线索",
                                variable=self.keyword_hints, command=self._reset)
        extra.pack(side="right")
        self.controls.append(extra)

    def _check_panel(self, panel, tk, ttk):
        ttk.Label(panel, text="导入文献软件后，核对书目是否有遗漏或变化", style="Head.TLabel").pack(anchor="w")
        ttk.Label(panel, text="只导出刚导入的那批记录。格式和顺序可以不同。",
                  style="Hint.TLabel").pack(anchor="w", pady=(6, 16))
        self.original = self._picker(panel, ttk, "导入前的书目")
        self.returned = self._picker(panel, ttk, "重新导出的书目")
        ttk.Separator(panel).pack(fill="x", pady=6 if self.compact else 12)
        self.check_search_fields = tk.BooleanVar(master=self.root, value=False)
        fields = ttk.Checkbutton(panel, text="同时核对摘要和书目关键词", variable=self.check_search_fields,
                                 command=self._reset)
        fields.pack(anchor="w", pady=(0, 6))
        self.controls.append(fields)
        self.citations = tk.BooleanVar(master=self.root, value=False)
        option = ttk.Checkbutton(panel, text="同时生成用于 Word 的 EndNote 临时引文", variable=self.citations,
                                 command=self._reset)
        option.pack(anchor="w")
        self.controls.append(option)
        ttk.Label(panel, text="生成引文时，用已审核的 review_references.xml 和本库 XML。\n"
                  "有差异时会暂停生成。不会写入 Word。",
                  style="Hint.TLabel").pack(anchor="w", pady=6)

    def _coverage_panel(self, panel, ttk):
        ttk.Label(panel, text="用已知文献检查检索结果", style="Head.TLabel").pack(anchor="w")
        ttk.Label(panel, text="选一份独立整理的书目，或仅有 DOI 一列的 CSV。",
                  style="Hint.TLabel").pack(anchor="w", pady=(4, 8))
        types = [("书目或 DOI 清单", _FILE_TYPES[0][1] + " *.csv"), ("所有文件", "*")]
        self.known = self._picker(panel, ttk, "已知文献", filetypes=types)
        self.first = self._picker(panel, ttk, "第一次结果", folder=True)
        self.second = self._picker(panel, ttk, "第二次（可选）", folder=True, clear_label="清空")
        if not self.compact:
            ttk.Separator(panel).pack(fill="x", pady=12)
        ttk.Label(panel, text="选择检索或初筛的结果文件夹。只查一次，第二次留空。",
                  style="Hint.TLabel").pack(anchor="w")

    def _result_picker(self, panel, ttk, prompt):
        from tkinter import filedialog

        runs = []
        heading = ttk.Frame(panel)
        heading.pack(fill="x")
        count = ttk.Label(heading, text=prompt, style="Head.TLabel")
        count.pack(side="left")

        def update(add):
            if add:
                folder = filedialog.askdirectory(parent=self.root, title="选择一次检索或初筛结果", mustexist=True)
                if not folder:
                    return
                runs[:] = list(dict.fromkeys([*runs, Path(folder)]))
            else:
                selected = set(items.selection())
                runs[:] = [p for i, p in enumerate(runs) if str(i) not in selected]
            items.delete(*items.get_children())
            for i, path in enumerate(runs):
                items.insert("", "end", iid=str(i), values=(path.name, path.parent.name or str(path.parent)))
            if runs:
                items.see(str(len(runs) - 1))
            count.configure(text=f"已选 {len(runs)} 份结果" if runs else prompt)
            self._reset()

        self._button(heading, ttk, "添加结果目录", lambda: update(True)).pack(side="right")
        self._button(heading, ttk, "移除选中", lambda: update(False)).pack(side="right", padx=8)
        files = ttk.Frame(panel)
        items = ttk.Treeview(files, columns=("name", "dir"), show="" if self.compact else "headings",
                             height=2 if self.compact else 3)
        for key, label in (("name", "结果文件夹"), ("dir", "所在位置")):
            items.heading(key, text=label, anchor="w")
            items.column(key, width=300, anchor="w")
        bar = ttk.Scrollbar(files, orient="vertical", command=items.yview)
        items.configure(yscrollcommand=bar.set)
        bar.pack(side="right", fill="y")
        items.pack(side="left", fill="both", expand=True)
        return runs, files

    def _sampling_panel(self, panel, tk, ttk):
        self.sample_runs, files = self._result_picker(panel, ttk, "添加检索或初筛结果")
        settings = ttk.Frame(panel)
        settings.pack(side="bottom", fill="x")
        files.pack(fill="both", expand=True, pady=(5, 6))
        row = ttk.Frame(settings)
        row.pack(fill="x", pady=(0, 8))
        self.sample_limit = tk.StringVar(master=self.root, value="20")
        self.sample_seed = tk.StringVar(master=self.root, value="0")
        for title, variable in (("每个课题最多抽", self.sample_limit), ("条　　　抽样组号", self.sample_seed)):
            ttk.Label(row, text=title).pack(side="left")
            field = ttk.Entry(row, width=7, textvariable=variable)
            field.pack(side="left", padx=7)
            variable.trace_add("write", lambda *_: self._reset())
            self.controls.append(field)
        ttk.Label(row, text="复测时不变" if self.compact else "复测时请保持相同", style="Hint.TLabel").pack(side="left")
        self.sample_labels = self._picker(settings, ttk, "已填表格", filetypes=[("盲评表", "*.xlsx *.csv")], clear_label="清空")
        if not self.compact:
            ttk.Label(settings, text="首次留空，先生成表格。填好第一列再选表格看结果。",
                      style="Hint.TLabel").pack(anchor="w")

    def _synthesis_panel(self, panel, ttk):
        self.writing_runs, files = self._result_picker(panel, ttk, "添加审核结果，或先填题目")
        files.pack(fill="both", expand=True, pady=(4, 6))
        row = ttk.Frame(panel)
        row.pack(fill="x", pady=(0, 6))
        ttk.Label(row, text="首次规划题目", width=15, style="Head.TLabel").pack(side="left")
        self.writing_title = ttk.Entry(row)
        self.writing_title.pack(side="left", fill="x", expand=True)
        self.writing_title.bind("<KeyRelease>", lambda event: self._reset())
        self.controls.append(self.writing_title)
        self.writing_outline = self._picker(panel, ttk, "编辑后的大纲", filetypes=[("大纲", "*.json")], clear_label="清空")
        self.writing_previous = self._picker(panel, ttk, "上一版编排目录", folder=True, clear_label="清空")
        self.writing_draft = self._picker(panel, ttk, "工作稿副本", filetypes=[("工作稿", "*.txt")], clear_label="清空")
        row = ttk.Frame(panel)
        row.pack(fill="x")
        for label, name in (("锁定问题编号", "writing_lock"), ("解锁编号", "writing_unlock")):
            ttk.Label(row, text=label, style="Head.TLabel").pack(side="left", padx=(0, 6))
            entry = ttk.Entry(row, width=12)
            entry.pack(side="left", fill="x", expand=True, padx=(0, 6))
            entry.bind("<KeyRelease>", lambda event: self._reset())
            self.controls.append(entry)
            setattr(self, name, entry)
        if not self.compact:
            ttk.Label(panel, text="首次可只填题目。继续时请重新添加所用审核结果，并选上一版目录。\n"
                      "人工核对后可锁定未变的问题，多个编号用空格分开。",
                      style="Hint.TLabel").pack(anchor="w", pady=(6, 0))

    def _groups_panel(self, panel, tk, ttk):
        if not self.compact:
            ttk.Label(panel, text="从候选中找出优先阅读的文章", style="Head.TLabel").pack(anchor="w")
            ttk.Label(panel, text="选择用关键词完成的公开检索或本地初筛文件夹。",
                      style="Hint.TLabel").pack(anchor="w", pady=(4, 8))
        self.groups_folder = self._picker(panel, ttk, "检索或初筛结果", folder=True)
        title = "重点词，每行一个（如 temperature 和测温）" if self.compact else "重点词或短语，每行一个"
        ttk.Label(panel, text=title, style="Head.TLabel").pack(anchor="w", pady=(4, 4))
        if not self.compact:
            ttk.Label(panel, text="已检索光纤，想先读测温论文，可分两行填 temperature 和测温。",
                      style="Hint.TLabel").pack(anchor="w", pady=(0, 5))
        box = ttk.Frame(panel)
        box.pack(fill="both", expand=True, pady=(0, 5))
        self.focus_words = tk.Text(box, height=2 if self.compact else 5, width=35, wrap="word", undo=True,
                                   font=ttk.Style(self.root).lookup(".", "font"), padx=6, pady=5,
                                   highlightbackground="#acbdc6", highlightcolor=_GREEN, highlightthickness=1, bd=0)
        scroll = ttk.Scrollbar(box, orient="vertical", command=self.focus_words.yview)
        self.focus_words.configure(yscrollcommand=scroll.set)
        scroll.pack(side="right", fill="y")
        self.focus_words.pack(side="left", fill="both", expand=True)
        self.focus_words.bind("<Tab>", self._next_field)
        self.focus_words.bind("<<Modified>>", self._edited)
        self.controls.append(self.focus_words)

    def _practice_panel(self, panel, ttk):
        ttk.Label(panel, text="用 3 条虚构书目试一次导入", style="Head.TLabel").pack(anchor="w")
        ttk.Label(panel, text="先选保存位置，点击“生成练习文件”。三种格式内容相同，只选一份。",
                  style="Hint.TLabel").pack(anchor="w", pady=(6, 12))
        for software, filename in (("EndNote", "sample.xml"),
                                   ("Mendeley、Zotero、NoteExpress", "sample.ris"),
                                   ("JabRef", "sample.bib")):
            row = ttk.Frame(panel)
            row.pack(fill="x", pady=6)
            ttk.Label(row, text=software, style="Head.TLabel").pack(side="left")
            ttk.Label(row, text=filename, foreground=_GREEN).pack(side="right")
        ttk.Separator(panel).pack(fill="x", pady=14)
        ttk.Label(panel, text="打开指南就能练习检查摘要和关键词，无需安装文献管理软件。\n"
                  "要实际试导，请新建空白测试库，再导出这 3 条做“导回核对”。",
                  style="Hint.TLabel").pack(anchor="w")

    def _table_panel(self, panel, tk, ttk):
        self.document = self._picker(panel, ttk, "PDF / 图片 / XML", filetypes=_TABLE_TYPES)
        self.table_controls = ttk.Frame(panel)
        self.table_controls.pack(fill="x")
        row = ttk.Frame(self.table_controls)
        row.pack(fill="x", pady=2 if self.compact else 6)
        ttk.Label(row, text="文件页码", style="Head.TLabel", width=15).pack(side="left")
        self.page = tk.StringVar(master=self.root, value="1")
        number = ttk.Entry(row, width=7, textvariable=self.page)
        number.pack(side="left", padx=(0, 10))
        self.controls.append(number)
        self.page.trace_add("write", lambda *_: self._reset())
        self.page_note = ttk.Label(row, text="按文件顺序计数，单张图片填 1。", style="Hint.TLabel")
        self.page_note.pack(side="left")
        self.companion = None
        self.companion_pdf = None
        self.companion_button = self._button(row, ttk, "对照全文 XML（可选）", self._choose_companion)
        self.companion_name = ttk.Label(row, style="Hint.TLabel", width=1)
        self.reading = tk.StringVar(master=self.root, value="auto")
        self.language = tk.StringVar(master=self.root, value="eng")
        for title, variable, choices in (
            ("识别方式", self.reading, (("按需识别", "auto"), ("框选表格", "area"), ("整页复查", "page"),
                                       ("倾斜复查", "deskew"), ("左半页", "left"), ("右半页", "right"))),
            ("OCR 语言", self.language, (("英文", "eng"), ("简体中文和英文", "chi_sim+eng"))),
        ):
            row = ttk.Frame(self.table_controls)
            row.pack(fill="x", pady=1 if self.compact else 7)
            ttk.Label(row, text=title, style="Head.TLabel", width=15).pack(side="left")
            group = ttk.Frame(row)
            group.pack(side="left", fill="x", expand=True)
            buttons = []
            for label, value in choices:
                button = ttk.Radiobutton(group, text=label, variable=variable, value=value, command=self._reset)
                buttons.append(button)
                self.controls.append(button)
            self._fit_choices(group, buttons)
        self.tessdata = self._picker(self.table_controls, ttk, "语言包目录（可选）", folder=True, clear_label="恢复默认")
        self.table_separator = ttk.Separator(panel)
        self.table_separator.pack(fill="x", pady=2 if self.compact else 12)
        self.table_hint = ttk.Label(panel, style="Hint.TLabel", justify="left", width=1)
        self.table_hint.pack(fill="x")
        self.table_hint.bind("<Configure>", lambda e: self.table_hint.configure(wraplength=max(1, e.width - 4)))

    def _choose_companion(self):
        from tkinter import filedialog

        if self.companion:
            self.companion = None
        else:
            value = filedialog.askopenfilename(
                parent=self.root, title="选择同一篇论文的全文 XML",
                filetypes=[("论文全文 XML（JATS）", "*.xml *.nxml")])
            if not value:
                return
            self.companion = str(value)
            self.companion_pdf = self.document.get()
        self._reset()

    def _companion_controls(self):
        pdf = self.document.get()
        enabled = Path(pdf).suffix.lower() == ".pdf" and self.reading.get() == "auto"
        if not enabled or pdf != self.companion_pdf:
            self.companion = None
        if enabled:
            self.page_note.pack_forget()
            self.companion_button.pack(side="left")
            self.companion_name.pack(side="left", padx=(8, 0), fill="x", expand=True)
            self.companion_button.configure(text="取消对照" if self.companion else "对照全文 XML（可选）")
            self.companion_name.configure(text=Path(self.companion).name if self.companion else "每次核对一页")
        else:
            self.companion_button.pack_forget()
            self.companion_name.pack_forget()
            self.page_note.pack(side="left")

    @staticmethod
    def _fit_choices(group, buttons):
        """Wrap the reading modes instead of hiding the last one at higher display scaling."""
        width = sum(b.winfo_reqwidth() + 10 for b in buttons)

        def arrange(event=None):
            columns = 3 if event and len(buttons) > 3 and event.width < width else len(buttons)
            for i, button in enumerate(buttons):
                button.grid(row=i // columns, column=i % columns, sticky="w", padx=(0, 10))

        arrange()
        group.bind("<Configure>", arrange)

    def _picker(self, panel, ttk, title, *, folder=False, filetypes=_FILE_TYPES, clear_label=""):
        from tkinter import filedialog

        def set_path(value):
            field.configure(state="normal")
            field.delete(0, "end")
            field.insert(0, value)
            field.xview_moveto(1)
            field.configure(state="readonly")
            self._reset()

        def choose():
            if folder:
                selected = filedialog.askdirectory(parent=self.root, title=title, mustexist=True)
            else:
                selected = filedialog.askopenfilename(parent=self.root, title=title, filetypes=filetypes)
            if selected:
                set_path(selected)

        row = ttk.Frame(panel)
        row.pack(fill="x", pady=(0, 7))
        ttk.Label(row, text=title, width=15, style="Head.TLabel").pack(side="left")
        if clear_label:
            self._button(row, ttk, clear_label, lambda: set_path("")).pack(side="right", padx=(8, 0))
        self._button(row, ttk, "选择文件夹" if folder else "选择文件", choose).pack(side="right")
        field = ttk.Entry(row, state="readonly")
        field.bind("<Configure>", lambda event: field.xview_moveto(1))
        field.pack(side="left", expand=True, fill="x", padx=(0, 8))
        return field

    def _add(self):
        from tkinter import filedialog
        added = filedialog.askopenfilenames(parent=self.root, title="添加导出的书目", filetypes=_FILE_TYPES)
        if added:
            self.files = list(dict.fromkeys([*self.files, *map(Path, added)]))
            self._refresh()

    def _remove(self):
        selected = set(self.items.selection())
        self.files = [p for i, p in enumerate(self.files) if str(i) not in selected]
        self._refresh()

    def _refresh(self):
        self.items.delete(*self.items.get_children())
        for i, path in enumerate(self.files):
            self.items.insert("", "end", iid=str(i), values=(path.name, path.parent.name or str(path.parent)))
        self.total.configure(text=f"待筛选书目  ·  {len(self.files)} 份" if self.files else "添加导出的书目")
        self._selected()
        self._reset()

    def _selected(self, event=None):
        selected = self.items.selection()
        hint = "可直接添加 PubMed 的 .nbib，也支持 RIS、ENW、EndNote XML 和 BibTeX。"
        if len(selected) == 1:
            self.file_hint.configure(text=str(self.files[int(selected[0])]), anchor="e")
        else:
            self.file_hint.configure(text=hint, anchor="w")

    @staticmethod
    def _next_field(event):
        event.widget.tk_focusNext().focus_set()
        return "break"

    def _switch(self, event=None):
        index = self.tabs.index("current")
        self.comparing, self.practicing, self.reviewing = index == 1, index == 2, index == 3
        self.tracing = index == 4
        self.assessing = index == 5
        self.grouping = index == 6
        self.writing = index == 7
        self.start.configure(text=("开始初筛", "核对书目", "生成练习文件", "生成复核报告",
                                   "检查遗漏", "生成盲评表", "生成分组清单", "生成编排报告")[index])
        self.open.configure(text="查看指南" if self.practicing else "查看报告")
        self.save_hint.configure(text="报告含原文片段和数据，请选择可信位置。每次新建文件夹。" if self.reviewing
                                 else "每次新建一个结果文件夹，原文件保留。")
        self._reset()

    def _edited(self, event):
        if event.widget.edit_modified():
            event.widget.edit_modified(False)
            self._reset()

    def _reset(self):
        self.report = None
        self.suggestions = ()
        self.suggest.pack_forget()
        self.folder.configure(state="disabled")
        self.open.configure(state="disabled")
        if self.reviewing:
            self._companion_controls()
        hint = "核对书目字段和条数，不改变审核状态。" if self.comparing else "初筛只产生候选，不联网核验，也不读取 PDF。"
        if self.comparing and self.check_search_fields.get():
            hint = "仅比较编号唯一配对的记录，报告不列摘要和标签原文。"
        if self.practicing:
            hint = "只生成示例文件，不读取已选书目。虚构条目请勿引用。"
        elif self.writing:
            hint = ("继续时重新选来源，多个锁定或解锁编号用空格分隔。" if self.compact else
                    "只关联人工审核通过的论点。新大纲和工作稿均可留空，检索计划不会联网。")
            self.save_hint.configure(text="报告可能含原文和工作稿，请选择可信位置。每次新建文件夹。")
        elif self.grouping:
            hint = "只查已有题名和摘要。保留原候选，另列未保留的线索。"
        elif self.assessing:
            scoring = bool(self.sample_labels.get())
            self.start.configure(text="计算评测结果" if scoring else "生成盲评表")
            self.open.configure(text="查看报告" if scoring else "查看指南")
            self.save_hint.configure(text="表格含题名和摘要，请选择可信位置。每次新建文件夹。")
            hint = ("使用同一批结果、抽样数和组号。评分不会改变审阅状态。" if scoring
                    else "首次留空，填好第一列后再选表格。" if self.compact
                    else "可以添加多个课题。保留和筛掉的条目都有机会抽到。")
        elif self.tracing:
            hint = "同一 DOI 只计一次。缺 DOI 和无法读入的书目会单独列出。"
        elif self.reviewing and Path(self.document.get()).suffix.lower() in JATS_SUFFIXES:
            self.table_controls.pack_forget()
            self.start.configure(text="生成复核报告")
            self.table_hint.configure(text="按论文全文 XML（JATS）中的顺序查看表题、行列和表注。"
                                           "无需 OCR。EndNote 书目 XML 请用“本地初筛”。")
            hint = "不推算 PDF 页码，题名和 DOI 仍需核对。"
        elif self.reviewing:
            if not self.table_controls.winfo_manager():
                self.table_controls.pack(fill="x", before=self.table_separator)
            mode = self.reading.get()
            self.start.configure(text="预览并框选" if mode == "area" else "生成复核报告")
            if self.companion:
                detail = "先核对首页题名和 DOI。仅对照文字表，行列和合并格必须对应。两份原文分别保留。"
            elif mode == "auto":
                detail = "先读取 PDF 的文字和表格。扫描页和图片需要本机安装 Tesseract。"
            elif mode == "area":
                detail = "适合双栏或漏掉的表格。先预览并拖框，框内找不到文字表时再用 OCR。"
            elif mode == "page":
                detail = "对整页做两次 OCR。适合扫描件或按需识别漏掉的表格。"
            elif mode == "deskew":
                detail = "先读整页，再尝试把副本转正复查。请对照原图核对行列和数字。"
            else:
                side = "左" if mode == "left" else "右"
                detail = f"先识别整页，再复查 PDF {side}半页。仅当表格完全在{side}侧时使用。"
            self.table_hint.configure(text=detail)
            hint = "生成可对照原图的网页和 Excel，结果需人工核对。"
        self.status.configure(text=hint, foreground=_FAINT)

    def _add_suggestions(self):
        from tkinter import messagebox

        words = self.suggestions
        if self.job is not None or not words or self.tabs.index("current") != 0:
            return
        preview = "\n".join(words)
        if not messagebox.askyesno(
                "补查其他写法", "以下写法出现在未入选的题名或摘要中，含义需要你确认。\n\n"
                + preview + "\n\n加入关键词框吗？可自行删改，再点“开始初筛”。原报告保留。",
                parent=self.root, default=messagebox.NO):
            return
        current = self.keywords.get("1.0", "end-1c")
        self.keywords.insert("end-1c", ("" if current.endswith("\n") else "\n") + preview)
        self.keywords.see("end")
        self.keywords.focus_set()
        self._reset()

    def _busy(self, busy):
        state = "disabled" if busy else "normal"
        for index in range(self.tabs.index("end")):
            if index != self.tabs.index("current"):
                self.tabs.tab(index, state=state)
        for widget in [*self.controls, self.start]:
            widget.configure(state=state)

    def _run(self):
        if self.job is not None:
            return
        self._reset()
        parent = self.destination.get()
        self._busy(True)
        if self.practicing:
            self.status.configure(text="正在生成示例和练习报告…")
            self.job = self.worker.submit(practice, parent)
        elif self.writing:
            self.status.configure(text="正在检查论点、原句和工作稿…")
            self.job = self.worker.submit(synthesize, tuple(map(str, self.writing_runs)), parent,
                                          title=self.writing_title.get(), outline=self.writing_outline.get(),
                                          previous=self.writing_previous.get(), draft=self.writing_draft.get(),
                                          lock=self.writing_lock.get(), unlock=self.writing_unlock.get())
        elif self.grouping:
            self.status.configure(text="正在本机核对原候选并按词分组…")
            self.job = self.worker.submit(group_reading, self.groups_folder.get(),
                                          self.focus_words.get("1.0", "end-1c"), parent)
        elif self.assessing:
            self.status.configure(text="正在核对样本并评分…" if self.sample_labels.get() else "正在本机抽样…")
            self.job = self.worker.submit(assess, tuple(map(str, self.sample_runs)), parent,
                                          limit=self.sample_limit.get(), seed=self.sample_seed.get(),
                                          labels=self.sample_labels.get())
        elif self.tracing:
            self.status.configure(text="正在按 DOI 逐步查漏…")
            self.job = self.worker.submit(coverage, self.known.get(), self.first.get(), parent,
                                          second=self.second.get())
        elif self.reviewing and Path(self.document.get()).suffix.lower() in JATS_SUFFIXES:
            self.status.configure(text="正在读取本地全文 XML 中的表格…")
            self.job = self.worker.submit(review_table, self.document.get(), "", parent)
        elif self.reviewing:
            if self.reading.get() == "area":
                self.status.configure(text="正在准备本页预览…")
                request = self.document.get(), self.page.get(), parent, self.language.get(), self.tessdata.get() or None
                self.job = self.worker.submit(preview_table, *request[:3])
                self.root.after(120, self._pick_area, request)
                return
            self.status.configure(text="正在本机读取所选页并制作复核报告…")
            self.job = self.worker.submit(review_table, self.document.get(), self.page.get(), parent,
                                          mode=self.reading.get(), language=self.language.get(),
                                          tessdata_dir=self.tessdata.get() or None, compare_jats=self.companion)
        elif self.comparing:
            self.status.configure(text="正在核对书目…")
            self.job = self.worker.submit(check, self.original.get(), self.returned.get(), parent, self.citations.get(),
                                          check_search_fields=self.check_search_fields.get())
        else:
            self.status.configure(text="正在读取书目并筛选…")
            self.job = self.worker.submit(screen, tuple(map(str, self.files)), self.keywords.get("1.0", "end-1c"),
                                          parent, identifiers_only=self.identifiers_only.get(),
                                          keyword_hints=self.keyword_hints.get())
        self.root.after(120, self._finish)

    def _pick_area(self, request):
        if not self.job.done():
            self.root.after(120, self._pick_area, request)
            return
        from .area_picker import AreaPicker

        try:
            preview = self.job.result()
            picker = AreaPicker(self.root, preview)
            area = picker.show()
            if area:
                selection = TableSelection(preview.page, preview.sha256, area,
                                           repeat=picker.repeat, deskew=picker.deskew)
                self.status.configure(text="正在核对框选区域并生成报告…")
                self.job = self.worker.submit(review_table, *request[:3], mode="area", language=request[3],
                                              selection=selection, tessdata_dir=request[4])
                self.root.after(120, self._finish)
                return
            self.status.configure(text="已取消框选，未生成报告。", foreground=_FAINT)
        except Exception as exc:
            self.status.configure(text=f"预览未完成。{str(exc)[:180]}", foreground="#a4261c")
        self.job = None
        self._busy(False)

    def _finish(self):
        if not self.job.done():
            self.root.after(120, self._finish)
            return
        try:
            result = self.job.result()
        except (Exception, SystemExit) as exc:
            reason = str(exc) if not isinstance(exc, SystemExit) else "请重新选择书目文件。"
            self.status.configure(text=f"未完成。{reason[:200]}", foreground="#a4261c")
        else:
            self.report = result.report
            if result.suggestions:
                self.suggestions = result.suggestions
                self.suggest.pack(side="left", padx=10)
            self.folder.configure(state="normal")
            self.open.configure(state="normal")
            self.status.configure(text=result.message, foreground="#915006" if result.attention else _GREEN)
        finally:
            self.job = None
            self._busy(False)

    def _open(self, *, folder=False):
        if self.report:
            path = self.report.parent if folder else self.report
            try:
                if path.exists() and webbrowser.open(path.as_uri()):
                    return
            except (OSError, webbrowser.Error):
                pass
            self.status.configure(text=f"请在保存位置中打开 {self.report.parent.name} 文件夹，查看 {self.report.name}。",
                                  foreground="#915006")

    def close(self):
        if self.job is not None:
            self.status.configure(text="正在处理，请等本次运行结束后再关闭。")
            return
        self.worker.shutdown(wait=False)
        self.root.destroy()


def main(argv=None) -> int:
    argparse.ArgumentParser(description="打开文献库助手，在本机初筛、核对书目、练习导入、复核表格、查漏、抽样评测或综述编排。").parse_args(argv)
    try:
        import tkinter as tk
    except ImportError:
        print("文献库助手需要带 Tk 的 Python。仍可使用 literature-search 和 literature-library-check。", file=sys.stderr)
        return 2
    try:
        root = tk.Tk()
    except tk.TclError:
        print("无法启动图形窗口，请在有桌面和 Tk 的环境中打开文献库助手。", file=sys.stderr)
        return 2
    LibraryWindow(root)
    root.mainloop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
