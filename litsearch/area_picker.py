"""Offline selection of a single rectangle, using the bounded preview only."""
from __future__ import annotations

from .table_area import AreaError, PagePreview, area_from_drag, area_pixels


class AreaPicker:
    """Keep the selection relative to the displayed image across zoom and scroll."""

    def __init__(self, parent, preview: PagePreview):
        import tkinter as tk
        from tkinter import ttk
        from PIL import Image

        self.image = Image.frombytes("RGB", preview.size, preview.rgb)
        self.result = self.area = self.start = None
        self.size = None
        self.enlarged = False
        window = self.window = tk.Toplevel(parent)
        window.withdraw()
        window.transient(parent)
        window.title(f"框选表格  ·  第 {preview.page} 页")
        window.configure(background="white")
        sw, sh = window.winfo_screenwidth(), window.winfo_screenheight()
        scale = window.winfo_fpixels("72p") / 96
        w = min(sw - 30, max(740, round(920 * scale)))
        h = min(sh - 100, max(510, round(760 * scale)))
        window.geometry(f"{w}x{h}+{max(0, (sw - w)//2)}+{max(0, (sh - h)//2 - 20)}")
        window.minsize(min(w, round(590 * scale)), min(h, round(400 * scale)))

        bar = ttk.Frame(window, padding=(16, 10))
        bar.pack(fill="x")
        ttk.Label(bar, text=f"第 {preview.page} 页", style="Badge.TLabel").pack(side="left")
        ttk.Label(bar, text="请框入表题和单位，四边留白。").pack(side="left", padx=10)
        self.zoom = ttk.Button(bar, text="放大", command=self.toggle_zoom)
        self.zoom.pack(side="right")

        actions = ttk.Frame(window, padding=(16, 10))
        actions.pack(side="bottom", fill="x")
        self.confirm = ttk.Button(actions, text="识别选区", style="Go.TButton", command=self.accept,
                                  state="disabled")
        self.confirm.pack(side="right")
        ttk.Button(actions, text="取消", command=self.cancel).pack(side="right", padx=8)
        self.repeat = self.deskew = False
        self.mode = tk.StringVar(window, value="once")
        choices = ttk.Frame(window, padding=(16, 6, 16, 0))
        choices.pack(side="bottom", fill="x")
        ttk.Label(choices, text="需要 OCR 时").pack(side="left")
        for value, label in (("once", "只读一次"), ("repeat", "再读一次"), ("deskew", "转正复查")):
            ttk.Radiobutton(choices, text=label, value=value, variable=self.mode).pack(side="left", padx=6)
        self.hint = ttk.Label(actions, text="拖动鼠标选择。可重新拖框。", style="Hint.TLabel", width=1)
        self.hint.pack(fill="x", expand=True, side="left")
        self.hint.bind("<Configure>", lambda e: self.hint.configure(wraplength=max(1, e.width - 6)))

        box = ttk.Frame(window)
        box.pack(fill="both", expand=True)
        self.canvas = tk.Canvas(box, bg="#e4ecee", highlightthickness=0, cursor="crosshair",
                                width=1, height=1)
        vertical = ttk.Scrollbar(box, orient="vertical", command=self.canvas.yview)
        horizontal = ttk.Scrollbar(box, orient="horizontal", command=self.canvas.xview)
        self.canvas.configure(xscrollcommand=horizontal.set, yscrollcommand=vertical.set)
        box.rowconfigure(0, weight=1)
        box.columnconfigure(0, weight=1)
        self.canvas.grid(row=0, column=0, sticky="nsew")
        vertical.grid(row=0, column=1, sticky="ns")
        horizontal.grid(row=1, column=0, sticky="ew")
        self.canvas.bind("<Configure>", self.draw)
        self.canvas.bind("<ButtonPress-1>", self.press)
        self.canvas.bind("<B1-Motion>", self.drag)
        self.canvas.bind("<ButtonRelease-1>", self.release)
        self.canvas.bind("<MouseWheel>", lambda e: self.canvas.yview_scroll(-1 if e.delta > 0 else 1, "units"))
        self.canvas.bind("<Shift-MouseWheel>",
                         lambda e: self.canvas.xview_scroll(-1 if e.delta > 0 else 1, "units"))
        window.bind("<Escape>", self.cancel)
        window.bind("<Return>", self.accept)
        window.protocol("WM_DELETE_WINDOW", self.cancel)

    def show(self) -> str | None:
        try:
            self.window.deiconify()
            self.window.wait_visibility()
            self.window.update_idletasks()
            if not self.size:
                self.draw()
            self.window.grab_set()
            self.canvas.focus_set()
            self.window.wait_window()
            return self.result
        finally:
            self.image.close()
            if self.window.winfo_exists():
                self.window.destroy()
            # Drop the Tk image on its owning thread, even if a bound
            # callback keeps the picker alive until another job starts.
            self.photo = None
            self.mode = None

    def draw(self, event=None):
        from PIL import Image, ImageTk

        canvas = self.canvas
        w, h = canvas.winfo_width(), canvas.winfo_height()
        if min(w, h) < 3:
            return
        fit = min(w / self.image.width, h / self.image.height)
        scale = min(fit, 1800 / max(self.image.size)) * (2 if self.enlarged else 1)
        self.size = (max(1, round(self.image.width * scale)), max(1, round(self.image.height * scale)))
        self.origin = (max(0, (w - self.size[0]) // 2), max(0, (h - self.size[1]) // 2))
        self.start = None
        with self.image.resize(self.size, Image.Resampling.LANCZOS) as scaled:
            self.photo = ImageTk.PhotoImage(scaled, master=self.window)
        canvas.delete("all")
        canvas.configure(scrollregion=(0, 0, max(w, self.size[0]), max(h, self.size[1])))
        canvas.create_image(*self.origin, image=self.photo, anchor="nw")
        if self.area:
            try:
                self._border(area_pixels(self.area, self.size))
            except AreaError:
                self.area = None
                self.confirm.configure(state="disabled")
                self.hint.configure(text="选区太小，请放大后重新拖框。")

    def toggle_zoom(self):
        self.enlarged = not self.enlarged
        self.zoom.configure(text="适合窗口" if self.enlarged else "放大")
        self.draw()
        if self.enlarged and self.area:
            a, b, c, d = area_pixels(self.area, self.size)
            self.canvas.xview_moveto(max(0, (a + c - self.canvas.winfo_width()) / (2 * self.size[0])))
            self.canvas.yview_moveto(max(0, (b + d - self.canvas.winfo_height()) / (2 * self.size[1])))

    def _border(self, box):
        self.canvas.delete("selection")
        x, y = self.origin
        a, b, c, d = box
        for width, color in ((4, "white"), (2, "#00766b")):
            self.canvas.create_rectangle(x + a, y + b, x + c, y + d, outline=color, width=width, tags="selection")

    def _point(self, event):
        x = self.canvas.canvasx(event.x) - self.origin[0]
        y = self.canvas.canvasy(event.y) - self.origin[1]
        return min(self.size[0], max(0, x)), min(self.size[1], max(0, y))

    def press(self, event):
        if not self.size:
            return
        self.start = self._point(event)
        self.area = None
        self.canvas.delete("selection")
        self.confirm.configure(state="disabled")
        self.hint.configure(text="请完整框入表格，避开邻栏文字。")

    def drag(self, event):
        if self.start is not None:
            self._border((*self.start, *self._point(event)))

    def release(self, event):
        if self.start is None:
            return
        start, end = self.start, self._point(event)
        self.start = None
        try:
            spec = area_from_drag(start, end, self.size)
            if min(abs(n - m) for n, m in zip(start, end)) < 4:
                raise AreaError("Drag too small")
            self._border(area_pixels(spec, self.size))
        except AreaError:
            self.canvas.delete("selection")
            self.hint.configure(text="选区太小，请重新拖框。")
            return
        self.area = spec
        self.confirm.configure(state="normal")
        self.hint.configure(text="可重新拖框，按回车确认。")

    def accept(self, event=None):
        if self.area:
            self.result = self.area
            mode = self.mode.get()
            self.repeat = mode in ("repeat", "deskew")
            self.deskew = mode == "deskew"
            self.window.destroy()

    def cancel(self, event=None):
        self.window.destroy()
