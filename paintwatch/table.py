"""Scrollable tables with independent, persistent column widths and order."""

import json
import tkinter as tk
from tkinter import font, ttk


class Table(ttk.Treeview):
    def __init__(self, parent, store, key, columns, *, hidden=(), sort=None, edit=None):
        frame = ttk.Frame(parent)
        frame.pack(fill="both", expand=True)
        frame.rowconfigure(0, weight=1)
        frame.columnconfigure(0, weight=1)
        self.titles = {k: label for k, label, _ in columns}
        self.defaults = [k for k in self.titles if k not in hidden]
        self.store = store
        self.preference = f"ui.table.{key}"
        self.sort = sort
        self.edit = edit
        self.drag = None
        super().__init__(
            frame,
            height=3,
            columns=list(self.titles),
            show="headings",
            selectmode="browse",
        )
        vertical = ttk.Scrollbar(frame, orient="vertical", command=self.yview)
        horizontal = ttk.Scrollbar(frame, orient="horizontal", command=self.xview)
        self.configure(yscrollcommand=vertical.set, xscrollcommand=horizontal.set)
        self.grid(row=0, column=0, sticky="nsew")
        vertical.grid(row=0, column=1, sticky="ns")
        horizontal.grid(row=1, column=0, sticky="ew")
        heading = font.Font(
            self, font=ttk.Style(self).lookup("Treeview.Heading", "font")
        )
        self.minimum = {
            k: max(48, heading.measure(title) + (30 if sort else 18))
            for k, title in self.titles.items()
        }
        self.base = {k: max(self.minimum[k], width) for k, _, width in columns}
        for k in self.titles:
            anchor = (
                "e"
                if k in ("price", "can_price", "threshold")
                else "center"
                if k in ("id", "market")
                else "w"
            )
            self.heading(k, text=self.titles[k], anchor=anchor)
            self.column(
                k,
                anchor=anchor,
                stretch=False,
                minwidth=self.minimum[k],
                width=self.base[k],
            )
        self.fill = "error" if "error" in self.titles else "name"
        self._restore()
        self.marker = tk.Frame(self, background="#1e5bd7", width=3)
        self.menu = tk.Menu(self, tearoff=False)
        self.visible = {k: tk.BooleanVar(self) for k in self.titles}
        self.bind("<Configure>", lambda e: self._fit(e.width))
        # Native Tk redistributes drag deltas among the columns to the right.
        self.bind("<ButtonPress-1>", self._press)
        self.bind("<B1-Motion>", self._motion)
        self.bind("<ButtonRelease-1>", self._release)
        self.bind("<Double-Button-1>", self._double)
        self.bind("<Button-3>", self._context)
        self.bind("<Shift-MouseWheel>", self._wheel)

    def _restore(self):
        try:
            prefs = json.loads(self.store.setting(self.preference, "{}"))
            order, widths = prefs["order"], prefs["widths"]
            if (
                not isinstance(order, list)
                or len(set(order)) != len(order)
                or not set(order) <= self.titles.keys()
                or self.fill not in order
                or not isinstance(widths, dict)
            ):
                raise ValueError
            self.order = order
            self.widths = {
                k: w
                for k, w in widths.items()
                if k in self.titles and type(w) is int and self.minimum[k] <= w <= 4096
            }
        except (TypeError, KeyError, ValueError):
            self.order, self.widths = self.defaults.copy(), {}
        self._layout()

    def _layout(self):
        self.configure(displaycolumns=self.order)
        for k in self.order:
            self.column(k, width=self.widths.get(k, self.base[k]))
        self._fit(self.winfo_width())

    def _fit(self, width):
        if self.fill not in self.widths:
            others = sum(
                self.widths.get(k, self.base[k]) for k in self.order if k != self.fill
            )
            self.column(self.fill, width=max(self.base[self.fill], width - others - 4))

    def _save(self):
        self.store.configure(
            {self.preference: json.dumps({"order": self.order, "widths": self.widths})}
        )

    def reset(self):
        self.order, self.widths = self.defaults.copy(), {}
        self._layout()
        self.xview_moveto(0)
        self._save()

    def _toggle(self, key):
        if key in self.order:
            self.order.remove(key)
        else:
            self.order.append(key)
        self._layout()
        self._save()
        if key in self.order:
            self.xview_moveto(1)

    def popup(self, x, y):
        self.menu.delete(0, "end")
        for key, title in self.titles.items():
            self.visible[key].set(key in self.order)
            self.menu.add_checkbutton(
                label=title,
                variable=self.visible[key],
                state="disabled" if key == self.fill else "normal",
                command=lambda k=key: self._toggle(k),
            )
        self.menu.add_separator()
        self.menu.add_command(label="Сбросить ширину и порядок", command=self.reset)
        self.menu.tk_popup(x, y)

    def _context(self, event):
        if self.identify_region(event.x, event.y) in ("separator", "heading"):
            self.popup(event.x_root, event.y_root)
            return "break"

    def _wheel(self, event):
        self.xview_scroll(-48 if event.delta > 0 else 48, "units")
        return "break"

    def _key(self, x):
        column = self.identify_column(x)
        if column and column != "#0":
            return self.order[int(column[1:]) - 1]

    def _press(self, event):
        self.drag = None
        region = self.identify_region(event.x, event.y)
        if region in ("separator", "heading") and (key := self._key(event.x)):
            self.drag = (region, key, event.x, self.column(key, "width"))
            return "break"

    def _resize(self, key, width):
        self.widths[key] = max(self.minimum[key], min(4096, width))
        self.column(key, width=self.widths[key])

    def _motion(self, event):
        if not self.drag:
            return
        region, key, start, width = self.drag
        if region == "separator":
            self._resize(key, width + event.x - start)
        elif abs(event.x - start) > 4:
            self.configure(cursor="fleur")
            if target := self._key(event.x):
                index = self.order.index(target)
                boundary = index + int(index > self.order.index(key))
                widths = [self.column(k, "width") for k in self.order]
                x = sum(widths[:boundary]) - round(self.xview()[0] * sum(widths))
                self.marker.place(x=x, y=1, height=33)
            if event.x < 8 or event.x > self.winfo_width() - 8:
                self.xview_scroll(-1 if event.x < 8 else 1, "units")
        return "break"

    def _release(self, event):
        if not self.drag:
            return
        region, key, start, width = self.drag
        self.drag = None
        self.marker.place_forget()
        self.configure(cursor="")
        if region == "separator":
            if start != event.x:
                self._resize(key, width + event.x - start)
                self._save()
        elif abs(event.x - start) > 4:
            target = self._key(event.x) or self.order[0 if event.x < 0 else -1]
            index = self.order.index(target)
            self.order.remove(key)
            self.order.insert(index, key)
            self.configure(displaycolumns=self.order)
            self._save()
        elif self.sort:
            self.sort(key)
        return "break"

    def _double(self, event):
        region = self.identify_region(event.x, event.y)
        if region == "separator" and (key := self._key(event.x)):
            body = font.Font(self, font=ttk.Style(self).lookup("Treeview", "font"))
            values = {self.set(row, key) for row in self.get_children()}
            width = max((body.measure(value) for value in values), default=0)
            self._resize(key, width + 22)
            self._save()
        elif region == "cell" and self.edit and (row := self.identify_row(event.y)):
            self.selection_set(row)
            self.edit()
        return "break"
