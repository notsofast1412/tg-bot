from tkinter import ttk


def apply_theme(root):
    style = ttk.Style(root)
    style.theme_use("clam")
    page, ink, muted, line = "#f1f5f9", "#14253d", "#50647d", "#d3deeb"
    blue, navy = "#1e5bd7", "#122844"
    body = ("Segoe UI", -13)
    bold = ("Segoe UI", -13, "bold")
    root.configure(background=page)
    style.configure(".", font=body, background=page, foreground=ink, bordercolor=line)
    style.configure("Muted.TLabel", foreground=muted)
    style.configure("Header.TFrame", background=navy)
    style.configure("Header.TLabel", background=navy, foreground="#c5d6ee")
    style.configure(
        "Title.TLabel",
        font=("Segoe UI", -21, "bold"),
        background=navy,
        foreground="white",
    )
    style.configure("Panel.TFrame", background="white")
    style.configure("Metric.TLabel", background="white", foreground=muted)
    style.configure("Number.TLabel", background="white", font=("Segoe UI", -19, "bold"))
    style.configure("TNotebook", borderwidth=0, tabmargins=0)
    style.configure("TNotebook.Tab", font=bold, padding=(14, 8), borderwidth=0)
    style.map(
        "TNotebook.Tab",
        background=[("selected", page), ("active", "#e6eefb"), ("!selected", page)],
        foreground=[("selected", blue), ("active", ink), ("!selected", muted)],
    )
    style.configure(
        "TEntry",
        padding=5,
        fieldbackground="white",
        lightcolor="white",
        darkcolor="white",
    )
    style.configure("TCombobox", padding=5, arrowsize=13)
    style.map(
        "TCombobox",
        fieldbackground=[("readonly", "white")],
        foreground=[("readonly", ink)],
        selectbackground=[("readonly", "white")],
        selectforeground=[("readonly", ink)],
    )
    for name, bg, fg, hover, border in (
        ("TButton", "white", ink, "#e5efff", line),
        ("Primary.TButton", blue, "white", "#1248ba", blue),
        ("Delete.TButton", "white", "#ae3346", "#ffe8e9", line),
    ):
        style.configure(
            name,
            width=0,
            padding=(10, 6),
            background=bg,
            foreground=fg,
            lightcolor=bg,
            darkcolor=bg,
            bordercolor=border,
            relief="flat",
        )
        states = [("disabled", page), ("pressed", hover), ("active", hover)]
        style.map(
            name,
            background=states,
            lightcolor=states,
            darkcolor=states,
            bordercolor=[("disabled", line), ("active", blue)],
            foreground=[("disabled", "#8696aa")],
        )
    style.configure(
        "Treeview",
        rowheight=29,
        background="white",
        fieldbackground="white",
        lightcolor=line,
        darkcolor=line,
        bordercolor=line,
    )
    style.map(
        "Treeview",
        background=[("selected", "#d7e8ff")],
        foreground=[("selected", "#113d7e")],
    )
    style.configure(
        "Treeview.Heading",
        padding=(6, 7),
        font=bold,
        background="#e6edf6",
        foreground="#304965",
        lightcolor="#e6edf6",
        darkcolor=line,
    )
    style.map("Treeview.Heading", background=[("active", "#d8e5f6")])
    style.configure(
        "TScrollbar", background="#c3d0e0", troughcolor="#e7edf5", arrowsize=13
    )
